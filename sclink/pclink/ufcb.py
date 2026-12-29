"""PlayerLink "UFCB" command channel: ONC RPC prog 0x44264D v1 proc 1 on UDP 17485 (player -> computer).

Reverse engineered from Engine 1.5.2 (PlayerLink::DMServer) and captures; see docs/playerlink.md.

RPC argument / result body (big-endian):  u8 0, u8 player_no, u16 cmd, u32 len, data[len]
Request data (little-endian):  u16 len, u8 flags, u8 checksum, params...
Response data (little-endian): RPC_HEADER (12 bytes) + payload
  RPC_HEADER = s16 1, s16 status_type, s16 len(payload)+12, u8 0, u8 checksum, s16 elm2[2]
  checksum   = (sum of header bytes with checksum 0 + sum of payload bytes) & 0xff
Status types: 1 status (STATUS1), 2 track to load (STATUS2), 3 text for the display (STATUS3),
              4 empty, 5 hot list access (STATUS5).
"""
from __future__ import annotations

import logging
import os
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("pclink.ufcb")

CMD_LINK, CMD_STATUS, CMD_WINDOW, CMD_SCROLL, CMD_ENTER, CMD_CLEAR, CMD_MUSICINFO, CMD_HOTLIST, CMD_TITLE = range(1, 10)
CMD_NAMES = {1: "Link", 2: "Status", 3: "Window", 4: "Scroll", 5: "Enter", 6: "Clear", 7: "MusicInfo", 8: "HotList",
             9: "Title"}
ST_STATUS, ST_MUSIC, ST_TEXT, ST_EMPTY, ST_HOTLIST = 1, 2, 3, 4, 5
# Status play_state values observed on the SC2900 (Engine marks a track as played on 1)
PLAY_STATE_PLAY, PLAY_STATE_PAUSE, PLAY_STATE_CUE = 1, 2, 3
MAX_PLAYER_NO = 8  # the player number shown on the display (1-4 in practice)
SESSION_TIMEOUT = 600

# MusicInfo field ids (DMServer::userCb_MusicInfo)
FIELD_GENRE, FIELD_ARTIST, FIELD_ALBUM, FIELD_TITLE, FIELD_FILENAME, FIELD_DIRECTORY = range(6)


@dataclass
class TrackInfo:
    path: str
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    bpm: int = 0

    def field(self, n: int) -> str:
        if n == FIELD_GENRE:
            return self.genre
        if n == FIELD_ARTIST:
            return self.artist
        if n == FIELD_ALBUM:
            return self.album
        if n == FIELD_TITLE:
            return self.title
        if n == FIELD_FILENAME:
            return self.path.rsplit("/", 1)[-1]
        if n == FIELD_DIRECTORY:
            return self.path.rsplit("/", 1)[0] + "/"
        return ""


def ucs2(s: str, n: int) -> bytes:
    """Fixed array of n UTF-16LE code units, '?' for characters outside the BMP (like utf8_to_ucs2(...,0x3f))."""
    s = "".join(c if ord(c) < 0x10000 else "?" for c in s)[: n - 1]
    return s.encode("utf-16-le").ljust(2 * n, b"\x00")


def status1(counter: int) -> bytes:
    return struct.pack("<hh4h", counter & 0x7FFF, 0, 0, 1, 2, 3)


def status2(t: TrackInfo) -> bytes:
    return (struct.pack("<hh", 0, t.bpm) + ucs2(t.genre, 256) + ucs2(t.artist, 256) + ucs2(t.album, 256)
            + ucs2(t.title, 256) + ucs2(t.path, 260) + struct.pack("<hh", 0, 0))


def status3(t: TrackInfo | None, fieldno: int) -> bytes:
    if t is None:
        return struct.pack("<hhhh", 0, 0, fieldno, 0) + struct.pack("<h", 0)
    text = "".join(c if ord(c) < 0x10000 else "?" for c in t.field(fieldno))[:511]
    return struct.pack("<hhhh", 1, t.bpm, fieldno, len(text)) + text.encode("utf-16-le") + struct.pack("<h", 0)


def status5(granted: bool) -> bytes:
    return struct.pack("<hh", 1 if granted else 0, 0)


def response(status_type: int, payload: bytes, elm2: tuple[int, int] = (0, 8)) -> bytes:
    hdr = bytearray(struct.pack("<hhhBBhh", 1, status_type, len(payload) + 12, 0, 0, *elm2))
    hdr[7] = (sum(hdr) + sum(payload)) & 0xFF
    return bytes(hdr) + payload


