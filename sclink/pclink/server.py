"""PC-Link server: lets SC2900/SC3900 players link to this computer and load tracks from it.

Run `sclink pclink serve --root ~/Music`, then `sclink pclink load [--player N] FILE`.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import sqlite3
from pathlib import Path

from .nfs import (MOUNTD_PORT, NFS_PORT, PMAP_PORT, PROG_MOUNT, PROG_NFS, PROG_PMAP, PROG_UFCB, UFCB_PORT,
                  FileSystem, RpcServices, dispatch)
from .rpc import parse_call, reply
from .ufcb import TrackInfo, UfcbServer  # noqa: F401  (rebound by reload())

log = logging.getLogger("pclink")

EXPORT_PATH = "/DENONDJ2"
UI_PORT = 8477
DEFAULT_ALLOW = ["169.254.0.0/16"]
LAN_PATHS = ("/nowplaying", "/nowplaying.html", "/api/players", "/api/cover")  # what --ui-lan shares  # the players use IPv4 link-local addresses


def control_socket_path() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "sclink-pclink.sock"




def track_info(path: Path, mixxx_db: Path | None = None) -> TrackInfo:
    t = TrackInfo(path=str(path), title=path.stem)
    db = mixxx_db or Path.home() / ".mixxx" / "mixxxdb.sqlite"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = con.execute(
                    "SELECT l.title, l.artist, l.album, l.genre, l.bpm FROM library l "
                    "JOIN track_locations tl ON tl.id = l.location WHERE tl.location = ?",
                    (str(path),),
                ).fetchone()
            finally:
                con.close()
            if row:
                t.title = row[0] or t.title
                t.artist, t.album, t.genre = row[1] or "", row[2] or "", row[3] or ""
                t.bpm = int(round(row[4] or 0))
        except sqlite3.Error as e:
            log.warning("Mixxx DB: %s", e)
    return t



def _lan_addresses() -> list[str]:
    """IPv4 addresses of this computer other than loopback and link-local (best effort)."""
    import subprocess

    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True,
                             timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.split()[3].split("/")[0] for line in out.splitlines() if len(line.split()) > 3]

class _Udp(asyncio.DatagramProtocol):
    def __init__(self, name, handler, allow=()):
        self.name = name
        self.handler = handler
        self.allow = allow  # networks whose hosts may talk to us (players are link-local)
        self.refused: set[str] = set()
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.allow and not any(ipaddress.ip_address(addr[0]) in n for n in self.allow):
            if addr[0] not in self.refused:
                self.refused.add(addr[0])
                log.warning("%s: ignoring %s (not in %s; see --allow)", self.name, addr[0],
                            ", ".join(map(str, self.allow)))
            return
        try:
            out = self.handler(data, addr)
        except Exception:
            log.exception("%s: error handling packet from %s", self.name, addr)
            return
        if out:
            self.transport.sendto(out, addr)


def _udp_socket(port: int, bind: str) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind((bind, port))
    return s


class PcLinkServer:
    def __init__(self, roots: list[Path], state_dir: Path, bind: str = "0.0.0.0", mixxx_db: Path | None = None,
                 ui_port: int = UI_PORT, ui_bind: str = "127.0.0.1", allow: list[str] | None = None,
                 ui_lan: bool = False):
        state_dir.mkdir(parents=True, exist_ok=True)
        for name, init in (("SHRHTHDR.dat", b"\x00" * 8), ("SHRHTLST.dat", b"")):
            f = state_dir / name
            if not f.exists():
                f.write_bytes(init)
        self.fs = FileSystem(roots, state_dir)
        self.rpc = RpcServices(self.fs, EXPORT_PATH, MOUNTD_PORT)
        from .browser import Library

        self.library = Library(self.fs.roots, mixxx_db)
        self.ufcb = UfcbServer(self.library, hotlist_dir=self.fs.state_dir)
        self.ufcb.on_load = lambda t: self._export_root()
        self.bind = bind
        self.mixxx_db = mixxx_db
        self.ui_port, self.ui_bind = ui_port, ui_bind
        self.ui_lan = ui_lan  # also serve the (read-only) now playing page to other computers
        self.allow = [ipaddress.ip_network(n, strict=False) for n in (allow if allow is not None else DEFAULT_ALLOW)]

    def reload(self) -> dict:
        """Reload the browser/command-channel code and the Mixxx library without closing any socket,
        so a player that is streaming a track keeps playing."""
        import importlib

        from . import browser as browser_mod
        from . import hotlist as hotlist_mod
        from . import nfs as nfs_mod
        from . import ufcb as ufcb_mod
        from . import webui as webui_mod

        importlib.reload(hotlist_mod)
        importlib.reload(webui_mod)
        nfs_mod = importlib.reload(nfs_mod)
        browser_mod = importlib.reload(browser_mod)
        ufcb_mod = importlib.reload(ufcb_mod)
        globals()["TrackInfo"] = ufcb_mod.TrackInfo
        globals()["dispatch"] = nfs_mod.dispatch
        # NFS: keep every handle already given out (the playing file's included), so reads never go stale.
        old_fs, old_rpc = self.fs, self.rpc
        self.fs = nfs_mod.FileSystem(old_fs.roots, old_fs.state_dir)
        for i, path in old_fs._by_id.items():
            self.fs._by_id.setdefault(i, path)
        self.rpc = nfs_mod.RpcServices(self.fs, old_rpc.export_path, old_rpc.mountd_port)
        self.rpc.extra_exports = list(old_rpc.extra_exports)
        self.library = browser_mod.Library(self.fs.roots, self.mixxx_db)
        old = self.ufcb
        self.ufcb = ufcb_mod.UfcbServer(self.library, hotlist_dir=self.fs.state_dir)
        self.ufcb.hotlist_holder, self.ufcb.hotlist_since = old.hotlist_holder, old.hotlist_since
        self.ufcb.on_load = lambda t: self._export_root()
        for key, s in old.players.items():
            n = ufcb_mod.PlayerSession(s.ip, s.player_no, linked=s.linked, counter=s.counter + 1,
                                       play_state=s.play_state, storage=s.storage, volume=s.volume, title=s.title)
            n.current = s.current
            n.browser = browser_mod.Browser(self.library)
            ob = s.browser
            if ob is not None and getattr(ob, "pinned", False) and ob.source is not None:
                # keep the list chosen on the computer and the selection in it
                tracks = [self.library.track_for_path(Path(t.path)) for t in ob.source.tracks]
                n.browser.set_view(ob.source.name, tracks, index=ob.track_index)
            self.ufcb.players[key] = n
        log.info("reloaded: %d players kept, %d tracks", len(self.ufcb.players), len(self.library._by_path))
        return {"ok": True, "players": len(self.ufcb.players)}

    def _export_root(self):
        if "/" not in self.rpc.extra_exports:
            self.rpc.extra_exports.append("/")

    def _ufcb(self, data, addr):
        c = parse_call(data)
        if c is None:
            return None
        if c.prog != PROG_UFCB or c.proc != 1:
            return reply(c.xid, stat=1)
        out = self.ufcb.handle(c.args, addr)
        return reply(c.xid, out) if out else None

    def _control(self, data, addr):
        try:
            req = json.loads(data)
            if req.get("cmd") == "load":
                path = Path(req["path"]).resolve()
                if not path.is_file() or not self.fs.visible(path):
                    return json.dumps({"ok": False, "error": f"{path} is not a file under the shared roots"}).encode()
                t = track_info(path, self.mixxx_db)
                self._export_root()
                hit = self.ufcb.load(req.get("player"), t, force=bool(req.get("force")))
                if not hit:
                    return json.dumps({"ok": False, "error": "no linked player that is not playing "
                                                             "(use --force to load anyway)"}).encode()
                return json.dumps({"ok": True, "players": [s.player_no for s in hit], "title": t.title}).encode()
            if req.get("cmd") == "reload":
                return json.dumps(self.reload()).encode()
            if req.get("cmd") == "status":
                return json.dumps({"ok": True, "players": [
                    {"player": s.player_no, "ip": s.ip, "linked": s.linked, "state": s.play_state, "title": s.title}
                    for s in self.ufcb.players.values()]}).encode()
            return json.dumps({"ok": False, "error": "unknown command"}).encode()
        except (ValueError, KeyError) as e:
            return json.dumps({"ok": False, "error": str(e)}).encode()

    async def _http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """Minimal HTTP/1.1 for the web UI; requests are handled by the (reloadable) webui module."""
        from urllib.parse import parse_qs, urlsplit

        from . import webui

        peer = (writer.get_extra_info("peername") or ("",))[0]
        try:
            local = ipaddress.ip_address(peer.split("%")[0]).is_loopback
        except ValueError:
            local = False
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin1").split("\r\n")
                method, target, _ = lines[0].split(" ", 2)
                headers = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
                n = int(headers.get("content-length", 0))
                if n > 64 * 1024 * 1024:
                    break
                body = await reader.readexactly(n) if n else b""
                u = urlsplit(target)
                host = headers.get("host", "").rsplit(":", 1)[0].strip("[]").lower()
                if not local:
                    # another computer (e.g. the one running OBS): the now playing page only, read-only
                    if method == "GET" and u.path in LAN_PATHS:
                        status, ctype, out = webui.handle(self, method, u.path, parse_qs(u.query), body)
                    else:
                        status, ctype, out = 403, "text/plain", b"only /nowplaying is shared on the network"
                elif host not in ("localhost", "127.0.0.1", "::1", self.ui_bind):
                    # DNS rebinding: a web page whose name resolves to 127.0.0.1
                    status, ctype, out = 403, "text/plain", b"forbidden host"
                elif method == "POST" and not headers.get("content-type", "").startswith("application/json"):
                    # other sites may send "simple" cross-origin POSTs (text/plain, forms), never JSON ones
                    status, ctype, out = 415, "text/plain", b"JSON only"
                else:
                    try:
                        status, ctype, out = webui.handle(self, method, u.path, parse_qs(u.query), body)
                    except Exception:
                        log.exception("web UI: %s %s", method, target)
                        status, ctype, out = 500, "text/plain", b"internal error"
                reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
                          415: "Unsupported Media Type"}.get(status, "Error")
                writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(out)}\r\n"
                             f"Cache-Control: no-store\r\n\r\n".encode() + out)
                await writer.drain()
                if headers.get("connection", "").lower() == "close":
                    break
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
            pass
        finally:
            writer.close()

    async def run(self):
        loop = asyncio.get_running_loop()
        endpoints = [
            ("portmap", PMAP_PORT, lambda d, a: dispatch(self.rpc, d, a, {PROG_PMAP})),
            ("mountd", MOUNTD_PORT, lambda d, a: dispatch(self.rpc, d, a, {PROG_MOUNT})),
            ("nfs", NFS_PORT, lambda d, a: dispatch(self.rpc, d, a, {PROG_NFS})),
            ("ufcb", UFCB_PORT, self._ufcb),
        ]
        for name, port, handler in endpoints:
            await loop.create_datagram_endpoint(lambda n=name, h=handler: _Udp(n, h, self.allow), sock=_udp_socket(port, self.bind))
        ctl = control_socket_path()
        ctl.unlink(missing_ok=True)
        cs = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        cs.bind(str(ctl))
        os.chmod(ctl, 0o600)
        await loop.create_datagram_endpoint(lambda: _Udp("control", self._control), sock=cs)
        if self.ui_port:
            await asyncio.start_server(self._http, "0.0.0.0" if self.ui_lan else self.ui_bind, self.ui_port)
            log.info("web UI: http://%s:%d/", "localhost" if self.ui_bind == "127.0.0.1" else self.ui_bind,
                     self.ui_port)
            if self.ui_lan:
                for ip in _lan_addresses():
                    log.info("now playing for other computers (OBS): http://%s:%d/nowplaying", ip, self.ui_port)
        log.info("PC-Link server up: portmap %d, mountd %d, nfs %d, ufcb %d; roots: %s",
                 PMAP_PORT, MOUNTD_PORT, NFS_PORT, UFCB_PORT, ", ".join(map(str, self.fs.roots)))
        log.info("waiting for players (they broadcast every second on the link-local network)")
        await asyncio.Event().wait()


def send_control(req: dict, timeout: float = 3.0) -> dict:
    ctl = control_socket_path()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    local = ctl.with_name(f"sclink-client-{os.getpid()}.sock")
    local.unlink(missing_ok=True)
    s.bind(str(local))
    try:
        s.settimeout(timeout)
        s.sendto(json.dumps(req).encode(), str(ctl))
        return json.loads(s.recv(65536))
    finally:
        s.close()
        local.unlink(missing_ok=True)
