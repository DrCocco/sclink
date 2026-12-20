"""Portmapper (UDP 17484), mountd v1 and NFSv2 server with UTF-16LE names, as Denon SC2900/SC3900 expect.

The player mounts two things (observed with Engine 1.5.2):
  * the export listed by EXPORT (Engine: /Users/Shared/DENONDJ2) to read/write the shared hot list
    SHRHTHDR.dat / SHRHTLST.dat;
  * "/" and then LOOKUPs the absolute path of the track it was told to load, followed by
    <dir>/.DDJMEMO/<stem>.<memo ext> and the audio file.
So we expose the real filesystem paths, restricted to the configured music roots (read-only) and the
state directory (writable, hot list only).
"""
from __future__ import annotations

import hashlib
import logging
import os
import stat
import struct
from pathlib import Path

from .rpc import PROC_UNAVAIL, PROG_UNAVAIL, Call, Unpacker, p32, pascii, popaque, putf16, reply

log = logging.getLogger("pclink.nfs")

PMAP_PORT = 17484  # FilSiNE portmapper, not 111
NFS_PORT = 2049
MOUNTD_PORT = 42039  # as Engine on the Mac; 4321 (the player's own mountd port) is ignored by the player
UFCB_PORT = 17485
PROG_PMAP, PROG_NFS, PROG_MOUNT, PROG_UFCB = 100000, 100003, 100005, 0x44264D

NFS_OK, NFSERR_PERM, NFSERR_NOENT, NFSERR_IO, NFSERR_ACCES, NFSERR_NOTDIR = 0, 1, 2, 5, 13, 20
NFSERR_ROFS, NFSERR_STALE, NFSERR_NOSPC = 30, 70, 28
MAX_STATE_FILE = 4 << 20  # hot list files: 4 players x 100 records of 0xA0A bytes is ~1 MB
FH_SIZE = 32
MAX_READ = 8192


