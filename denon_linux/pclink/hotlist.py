"""Shared hot list files of PC-Link (Engine PlayerLink::HotList), kept in the export root.

SHRHTHDR.dat: u32 0, u32 active_count, then one 4-byte slot per record: u8 valid, u8 flag, u16 player_no
SHRHTLST.dat: u32 record_count, then records of 0xA0A bytes, parallel to the header slots:
              s16 bpm, genre[256], artist[256], album[256], title[256], path[260]  (UCS-2 LE, NUL padded)
player_no 0 = an item added on the computer (path on the computer's volume).
Players lock the files with HotList 0 (write access, one holder, 5 s timeout), write them over NFS
(SETATTR truncate + WRITE) and release with HotList 1. All integers little-endian (Engine is x86).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

HDR_NAME, LST_NAME = "SHRHTHDR.dat", "SHRHTLST.dat"
RECORD_SIZE = 0xA0A
MAX_PER_PLAYER = 100


def _ucs2(b: bytes) -> str:
    return b.decode("utf-16-le", "replace").split("\x00")[0]


def _enc(s: str, n: int) -> bytes:
    s = "".join(c if ord(c) < 0x10000 else "?" for c in s)[: n - 1]
    return s.encode("utf-16-le").ljust(2 * n, b"\x00")


@dataclass
class HotItem:
    player_no: int
    path: str
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    bpm: int = 0
    valid: bool = True
    flag: int = 0

    def record(self) -> bytes:
        return (struct.pack("<h", self.bpm) + _enc(self.genre, 256) + _enc(self.artist, 256)
                + _enc(self.album, 256) + _enc(self.title, 256) + _enc(self.path, 260))


def parse(hdr: bytes, lst: bytes) -> list[HotItem]:
    """All slots, deleted ones included (valid=False), in file order."""
    items = []
    n = (len(hdr) - 8) // 4 if len(hdr) >= 8 else 0
    for i in range(n):
        valid, flag, player = struct.unpack_from("<BBH", hdr, 8 + 4 * i)
        off = 4 + i * RECORD_SIZE
        if off + RECORD_SIZE > len(lst):
            break
        bpm = struct.unpack_from("<h", lst, off)[0]
        f = [_ucs2(lst[off + 2 + 512 * k: off + 2 + 512 * (k + 1)]) for k in range(4)]
        path = _ucs2(lst[off + 2 + 2048: off + RECORD_SIZE])
        items.append(HotItem(player, path, title=f[3], artist=f[1], album=f[2], genre=f[0], bpm=bpm,
                             valid=bool(valid), flag=flag))
    return items


def build(items: list[HotItem]) -> tuple[bytes, bytes]:
    """Files holding only the valid items (deleted slots compacted away)."""
    live = [i for i in items if i.valid]
    hdr = struct.pack("<II", 0, len(live)) + b"".join(struct.pack("<BBH", 1, i.flag, i.player_no) for i in live)
    lst = struct.pack("<I", len(live)) + b"".join(i.record() for i in live)
    return hdr, lst


def read(state_dir: Path) -> list[HotItem]:
    try:
        return parse((state_dir / HDR_NAME).read_bytes(), (state_dir / LST_NAME).read_bytes())
    except FileNotFoundError:
        return []


def write(state_dir: Path, items: list[HotItem]) -> None:
    hdr, lst = build(items)
    (state_dir / LST_NAME).write_bytes(lst)
    (state_dir / HDR_NAME).write_bytes(hdr)


def append(state_dir: Path, item: HotItem) -> bool:
    items = [i for i in read(state_dir) if i.valid]
    if any(i.path == item.path and i.player_no == item.player_no for i in items):
        return False
    if sum(i.player_no == item.player_no for i in items) >= MAX_PER_PLAYER:
        return False
    write(state_dir, items + [item])
    return True


def remove(state_dir: Path, path: str, player_no: int | None = None) -> bool:
    items = [i for i in read(state_dir) if i.valid]
    keep = [i for i in items if not (i.path == path and (player_no is None or i.player_no == player_no))]
    if len(keep) == len(items):
        return False
    write(state_dir, keep)
    return True
