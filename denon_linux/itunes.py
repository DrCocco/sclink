"""Read an iTunes library export (`iTunes Music Library.xml` / `iTunes Library.xml`, an XML plist).

Only what a DJ library needs: track locations, BPM, play counts, and the user's playlists (with their
folder). Smart playlists and iTunes' own lists (Music, Podcasts, ...) are flagged so callers can skip them.
"""
from __future__ import annotations

import plistlib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit


@dataclass
class ITunesTrack:
    id: int
    path: str | None  # absolute path on the Mac, NFC
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    bpm: int = 0
    play_count: int = 0
    rating: int = 0  # 0-100, 20 per star
    size: int = 0
    duration_ms: int = 0
    kind: str = ""


@dataclass
class ITunesPlaylist:
    name: str
    track_ids: list[int]
    smart: bool = False
    system: bool = False  # Library, Music, Podcasts, ... (Master or Distinguished Kind)
    folder: str | None = None  # parent folder name, "A/B" when nested
    is_folder: bool = False
    persistent_id: str = ""


@dataclass
class ITunesLibrary:
    tracks: dict[int, ITunesTrack] = field(default_factory=dict)
    playlists: list[ITunesPlaylist] = field(default_factory=list)
    music_folder: str | None = None
    version: str = ""

    @classmethod
    def load(cls, xml: str | Path) -> "ITunesLibrary":
        with open(xml, "rb") as f:
            d = plistlib.load(f)
        lib = cls(version=d.get("Application Version", ""))
        mf = d.get("Music Folder")
        lib.music_folder = _url_path(mf) if mf else None
        for tid, t in d.get("Tracks", {}).items():
            loc = t.get("Location")
            lib.tracks[int(tid)] = ITunesTrack(
                id=int(tid), path=_url_path(loc) if loc else None, title=t.get("Name", ""),
                artist=t.get("Artist", ""), album=t.get("Album", ""), genre=t.get("Genre", ""),
                bpm=int(t.get("BPM", 0) or 0), play_count=int(t.get("Play Count", 0) or 0),
                rating=int(t.get("Rating", 0) or 0), size=int(t.get("Size", 0) or 0),
                duration_ms=int(t.get("Total Time", 0) or 0), kind=t.get("Kind", ""),
            )
        raw = d.get("Playlists", [])
        names = {p.get("Playlist Persistent ID"): (p.get("Name", ""), p.get("Parent Persistent ID")) for p in raw}

        def folder_of(pid):
            parts = []
            while pid and pid in names:
                name, pid = names[pid]
                parts.append(name)
            return "/".join(reversed(parts)) or None

        for p in raw:
            lib.playlists.append(ITunesPlaylist(
                name=p.get("Name", ""),
                track_ids=[int(i["Track ID"]) for i in p.get("Playlist Items", []) if "Track ID" in i],
                smart="Smart Info" in p,
                system=bool(p.get("Master")) or "Distinguished Kind" in p,
                folder=folder_of(p.get("Parent Persistent ID")),
                is_folder=bool(p.get("Folder")),
                persistent_id=p.get("Playlist Persistent ID", ""),
            ))
        return lib

    def user_playlists(self, skip_smart: bool = True) -> list[ITunesPlaylist]:
        return [p for p in self.playlists if not p.system and not p.is_folder and not (skip_smart and p.smart)]


def _url_path(url: str) -> str:
    """file://localhost/Users/x/Music/a%20b.mp3 -> /Users/x/Music/a b.mp3 (NFC)."""
    return unicodedata.normalize("NFC", unquote(urlsplit(url).path))