def local_address(peer_ip: str) -> str:
    """Our IP address on the interface that reaches peer_ip."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((peer_ip, 9))
        return s.getsockname()[0]


class FileSystem:
    def __init__(self, roots: list[Path], state_dir: Path):
        self.roots = [Path(os.path.realpath(r)) for r in roots]
        self.state_dir = Path(os.path.realpath(state_dir))
        self._by_id: dict[int, Path] = {}
        # Handles are derived from the path, so they survive a server restart: the SC2900 keeps using the
        # handle of "/" it got before and shows "can't open" instead of remounting if we answer NFSERR_STALE.
        for p in [Path("/"), self.state_dir, *self.roots]:
            for q in [p, *p.parents]:
                self.handle(q)
        for r in self.roots:  # directories the player may still hold handles for
            for d, dirs, _ in os.walk(r):
                dirs[:] = [x for x in dirs if not x.startswith(".") or x == ".DDJMEMO"]
                for x in dirs:
                    self.handle(Path(d) / x)

    # -- handles ---------------------------------------------------------
    @staticmethod
    def _digest(p: Path) -> bytes:
        return hashlib.sha256(os.fsencode(str(p))).digest()

    def handle(self, p: Path) -> bytes:
        h = self._digest(p)
        i = struct.unpack_from(">Q", h, 0)[0]
        self._by_id[i] = p
        return b"DENO" + h[:FH_SIZE - 4]

    def path(self, fh: bytes) -> Path | None:
        if len(fh) != FH_SIZE or fh[:4] != b"DENO":
            return None
        p = self._by_id.get(struct.unpack_from(">Q", fh, 4)[0])
        if p is None or self._digest(p)[:FH_SIZE - 4] != fh[4:]:
            return None
        return p

    # -- policy ----------------------------------------------------------
    def _inside(self, p: Path, base: Path) -> bool:
        return p == base or base in p.parents

    def visible(self, p: Path) -> bool:
        """p is a root/state dir, inside one, or an ancestor on the way to one."""
        for base in self.roots + [self.state_dir]:
            if self._inside(p, base) or self._inside(base, p):
                return True
        return False

    def writable(self, p: Path) -> bool:
        return p.parent == self.state_dir and p.name in ("SHRHTHDR.dat", "SHRHTLST.dat")

    def lookup(self, d: Path, name: str) -> Path | None:
        if not name or "/" in name or name in (".", ".."):
            return None
        p = d / name
        real = Path(os.path.realpath(p))
        if not self.visible(p) or not self.visible(real) or not p.exists():
            return None
        return p


def fattr(p: Path, fileid: int) -> bytes:
    st = os.stat(p)
    if stat.S_ISDIR(st.st_mode):
        ftype, mode = 2, 0o40755
    else:
        ftype, mode = 1, 0o100644
    size = min(st.st_size, 0xFFFFFFFF)
    return p32(
        ftype, mode, 1, 0, 0, size, 4096, 0, (size + 511) // 512, 1, fileid & 0xFFFFFFFF,
        int(st.st_atime), 0, int(st.st_mtime), 0, int(st.st_ctime), 0,
    )


class RpcServices:
    def __init__(self, fs: FileSystem, export_path: str, mountd_port: int = MOUNTD_PORT):
        self.fs = fs
        self.export_path = export_path  # path string announced by EXPORT, maps to fs.state_dir
        self.mountd_port = mountd_port
        # Engine adds the root of the track's volume ("/") to the export list when it sends a track
        # (DMServer::addRefExportPath); the player then mounts it and looks the track up by absolute path.
        self.extra_exports: list[str] = []

    def _fileid(self, fh: bytes) -> int:
        return struct.unpack_from(">Q", fh, 4)[0]

    # -- portmapper v2 ---------------------------------------------------
    def pmap(self, c: Call, peer) -> bytes | None:
        if c.proc == 0:
            return reply(c.xid)
        if c.proc == 3:  # GETPORT
            prog, vers, prot, _ = struct.unpack_from(">4I", c.args, 0)
            port = {PROG_MOUNT: self.mountd_port, PROG_NFS: NFS_PORT, PROG_UFCB: UFCB_PORT, PROG_PMAP: PMAP_PORT}.get(prog, 0)
            if prot != 17:
                port = 0
            log.debug("%s GETPORT prog=%d v%d -> %d", peer[0], prog, vers, port)
            return reply(c.xid, p32(port))
        if c.proc == 4:  # DUMP
            body = b""
            for prog, vers, port in ((PROG_PMAP, 2, PMAP_PORT), (PROG_NFS, 2, NFS_PORT), (PROG_MOUNT, 1, self.mountd_port),
                                     (PROG_UFCB, 1, UFCB_PORT)):
                body += p32(1, prog, vers, 17, port)
            return reply(c.xid, body + p32(0))
        return reply(c.xid, stat=PROC_UNAVAIL)

    # -- mountd v1 -------------------------------------------------------
    def mount(self, c: Call, peer) -> bytes | None:
        u = Unpacker(c.args)
        if c.proc in (0, 3, 4):  # NULL, UMNT, UMNTALL
            if c.proc == 3:
                log.info("%s UMNT %r", peer[0], u.utf16())
            return reply(c.xid)
        if c.proc == 5:  # EXPORT
            # Engine (and the player for its own export) put the *server's* address here
            group = f"{local_address(peer[0])}/255.255.0.0"
            log.debug("%s EXPORT -> %s (%s)", peer[0], self.export_path, group)
            body = b""
            for path in [self.export_path, *self.extra_exports]:
                body += p32(1) + putf16(path) + p32(1) + pascii(group) + p32(0)
            return reply(c.xid, body + p32(0))
        if c.proc == 1:  # MNT
            path = u.utf16()
            if path == self.export_path:
                target = self.fs.state_dir
            elif path in ("/", ""):
                target = Path("/")
            else:
                target = Path(path)
                if not (target.is_dir() and self.fs.visible(target)):
                    log.warning("%s MNT %r refused", peer[0], path)
                    return reply(c.xid, p32(NFSERR_ACCES))
            log.info("%s MNT %r -> %s", peer[0], path, target)
            return reply(c.xid, p32(0) + self.fs.handle(target))
        return reply(c.xid, stat=PROC_UNAVAIL)

    # -- NFSv2 -----------------------------------------------------------
    def nfs(self, c: Call, peer) -> bytes | None:
        u = Unpacker(c.args)
        if c.proc == 0:
            return reply(c.xid)
        if c.proc == 17:  # STATFS
            return reply(c.xid, p32(NFS_OK, MAX_READ, 4096, 1 << 20, 1 << 19, 1 << 19))
        fh = u.fixed(FH_SIZE)
        p = self.fs.path(fh)
        if p is None:
            return reply(c.xid, p32(NFSERR_STALE))
        try:
            return reply(c.xid, self._nfs(c.proc, u, fh, p, peer))
        except FileNotFoundError:
            return reply(c.xid, p32(NFSERR_NOENT))
        except OSError as e:
            log.warning("NFS proc %d on %s: %s", c.proc, p, e)
            return reply(c.xid, p32(NFSERR_IO))

    def _nfs(self, proc: int, u: Unpacker, fh: bytes, p: Path, peer) -> bytes:
        fid = self._fileid(fh)
        if proc == 1:  # GETATTR
            return p32(NFS_OK) + fattr(p, fid)
        if proc == 4:  # LOOKUP
            name = u.utf16()
            q = self.fs.lookup(p, name)
            if q is None:
                log.debug("LOOKUP %s / %r: not found", p, name)
                return p32(NFSERR_NOENT)
            h = self.fs.handle(q)
            if q.is_file() and not self.fs.writable(q):
                log.info("%s opens %s", peer[0], q)
            return p32(NFS_OK) + h + fattr(q, self._fileid(h))
        if proc == 6:  # READ
            off, count, _ = u.u32(), u.u32(), u.u32()
            with open(p, "rb") as f:
                f.seek(off)
                data = f.read(min(count, MAX_READ))
            if p.parent == self.fs.state_dir:
                log.info("%s READ %s @%d: %d bytes %s", peer[0], p.name, off, len(data), data[:16].hex())
            return p32(NFS_OK) + fattr(p, fid) + popaque(data)
        if proc == 16:  # READDIR
            cookie = struct.unpack(">I", u.fixed(4))[0]
            count = u.u32()
            names = sorted(n for n in os.listdir(p) if self.fs.visible(p / n))
            body, size, i = b"", 16, cookie
            while i < len(names):
                h = self.fs.handle(p / names[i])
                ent = p32(1, self._fileid(h) & 0xFFFFFFFF) + putf16(names[i]) + p32(i + 1)
                if size + len(ent) > count:
                    break
                body += ent
                size += len(ent)
                i += 1
            return p32(NFS_OK) + body + p32(0, 1 if i >= len(names) else 0)
        if proc == 2:  # SETATTR
            # Engine's FilSiNE server ignores SETATTR and answers NFSERR_STALE (_tkfFSSetAttribute). The player
            # tries to truncate the hot list files before reading them; truncating for real wipes the list.
            mode, uid, gid, size = u.u32(), u.u32(), u.u32(), u.u32()
            log.info("%s SETATTR %s size=%s ignored", peer[0], p.name, "-" if size == 0xFFFFFFFF else size)
            return p32(NFSERR_STALE)
        if proc == 8:  # WRITE
            if not self.fs.writable(p):
                return p32(NFSERR_ROFS)
            _, off, _ = u.u32(), u.u32(), u.u32()
            data = u.opaque()
            if off + len(data) > MAX_STATE_FILE:
                return p32(NFSERR_NOSPC)
            with open(p, "r+b") as f:
                f.seek(off)
                f.write(data)
            log.info("%s WRITE %s @%d +%d: %s", peer[0], p.name, off, len(data),
                     data[:64].hex() + ("..." if len(data) > 64 else ""))
            return p32(NFS_OK) + fattr(p, fid)
        if proc == 5:  # READLINK
            return p32(NFSERR_PERM)
        if proc in (9, 10, 11, 13, 14, 15):  # CREATE REMOVE RENAME MKDIR RMDIR SYMLINK
            return p32(NFSERR_ROFS)
        raise _ProcUnavail()


class _ProcUnavail(Exception):
    pass


def dispatch(services: RpcServices, data: bytes, peer, prog_filter: set[int]) -> bytes | None:
    from .rpc import parse_call

    c = parse_call(data)
    if c is None:
        return None
    if c.prog not in prog_filter:
        return reply(c.xid, stat=PROG_UNAVAIL)
    try:
        if c.prog == PROG_PMAP:
            return services.pmap(c, peer)
        if c.prog == PROG_MOUNT:
            return services.mount(c, peer)
        if c.prog == PROG_NFS:
            return services.nfs(c, peer)
    except _ProcUnavail:
        return reply(c.xid, stat=PROC_UNAVAIL)
    except (struct.error, IndexError):
        from .rpc import GARBAGE_ARGS

        return reply(c.xid, stat=GARBAGE_ARGS)
    return None
