"""Emulation of Engine's browser, driven by the player's knob and buttons over PC-Link.

With Engine the player only moved the selection on the computer screen, and its display showed the track
selected in Engine's track list. We have no screen, so the display gets the name of whatever is selected
(playlist, crate, folder, filter value or track).

Player windows (PlayerLink::DMServer windowToTargetItem / targetItemToActive, Engine 1.5.2):
  0-3 filter panes       4 search          5 playlists     6 crates
  7 hot list             8 track list      9 folders
"""
from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .ufcb import TrackInfo

log = logging.getLogger("pclink.browser")

W_PANES = (0, 1, 2, 3)
W_SEARCH, W_PLAYLISTS, W_CRATES, W_HOTLIST, W_TRACKS, W_FOLDERS = 4, 5, 6, 7, 8, 9
AUDIO_EXT = {".mp3", ".m4a", ".mp4", ".aac", ".wav", ".aif", ".aiff"}
# filter pane -> TrackInfo attribute; the player asks MusicInfo field (window - 1) for windows 1-3
PANE_ATTR = {0: "bpm", 1: "genre", 2: "artist", 3: "album"}
PANE_LABEL = {0: "BPM", 1: "Genre", 2: "Artist", 3: "Album"}


@dataclass
class Source:
    name: str
    tracks: list[TrackInfo]


@dataclass
class TreeItem:
    name: str
    load: object  # callable returning list[TrackInfo]
    children: object = None  # callable returning list[TreeItem] (folders)


class Library:
    """Tracks, playlists and crates from Mixxx, plus folder browsing of the shared roots."""

    def __init__(self, roots: list[Path], mixxx_db: Path | None):
        self.roots = roots
        self.db = mixxx_db or Path.home() / ".mixxx" / "mixxxdb.sqlite"
        self._by_id: dict[int, TrackInfo] = {}
        self._by_path: dict[str, TrackInfo] = {}
        self.reload()

    def _con(self):
        return sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)

    def reload(self):
        self._by_id.clear()
        self._by_path.clear()
        if not self.db.exists():
            return
        con = self._con()
        try:
            for tid, loc, title, artist, album, genre, bpm in con.execute(
                "SELECT l.id, tl.location, l.title, l.artist, l.album, l.genre, l.bpm FROM library l "
                "JOIN track_locations tl ON tl.id = l.location WHERE l.mixxx_deleted = 0 AND tl.fs_deleted = 0"
            ):
                if not any(str(loc).startswith(str(r) + "/") for r in self.roots):
                    continue
                t = TrackInfo(path=loc, title=title or Path(loc).stem, artist=artist or "", album=album or "",
                              genre=genre or "", bpm=int(round(bpm or 0)))
                self._by_id[tid] = t
                self._by_path[loc] = t
        finally:
            con.close()
        log.info("library: %d tracks from Mixxx", len(self._by_id))

    def track_for_path(self, p: Path) -> TrackInfo:
        return self._by_path.get(str(p)) or TrackInfo(path=str(p), title=p.stem)

    def all_tracks(self) -> list[TrackInfo]:
        return sorted(self._by_id.values(), key=lambda t: (t.artist.lower(), t.title.lower()))

    def _list(self, sql: str, args) -> list[TrackInfo]:
        con = self._con()
        try:
            return [self._by_id[r[0]] for r in con.execute(sql, args) if r[0] in self._by_id]
        finally:
            con.close()

    def playlists(self) -> list[TreeItem]:
        if not self.db.exists():
            return []
        con = self._con()
        try:
            rows = con.execute("SELECT id, name FROM Playlists WHERE hidden = 0 ORDER BY name COLLATE NOCASE").fetchall()
        finally:
            con.close()
        q = "SELECT track_id FROM PlaylistTracks WHERE playlist_id = ? ORDER BY position"
        return [TreeItem(name, lambda i=pid: self._list(q, (i,))) for pid, name in rows]

    def crates(self) -> list[TreeItem]:
        if not self.db.exists():
            return []
        con = self._con()
        try:
            rows = con.execute("SELECT id, name FROM crates WHERE show = 1 ORDER BY name COLLATE NOCASE").fetchall()
        finally:
            con.close()
        q = "SELECT crate_id, track_id FROM crate_tracks WHERE crate_id = ?"
        items = [TreeItem(name, lambda i=cid: sorted(self._list(q.replace("crate_id, track_id", "track_id"), (i,)),
                                                      key=lambda t: (t.artist.lower(), t.title.lower())))
                 for cid, name in rows]
        return [TreeItem("All tracks", self.all_tracks)] + items

    def folder_items(self, d: Path | None) -> list[TreeItem]:
        if d is None:
            return [TreeItem(r.name or str(r), lambda r=r: self.folder_tracks(r), lambda r=r: self.folder_items(r))
                    for r in self.roots]
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError:
            return []
        return [TreeItem(e.name, lambda p=Path(e.path): self.folder_tracks(p), lambda p=Path(e.path): self.folder_items(p))
                for e in entries if e.is_dir() and not e.name.startswith(".")]

    def folder_tracks(self, d: Path) -> list[TrackInfo]:
        try:
            files = sorted((e for e in os.scandir(d) if e.is_file() and Path(e.name).suffix.lower() in AUDIO_EXT
                            and not e.name.startswith(".")), key=lambda e: e.name.lower())
        except OSError:
            return []
        return [self.track_for_path(Path(e.path)) for e in files]


