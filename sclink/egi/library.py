"""An Engine 1.x library as found on a USB drive (or in Engine's local library folder).

    <root>/DENONDJ2/egiWork/*.egi
    <root>/DENONDJ2/.PLAYLIST/<name>.dpl
    <root>/DENONDJ2/.CRATE/<name>[/<sub>...]/crate.dcl
    <root>/DENONDJ2/.HISTORY/History.dpl
    <root>/DENONDJ2/.RECENT/Recent.dpl
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .listfile import ListFile
from .reader import EgiDatabase, Track, read_tracks


@dataclass
class TrackList:
    name: str  # crates use "Parent/Child" names
    track_ids: list[int]
    crc_ok: bool = True


@dataclass
class Library:
    root: Path  # the folder that contains DENONDJ2
    tracks: dict[int, Track]
    playlists: list[TrackList] = field(default_factory=list)
    crates: list[TrackList] = field(default_factory=list)
    history: TrackList | None = None
    recent: TrackList | None = None

    @classmethod
    def open(cls, path: str | Path) -> "Library":
        path = Path(path)
        if (path / "DENONDJ2").is_dir():
            root, dj = path, path / "DENONDJ2"
        elif path.name == "DENONDJ2":
            root, dj = path.parent, path
        else:
            raise FileNotFoundError(f"no DENONDJ2 folder in {path}")
        lib = cls(root=root, tracks=read_tracks(EgiDatabase(dj / "egiWork")))
        for f in sorted((dj / ".PLAYLIST").glob("*.dpl")):
            lf = ListFile.read(f)
            lib.playlists.append(TrackList(f.stem, lf.track_ids, lf.crc_ok))
        crate_dir = dj / ".CRATE"
        for f in sorted(crate_dir.rglob("crate.dcl")):
            lf = ListFile.read(f)
            name = f.parent.relative_to(crate_dir).as_posix()
            lib.crates.append(TrackList(name, lf.track_ids, lf.crc_ok))
        for attr, rel in (("history", ".HISTORY/History.dpl"), ("recent", ".RECENT/Recent.dpl")):
            f = dj / rel
            if f.exists():
                lf = ListFile.read(f)
                setattr(lib, attr, TrackList(f.stem, lf.track_ids, lf.crc_ok))
        return lib

    def resolve(self, tl: TrackList) -> tuple[list[Track], list[int]]:
        """Return (tracks, missing_ids) for a list."""
        found, missing = [], []
        for tid in tl.track_ids:
            t = self.tracks.get(tid)
            (found.append(t) if t else missing.append(tid))
        return found, missing
