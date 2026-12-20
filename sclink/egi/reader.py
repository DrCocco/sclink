"""Read-only access to an Engine 1.x "EGI" database (the egiWork folder).

Format notes are in docs/egi-format.md. In short:
  * egiWork/N.egi files are paged (page size from 0.egi header, 16 KiB on all samples seen).
    Each file starts with "55" (0x3535), u16 block type, u16 2, u16 1. The engine addresses
    blocks as (type, number), and the file holding a given type is the one whose header carries it.
  * 0.egi holds the index catalog: 0x8c-byte descriptors starting at 0xC010.
  * B-tree nodes: u32 prev, u32 next, u32 rightmost child (0 = leaf), u32 count, then entries.
    Fixed-size entries in internal nodes are (u32 child, key). Leaf entries are (data, key).
  * M-tree ("master") index: a descriptor block holds an inner B-tree keyed by record id. Its data
    is a pointer into a variable-row heap ("vrow"); rows can span chained blocks.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

MAGIC = 0x3535
CATALOG_OFFSET = 0xC010
CATALOG_ENTRY = 0x8C


class EgiError(ValueError):
    pass


def decode_utf16z(raw: bytes) -> str:
    """Decode a NUL-terminated UTF-16LE string (rows are padded with extra NULs)."""
    for i in range(0, len(raw) - 1, 2):
        if raw[i] == 0 and raw[i + 1] == 0:
            raw = raw[:i]
            break
    return raw.decode("utf-16-le", errors="replace")


class EgiDatabase:
    def __init__(self, egi_dir: str | Path):
        self.dir = Path(egi_dir)
        header = (self.dir / "0.egi").read_bytes()
        if struct.unpack_from("<H", header, 0)[0] != MAGIC:
            raise EgiError("0.egi: bad magic")
        self.page_size = struct.unpack_from("<H", header, 8)[0]
        if self.page_size not in (0x1000, 0x2000, 0x4000, 0x8000):
            raise EgiError(f"unexpected page size {self.page_size:#x}")
        self._files: dict[int, bytes] = {}
        for f in sorted(self.dir.glob("*.egi")):
            data = f.read_bytes()
            magic, btype = struct.unpack_from("<HH", data, 0)
            if magic != MAGIC:
                raise EgiError(f"{f.name}: bad magic")
            self._files[btype] = data
        self.catalog = self._read_catalog(header)

    # -- low level -------------------------------------------------------
    def page(self, btype: int, number: int) -> bytes:
        data = self._files[btype]
        start = number * self.page_size
        if start + self.page_size > len(data):
            raise EgiError(f"block {number} of type {btype} beyond end of file")
        return data[start : start + self.page_size]

    @staticmethod
    def _read_catalog(header: bytes) -> dict[str, bytes]:
        cat = {}
        off = CATALOG_OFFSET
        while off + CATALOG_ENTRY <= len(header):
            entry = header[off : off + CATALOG_ENTRY]
            if not any(entry):
                break
            name = entry[0x12:0x32].split(b"\0")[0].decode("ascii")
            cat[name] = entry
            off += CATALOG_ENTRY
        return cat

    def walk_fixed_btree(self, btype: int, root: int, entry_size: int, key_size: int = 4) -> list[bytes]:
        """Return all leaf entries of a fixed-entry B-tree, in key order."""
        out: list[bytes] = []
        stack = [root]
        seen = set()
        while stack:
            node = stack.pop()
            if node in seen:
                raise EgiError(f"cycle at block {node}")
            seen.add(node)
            b = self.page(btype, node)
            _prev, _next, right, count = struct.unpack_from("<4I", b, 0)
            room = (self.page_size - 0x10) // (entry_size if right == 0 else 4 + key_size)
            if count > room:
                raise EgiError(f"block {node}: {count} entries do not fit in a page")
            if right == 0:
                out.extend(b[0x10 + i * entry_size : 0x10 + (i + 1) * entry_size] for i in range(count))
                continue
            step = 4 + key_size
            children = [struct.unpack_from("<I", b, 0x10 + i * step)[0] for i in range(count)]
            children.append(right)
            stack.extend(reversed(children))  # process left to right
        return out

    def _vrow_get(self, btype: int, ptr: int, shift: int, unit: int, size_len: int) -> tuple[str, bytes]:
        blk = ptr >> shift
        off = (ptr & ((1 << shift) - 1)) * unit
        buf = bytearray()
        page = self.page(btype, blk)
        visited = {blk}

        def take(n: int) -> bytes:
            nonlocal page, off
            res = bytearray()
            while n:
                if off >= self.page_size:
                    nxt = struct.unpack_from("<I", page, 4)[0]
                    if nxt in visited:
                        raise EgiError(f"cycle in the row chain at block {nxt}")
                    visited.add(nxt)
                    page = self.page(btype, nxt)
                    off = 8
                chunk = min(n, self.page_size - off)
                res += page[off : off + chunk]
                off += chunk
                n -= chunk
            return bytes(res)

        tag = chr(take(1)[0])
        size = int.from_bytes(take(size_len), "little")
        if size > len(self._files[btype]):
            raise EgiError(f"row of {size} bytes is larger than the database")
        buf += take(size)
        return tag, bytes(buf)

    def master(self, name: str) -> dict[int, bytes]:
        """Read an M-tree master index (e.g. MSC_MST, ART_MST) as {id: raw row}."""
        try:
            entry = self.catalog[name]
        except KeyError:
            raise EgiError(f"index {name} not found") from None
        desc_block = struct.unpack_from("<I", entry, 0x34)[0]
        desc = self.page(1, desc_block)
        root = struct.unpack_from("<I", desc, 0x34)[0]
        unit, size_len, shift, vtype = struct.unpack_from("<4H", desc, 0x6C + 0x14)
        rows = {}
        for e in self.walk_fixed_btree(1, root, 8):
            ptr, key = struct.unpack("<II", e)
            tag, data = self._vrow_get(vtype, ptr, shift, unit, size_len)
            if tag == "t":
                rows[key] = data
        return rows

    def strings(self, name: str) -> dict[int, str]:
        return {k: decode_utf16z(v) for k, v in self.master(name).items()}


@dataclass
class Track:
    id: int
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    comment: str = ""
    key: str = ""
    label: str = ""
    directory: str = ""
    filename: str = ""
    bpm: int | None = None
    year: int | None = None
    date_added: date | None = None
    duration: int | None = None  # seconds
    track_number: int | None = None
    bitrate: int | None = None  # kbps
    play_count: int | None = None
    raw: tuple[int, ...] = field(default=(), repr=False)

    @property
    def path(self) -> str:
        """Path relative to the drive root, using '/' separators."""
        return self.directory + self.filename


def _minus1(v: int) -> int | None:
    return v - 1 if v > 0 else None


def _decode_date(v: int) -> date | None:
    day, month, year = v & 0xFF, (v >> 8) & 0xFF, v >> 16
    try:
        return date(year, month + 1, day) if year else None
    except ValueError:
        return None


# MSC_MST row layout: 15 little-endian u32 (see EgiAppli::regMusicMaster)
_ROW = struct.Struct("<15I")


def read_tracks(db: EgiDatabase) -> dict[int, Track]:
    names = {
        "genre": db.strings("GNR_MST"),
        "artist": db.strings("ART_MST"),
        "album": db.strings("ALB_MST"),
        "directory": db.strings("PTH_MST"),
        "comment": db.strings("CMM_MST"),
        "key": db.strings("MSK_MST"),
        "label": db.strings("LBL_MST"),
        "filename": db.strings("FNM_MST"),
    }
    titles = db.strings("MSC_TITLE")
    tracks = {}
    for tid, raw in db.master("MSC_MST").items():
        if len(raw) < _ROW.size:
            raise EgiError(f"track {tid}: short row ({len(raw)} bytes)")
        r = _ROW.unpack_from(raw)
        tracks[tid] = Track(
            id=tid,
            title=titles.get(tid, ""),
            genre=names["genre"].get(r[0], ""),
            artist=names["artist"].get(r[1], ""),
            album=names["album"].get(r[2], ""),
            directory=names["directory"].get(r[3], ""),
            comment=names["comment"].get(r[4], ""),
            key=names["key"].get(r[5], ""),
            bpm=_minus1(r[6]),
            play_count=_minus1(r[7]),
            year=_minus1(r[8]),
            date_added=_decode_date(r[9]),
            duration=_minus1(r[10]),
            track_number=_minus1(r[11]),
            bitrate=_minus1(r[12]),
            label=names["label"].get(r[13], ""),
            filename=names["filename"].get(r[14], ""),
            raw=r,
        )
    return tracks