def default_state_dir() -> Path:
    """Where the shared hot list lives (~/.local/share/sclink/DENONDJ2)."""
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    new, old = base / "sclink", base / "denon-linux"  # old name of the project
    if old.is_dir() and not new.exists():
        old.rename(new)
    return new / "DENONDJ2"


@dataclass
class PlayerSession:
    ip: str
    player_no: int
    linked: bool = False
    counter: int = 0
    pending: TrackInfo | None = None  # sent as STATUS2 until the player confirms it
    current: TrackInfo | None = None  # selected / last loaded track (for MusicInfo)
    play_state: int = -1
    storage: int = -1
    volume: str = ""
    title: str = ""
    last_seen: float = field(default_factory=time.monotonic)
    browser: object = None  # browser.Browser
    shown_version: int = -1


class UfcbServer:
    def __init__(self, library=None, hotlist_dir: Path | None = None):
        self.players: dict[tuple[str, int], PlayerSession] = {}
        self.library = library  # browser.Library, enables browsing from the player
        self.hotlist_dir = hotlist_dir or default_state_dir()
        self.hotlist_holder: int | None = None  # player_no holding write access to the shared hot list
        self.hotlist_since = 0.0
        self._hotlist_before: tuple[bytes, bytes] = (b"", b"")

    def _hotlist_files(self) -> tuple[bytes, bytes]:
        from . import hotlist

        def rd(name):
            try:
                return (self.hotlist_dir / name).read_bytes()
            except OSError:
                return b""
        return rd(hotlist.HDR_NAME), rd(hotlist.LST_NAME)

    def _hotlist_access(self, s: PlayerSession, release: bool) -> bool:
        """HotList::GetWriteAccess / ReleaseWriteAccess: one holder at a time, a stale lock expires after 5 s."""
        from . import hotlist

        now = time.monotonic()
        if not release:
            if self.hotlist_holder not in (None, s.player_no) and now - self.hotlist_since < 5:
                log.info("player %d hot list write access denied (held by player %d)", s.player_no,
                         self.hotlist_holder)
                return False
            self.hotlist_holder, self.hotlist_since = s.player_no, now
            self._hotlist_before = self._hotlist_files()
            log.info("player %d hot list write access granted", s.player_no)
            return True
        if self.hotlist_holder == s.player_no:
            self.hotlist_holder = None
        hdr, lst = self._hotlist_files()
        if (hdr, lst) != self._hotlist_before:
            log.info("player %d hot list written: header %s, list %d bytes", s.player_no, hdr[:64].hex(), len(lst))
        items = hotlist.parse(hdr, lst)
        log.info("player %d released hot list: %d items", s.player_no, sum(i.valid for i in items))
        for i in items:
            log.info("  %s player %d flag %d: %s (%s)", "+" if i.valid else "-", i.player_no, i.flag, i.title, i.path)
        return False

    def load(self, player_no: int | None, track: TrackInfo, force: bool = False) -> list[PlayerSession]:
        """Queue a track; it is delivered with the next Status reply and the player loads it.
        Players that are playing are skipped unless force is set."""
        hit = [s for s in self.players.values() if s.linked and (player_no is None or s.player_no == player_no)
               and (force or s.play_state != PLAY_STATE_PLAY)]
        for s in hit:
            s.pending = track
            s.current = track
            s.counter += 1
        return hit

    def handle(self, body: bytes, peer) -> bytes:
        player_no, cmd, ln = struct.unpack_from(">HHI", body, 0)
        req = body[8 : 8 + ln]
        if not 1 <= player_no <= MAX_PLAYER_NO:
            return b""
        s = self.players.get((peer[0], player_no))
        if s is None:
            self._prune()
            s = self.players[(peer[0], player_no)] = PlayerSession(peer[0], player_no)
            if self.library is not None:
                from .browser import Browser

                s.browser = Browser(self.library)
        s.last_seen = time.monotonic()
        params = req[4:]
        out = self._handle(s, cmd, params)
        return struct.pack(">HHI", player_no, cmd, len(out)) + out

    def share_cursor(self, s: PlayerSession):
        """Players showing the same list chosen on the computer share one cursor."""
        b = s.browser
        if b is None or not b.pinned or b.selected_track() is None:
            return
        for o in self.players.values():
            if o is not s and o.browser is not None and o.browser.same_list(b) \
                    and o.browser.track_index != b.track_index:
                o.browser.set_index(b.track_index)

    def _prune(self):
        """Forget sessions silent for a while (a linked player sends Status every ~50 ms)."""
        now = time.monotonic()
        for k in [k for k, s in self.players.items() if now - s.last_seen > SESSION_TIMEOUT]:
            log.info("player %d at %s: forgotten after %d s of silence", k[1], k[0], SESSION_TIMEOUT)
            del self.players[k]

    def _elm2(self, s: PlayerSession) -> tuple[int, int]:
        return s.browser.elm2() if s.browser is not None else (0, 8)

    def _status(self, s: PlayerSession) -> bytes:
        if s.pending is not None:
            return response(ST_MUSIC, status2(s.pending), self._elm2(s))
        if s.browser is not None and s.browser.version != s.shown_version:
            # the counter tells the player that the selection changed and it should ask MusicInfo again
            s.shown_version = s.browser.version
            s.counter += 1
        return response(ST_STATUS, status1(s.counter), self._elm2(s))

    def _handle(self, s: PlayerSession, cmd: int, p: bytes) -> bytes:
        name = CMD_NAMES.get(cmd, str(cmd))
        if cmd != CMD_STATUS:
            log.debug("player %d %s %s", s.player_no, name, p.hex())
        if cmd == CMD_LINK:
            if len(p) >= 9:
                player_ip, pc_ip = p[0:4], p[4:8]
                connect = p[8] != 0
                s.linked = connect
                log.info("player %d (%s) %s, PC address %s", s.player_no, ".".join(map(str, player_ip)),
                         "linked" if connect else "unlinked", ".".join(map(str, pc_ip)))
            return self._status(s)
        if cmd == CMD_STATUS:
            if len(p) >= 20:
                state, confirmed, storage = p[0], p[1], p[2]
                volume = p[4:20].split(b"\x00")[0].decode("latin1")
                if confirmed and s.pending is not None:
                    log.info("player %d confirmed track %s", s.player_no, s.pending.path)
                    s.pending = None
                if (state, storage, volume) != (s.play_state, s.storage, s.volume):
                    log.info("player %d status: state=%d storage=%d volume=%r", s.player_no, state, storage, volume)
                    s.play_state, s.storage, s.volume = state, storage, volume
            s.linked = True
            return self._status(s)
        if cmd == CMD_MUSICINFO:
            if s.pending is not None:
                return self._status(s)
            fieldno = p[2] if len(p) >= 3 else FIELD_TITLE
            shown = s.browser.display(fieldno) if s.browser is not None else s.current
            if shown is not None:
                log.debug("player %d display field %d: %s", s.player_no, fieldno, shown.field(fieldno))
            return response(ST_TEXT, status3(shown, fieldno), self._elm2(s))
        if cmd == CMD_HOTLIST:
            if s.pending is not None:
                return self._status(s)
            granted = self._hotlist_access(s, release=len(p) >= 1 and p[0] != 0)
            return response(ST_HOTLIST, status5(granted), self._elm2(s))
        if cmd == CMD_TITLE:
            if len(p) >= 4:
                n = struct.unpack_from("<H", p, 2)[0]
                s.title = p[4 : 4 + 2 * n].decode("utf-16-le", "replace")
                log.info("player %d loaded: %s", s.player_no, s.title)
            return self._status(s)
        b = s.browser
        if b is not None and len(p) >= 1:
            if cmd == CMD_WINDOW:
                b.window(p[0])
            elif cmd == CMD_SCROLL:
                b.scroll(p[0] != 0)
                self.share_cursor(s)
            elif cmd == CMD_ENTER:
                t = b.enter(p[0])
                if t is not None and s.play_state == PLAY_STATE_PLAY:
                    log.info("player %d is playing, not loading %s", s.player_no, t.path)
                    b.notice("PLAYING - pause to load")
                    t = None
                if t is not None:
                    log.info("player %d selected %s", s.player_no, t.path)
                    s.pending = t
                    s.current = t
                    s.counter += 1
                    self.on_load(t)
            elif cmd == CMD_CLEAR:
                b.clear(p[0])
            log.info("player %d %s %d -> window %d, source %r, filters %s", s.player_no, name, p[0], b.active,
                     b.source.name if b.source else None, b.filters)
        return self._status(s)

    def on_load(self, track: TrackInfo):
        """Hook: called when the player picks a track (the server adds "/" to the exports)."""
