"""Engine 1.x list files: playlists (.dpl), crates (crate.dcl), history and recent lists.

Layout (all little-endian):
    uint32 count
    uint32 track_id[count]    # ids of records in the EGI music master index
    uint32 crc                # CRC-32/MPEG-2 over every preceding byte

Found in DENONDJ2/.PLAYLIST/<name>.dpl, .CRATE/<name>/crate.dcl (sub-crates are nested dirs),
.HISTORY/History.dpl and .RECENT/Recent.dpl. Engine writes them in PlayerPlaylistFileWriter::Process.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path


def _make_table() -> list[int]:
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if c & 0x80000000 else (c << 1) & 0xFFFFFFFF
        table.append(c)
    return table


_TABLE = _make_table()


def crc32_mpeg2(data: bytes, crc: int = 0xFFFFFFFF) -> int:
    """MSB-first CRC-32, poly 0x04C11DB7, init 0xFFFFFFFF, no final xor (Engine's CRC::CalculateCRC32)."""
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _TABLE[b ^ (crc >> 24)]
    return crc


class ListFileError(ValueError):
    pass


@dataclass
class ListFile:
    track_ids: list[int]
    crc_ok: bool = True

    @classmethod
    def parse(cls, data: bytes, strict: bool = False) -> "ListFile":
        if len(data) < 8:
            raise ListFileError("file too short")
        (count,) = struct.unpack_from("<I", data, 0)
        if len(data) != 8 + 4 * count:
            raise ListFileError(f"size {len(data)} does not match count {count}")
        ids = list(struct.unpack_from(f"<{count}I", data, 4))
        (stored,) = struct.unpack_from("<I", data, len(data) - 4)
        ok = stored == crc32_mpeg2(data[:-4])
        if strict and not ok:
            raise ListFileError("CRC mismatch")
        return cls(ids, ok)

    @classmethod
    def read(cls, path: str | Path, strict: bool = False) -> "ListFile":
        return cls.parse(Path(path).read_bytes(), strict)

    def to_bytes(self) -> bytes:
        body = struct.pack(f"<I{len(self.track_ids)}I", len(self.track_ids), *self.track_ids)
        return body + struct.pack("<I", crc32_mpeg2(body))
