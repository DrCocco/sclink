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
import struct
import time
from dataclasses import dataclass, field

log = logging.getLogger("pclink.ufcb")

CMD_LINK, CMD_STATUS, CMD_WINDOW, CMD_SCROLL, CMD_ENTER, CMD_CLEAR, CMD_MUSICINFO, CMD_HOTLIST, CMD_TITLE = range(1, 10)
CMD_NAMES = {1: "Link", 2: "Status", 3: "Window", 4: "Scroll", 5: "Enter", 6: "Clear", 7: "MusicInfo", 8: "HotList",
             9: "Title"}
ST_STATUS, ST_MUSIC, ST_TEXT, ST_EMPTY, ST_HOTLIST = 1, 2, 3, 4, 5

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


class UfcbServer:
    def __init__(self):
        self.players: dict[tuple[str, int], PlayerSession] = {}

    def load(self, player_no: int | None, track: TrackInfo) -> list[PlayerSession]:
        """Queue a track; it is delivered with the next Status reply and the player loads it."""
        hit = [s for s in self.players.values() if s.linked and (player_no is None or s.player_no == player_no)]
        for s in hit:
            s.pending = track
            s.current = track
            s.counter += 1
        return hit

    def handle(self, body: bytes, peer) -> bytes:
        player_no, cmd, ln = struct.unpack_from(">HHI", body, 0)
        req = body[8 : 8 + ln]
        s = self.players.get((peer[0], player_no))
        if s is None:
            s = self.players[(peer[0], player_no)] = PlayerSession(peer[0], player_no)
        s.last_seen = time.monotonic()
        params = req[4:]
        out = self._handle(s, cmd, params)
        return struct.pack(">HHI", player_no, cmd, len(out)) + out

    def _status(self, s: PlayerSession) -> bytes:
        if s.pending is not None:
            return response(ST_MUSIC, status2(s.pending))
        return response(ST_STATUS, status1(s.counter))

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
            return response(ST_TEXT, status3(s.current, fieldno))
        if cmd == CMD_HOTLIST:
            if s.pending is not None:
                return self._status(s)
            return response(ST_HOTLIST, status5(len(p) >= 1 and p[0] == 0))
        if cmd == CMD_TITLE:
            if len(p) >= 4:
                n = struct.unpack_from("<H", p, 2)[0]
                s.title = p[4 : 4 + 2 * n].decode("utf-16-le", "replace")
                log.info("player %d loaded: %s", s.player_no, s.title)
            return self._status(s)
        # Window / Scroll / Enter / Clear: no browsing UI yet, just report status
        return self._status(s)