@dataclass
class TreeLevel:
    items: list[TreeItem]
    index: int = 0


@dataclass
class Browser:
    """Per-player browser state."""

    lib: Library
    active: int = W_TRACKS
    source: Source | None = None
    filters: dict[int, str] = field(default_factory=dict)  # pane -> value
    pane_index: dict[int, int] = field(default_factory=dict)
    track_index: int = 0
    trees: dict[int, list[TreeLevel]] = field(default_factory=dict)  # window -> stack of levels
    version: int = 0  # bumped whenever what the display shows changes
    origin: int | None = None  # tree window the current track list was opened from
    pinned: bool = False  # the track list was chosen on the computer (web UI)
    _notice: str | None = None  # one-shot message for the display

    # -- data ------------------------------------------------------------
    def _base_tracks(self) -> list[TrackInfo]:
        if self.source is None:
            self.source = Source("All tracks", self.lib.all_tracks())
        return self.source.tracks

    def _filtered(self, upto: int | None = None) -> list[TrackInfo]:
        out = self._base_tracks()
        for pane, value in sorted(self.filters.items()):
            if upto is not None and pane >= upto:
                continue
            out = [t for t in out if str(getattr(t, PANE_ATTR[pane])) == value]
        return out

    def tracks(self) -> list[TrackInfo]:
        return self._filtered()

    def pane_values(self, pane: int) -> list[str]:
        vals = {str(getattr(t, PANE_ATTR[pane])) for t in self._filtered(upto=pane)}
        vals.discard("")
        vals.discard("0")
        key = (lambda v: int(v)) if PANE_ATTR[pane] == "bpm" else str.lower
        return ["All"] + sorted(vals, key=key)

    def _tree(self, w: int) -> list[TreeLevel]:
        if w not in self.trees:
            items = {W_PLAYLISTS: self.lib.playlists, W_CRATES: self.lib.crates, W_HOTLIST: lambda: [],
                     W_FOLDERS: lambda: self.lib.folder_items(None)}[w]()
            self.trees[w] = [TreeLevel(items)]
        return self.trees[w]

    def _tree_item(self, w: int) -> TreeItem | None:
        lvl = self._tree(w)[-1]
        if not lvl.items:
            return None
        lvl.index = max(0, min(lvl.index, len(lvl.items) - 1))
        return lvl.items[lvl.index]

    def _select_tree_item(self, w: int):
        it = self._tree_item(w)
        if it is not None:
            self.source = Source(it.name, it.load())
            self.filters.clear()
            self.pane_index.clear()
            self.track_index = 0

    def selected_track(self) -> TrackInfo | None:
        ts = self.tracks()
        if not ts:
            return None
        self.track_index = max(0, min(self.track_index, len(ts) - 1))
        return ts[self.track_index]

    # -- computer (web UI) commands ---------------------------------------
    def set_view(self, name: str, tracks: list[TrackInfo], index: int | None = None):
        """Show a list chosen on the computer; the knob scrolls it and the knob push loads."""
        keep = self.selected_track() if index is None and self.active == W_TRACKS else None
        self.source = Source(name, tracks)
        self.filters.clear()
        self.pane_index.clear()
        self.active = W_TRACKS
        self.origin = None
        self.pinned = True
        if index is not None:
            self.track_index = index
        elif keep is not None and keep in tracks:
            self.track_index = tracks.index(keep)  # the selection stays on the same track if it is still listed
        else:
            self.track_index = 0
        self._changed()

    def set_index(self, index: int):
        self.active = W_TRACKS
        self.track_index = max(0, index)
        self._changed()

    def same_list(self, other: "Browser") -> bool:
        """Both show the same list chosen on the computer (their cursors are kept together)."""
        return (self.pinned and other.pinned and self.active == W_TRACKS and other.active == W_TRACKS
                and self.source is not None and other.source is not None
                and self.source.name == other.source.name and self.source.tracks == other.source.tracks)

    def state(self) -> dict:
        sel = self.selected_track()
        return {"window": self.active, "source": self.source.name if self.source else None,
                "pinned": self.pinned, "count": len(self.tracks()), "index": self.track_index,
                "selected": sel.path if sel else None}

    # -- player commands -------------------------------------------------
    def _changed(self):
        self.version += 1

    def window(self, w: int):
        if w == W_SEARCH:
            return  # no way to type on the player
        if w in W_PANES and self.pinned:
            return  # BACK on a list chosen on the computer: nothing to go back to
        if w in W_PANES and self.origin is not None:
            # BACK: the firmware moves one column left (track list -> pane 3 -> ... -> pane 0). We use it to go
            # back from a playlist/crate/folder's tracks to the list, then up one folder level.
            if self.active == W_TRACKS:
                self.active = self.origin
            elif len(stack := self._tree(self.active)) > 1:
                stack.pop()
                self._select_tree_item(self.active)
            self._changed()
            return
        self.active = w
        if w in (W_PLAYLISTS, W_CRATES, W_HOTLIST, W_FOLDERS):
            self.pinned = False
            self.origin = w
            self._select_tree_item(w)
        elif w == W_TRACKS and self.origin is not None and self.source is None:
            self.origin = None
        self._changed()

    def scroll(self, down: bool):
        d = 1 if down else -1
        w = self.active
        if w in W_PANES:
            vals = self.pane_values(w)
            i = max(0, min(self.pane_index.get(w, 0) + d, len(vals) - 1))
            self.pane_index[w] = i
            if i == 0:
                self.filters.pop(w, None)
            else:
                self.filters[w] = vals[i]
            for p in [p for p in self.filters if p > w]:  # narrower panes depend on this one
                self.filters.pop(p)
                self.pane_index.pop(p, None)
            self.track_index = 0
        elif w in (W_PLAYLISTS, W_CRATES, W_HOTLIST, W_FOLDERS):
            lvl = self._tree(w)[-1]
            if lvl.items:
                lvl.index = max(0, min(lvl.index + d, len(lvl.items) - 1))
                self._select_tree_item(w)
        else:
            self.track_index = max(0, self.track_index + d)
        self._changed()

    def enter(self, mode: int) -> TrackInfo | None:
        """mode 0: select/open, 2: up a level, 3: down a level. Returns a track to load."""
        w = self.active
        if mode == 0 and w in (W_TRACKS,) + W_PANES:
            if w in W_PANES:
                self.active = W_TRACKS
                self._changed()
                return None
            return self.selected_track()
        if w in (W_PLAYLISTS, W_CRATES, W_HOTLIST, W_FOLDERS):
            stack = self._tree(w)
            it = self._tree_item(w)
            if mode == 2:
                if len(stack) > 1:
                    stack.pop()
                    self._select_tree_item(w)
            elif it is not None and it.children is not None and (sub := it.children()):
                stack.append(TreeLevel(sub))
                self._select_tree_item(w)
            elif mode in (0, 3):
                self.active = W_TRACKS
            self._changed()
        return None

    def clear(self, n: int):
        if n in W_PANES:
            self.filters.pop(n, None)
            self.pane_index.pop(n, None)
        elif n == 4:
            # FORWARD key (Engine used it to focus the crate tree): open the selected playlist/crate/folder,
            # or go from a filter pane to the track list. Never loads a track.
            if self.active in (W_PLAYLISTS, W_CRATES, W_HOTLIST, W_FOLDERS):
                self.enter(3)
                return
            if self.active in W_PANES:
                self.active = W_TRACKS
            self._changed()
            return
        elif n == 6:
            self.window(W_FOLDERS)
            return
        self._changed()

    # -- display ---------------------------------------------------------
    def notice(self, text: str):
        self._notice = text
        self._changed()

    def display(self, fieldno: int) -> TrackInfo | None:
        """What MusicInfo returns: a TrackInfo whose every field holds the text to show."""
        w = self.active
        sel = self.selected_track()
        bpm = sel.bpm if sel else 0
        if self._notice is not None:
            text, self._notice = self._notice, None
            return TrackInfo(path="", title=text, artist=text, album=text, genre=text, bpm=bpm)
        if w in W_PANES:
            vals = self.pane_values(w)
            v = vals[min(self.pane_index.get(w, 0), len(vals) - 1)]
            text = f"{PANE_LABEL[w]}: {v} ({len(self.tracks())})"
        elif w in (W_PLAYLISTS, W_CRATES, W_HOTLIST, W_FOLDERS):
            it = self._tree_item(w)
            if it is None:
                text = "(empty)"
            else:
                more = " >" if it.children is not None and w == W_FOLDERS else ""
                text = it.name + more
        else:
            if sel is None:
                return None
            if self.filters:  # make an active filter visible: "3/12 Title"
                text = f"{self.track_index + 1}/{len(self.tracks())} {sel.title}"
                return TrackInfo(path=sel.path, title=text, artist=sel.artist, album=sel.album, genre=sel.genre,
                                 bpm=sel.bpm)
            return sel
        return TrackInfo(path=sel.path if sel else "", title=text, artist=text, album=text, genre=text, bpm=bpm)

    def elm2(self) -> tuple[int, int]:
        flags = 0
        for pane in self.filters:
            flags |= 1 << pane
        if self.active in (W_PLAYLISTS, W_CRATES, W_HOTLIST, W_FOLDERS):
            # The firmware never asks MusicInfo in these windows (with Engine the names were on the computer
            # screen). Report the track list as active, so it asks and shows the name we return.
            return flags, W_TRACKS
        return flags, self.active
