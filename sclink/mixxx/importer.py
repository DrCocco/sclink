"""Import an Engine 1.x library (playlists, crates, cues, BPM, play counts), and optionally the
playlists of an iTunes library, into Mixxx.

Mixxx must not be running. Tracks are matched by their (remapped) absolute path against
Mixxx's track_locations, so let Mixxx scan the music folder first. When the remapped path is not
there, the match is retried with NFC-normalised names, with SMB-illegal characters replaced by "_",
and finally by unique file name (and size, when known) anywhere in the Mixxx library.

Mixxx conventions used (schema 39, Mixxx 2.5):
  * cue positions are stored as interleaved stereo sample offsets: frames * 2
  * cue types: 1 = hot cue, 2 = main cue, 4 = loop
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..egi.library import Library, TrackList
from ..egi.memo import Memo, ticks_to_frames
from .beats import BEATGRID_VERSION, encode_beatgrid, engine_grid

CUE_HOT, CUE_MAIN, CUE_LOOP = 1, 2, 4
# Mixxx default hot cue palette
HOTCUE_COLORS = [0xC50A08, 0x32BE44, 0x0044FF, 0xF8D200, 0x42D4F4, 0xAF00CC, 0xFCA6D7, 0xF2F2FF]
LOOP_COLOR = 0x00FF00
LOOP_SLOT = 8  # Engine has a single loop; store it as the 9th hot cue
ITUNES_SUFFIX = " (iTunes)"
# iTunes playlists that are never DJ material: iPod On-The-Go lists, "Purchased" lists (English and Italian),
# unnamed playlists. Matched case-insensitively against the name; extend with --itunes-skip or
# ~/.config/sclink/itunes-skip.txt.
DEFAULT_ITUNES_SKIP = [r"^On-The-Go\b", r"^Purchased( on |$)", r"^Acquistato da ", r"^(untitled )?playlist( \d+)?$"]
SMB_ILLEGAL = re.compile(r'[?"*:<>|\\]')


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def default_db() -> Path:
    return Path.home() / ".mixxx" / "mixxxdb.sqlite"


def mixxx_running() -> bool:
    return subprocess.run(["pgrep", "-x", "mixxx"], capture_output=True).returncode == 0


def ticks_to_samples(ticks: int, samplerate: int) -> int:
    """Engine memo ticks (1/900 s) -> Mixxx cue position (interleaved stereo samples = frames * 2)."""
    return ticks_to_frames(ticks, samplerate) * 2


@dataclass
class Report:
    matched: int = 0
    unmatched: list[str] = field(default_factory=list)
    playlists: int = 0
    crates: int = 0
    cues: int = 0
    tracks_with_cues: int = 0
    playcounts: int = 0
    bpm_grids: int = 0  # beat grids written from Engine data
    bpm_kept: int = 0  # tracks Mixxx analysed itself (or locked): left alone
    fuzzy: int = 0  # paths matched by name/normalisation instead of exact path
    itunes_playlists: int = 0
    already: int = 0  # playlists/crates already in Mixxx with the same name and tracks (earlier import)
    itunes_same: int = 0  # iTunes playlists identical to an Engine one (not imported again)
    itunes_skipped: list[str] = field(default_factory=list)


class PathResolver:
    """Engine/iTunes path on the Mac -> Mixxx track (id, samplerate)."""

    def __init__(self, con: sqlite3.Connection, path_map: list[tuple[str, str]]):
        self.path_map = path_map
        self.exact: dict[str, tuple[int, int]] = {}
        self.by_name: dict[str, list[tuple[str, int, int, int]]] = {}
        for tid, sr, loc, size in con.execute(
            "SELECT l.id, l.samplerate, tl.location, tl.filesize FROM library l "
            "JOIN track_locations tl ON tl.id = l.location WHERE l.mixxx_deleted = 0 AND tl.fs_deleted = 0"
        ):
            key = nfc(loc)
            self.exact[key] = (tid, sr or 44100)
            self.by_name.setdefault(self._name_key(key.rsplit("/", 1)[-1]), []).append((key, size or 0, tid, sr or 44100))
        self._cache: dict[tuple[str, int], tuple[int, int] | None] = {}
        self.fuzzy = 0

    @staticmethod
    def _name_key(name: str) -> str:
        return SMB_ILLEGAL.sub("_", nfc(name)).lower()

    def local_path(self, path: str) -> str:
        for old, new in self.path_map:
            if path.startswith(old):
                return new + path[len(old):]
        return path

    def resolve(self, path: str, size: int = 0) -> tuple[int, int] | None:
        k = (path, size)
        if k not in self._cache:
            self._cache[k] = self._resolve(path, size)
        return self._cache[k]

    def _resolve(self, path: str, size: int) -> tuple[int, int] | None:
        lp = nfc(self.local_path(path))
        if lp in self.exact:
            return self.exact[lp]
        smb = "/".join(SMB_ILLEGAL.sub("_", part) for part in lp.split("/"))
        if smb in self.exact:
            self.fuzzy += 1
            return self.exact[smb]
        cands = self.by_name.get(self._name_key(lp.rsplit("/", 1)[-1]), [])
        if size:
            sized = [c for c in cands if c[1] == size]
            if len(sized) >= 1:
                cands = sized
        if len(cands) == 1:
            self.fuzzy += 1
            return cands[0][2], cands[0][3]
        if len(cands) > 1:  # prefer the candidate sharing the longest folder suffix with the wanted path
            want = lp.lower().split("/")
            def common(c):
                got = c[0].lower().split("/")
                n = 0
                while n < min(len(got), len(want)) and got[-1 - n] == want[-1 - n]:
                    n += 1
                return n
            best = sorted(cands, key=common, reverse=True)
            if common(best[0]) > common(best[1]):
                self.fuzzy += 1
                return best[0][2], best[0][3]
        return None


class MixxxImporter:
    def __init__(self, lib: Library, db_path: Path, path_map: list[tuple[str, str]], dry_run: bool = False):
        self.lib = lib
        self.db_path = db_path
        self.path_map = path_map
        if dry_run:  # work on an in-memory copy: the real database is only read
            src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            self.con = sqlite3.connect(":memory:")
            src.backup(self.con)
            src.close()
        else:
            self.con = sqlite3.connect(db_path, timeout=5)
        # Mixxx schemas keep legacy FKs to "library_old"; Mixxx does not enforce them, neither do we
        self.now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.resolver = PathResolver(self.con, path_map)
        self._engine_sets: list[set[int]] = []  # track sets of the imported Engine playlists/crates
        self._engine_names: set[str] = set()

    # -- helpers ---------------------------------------------------------
    def _abs(self, engine_path: str) -> str:
        return engine_path if engine_path.startswith("/") else str(self.lib.root / engine_path)

    def local_path(self, engine_path: str) -> str:
        return self.resolver.local_path(self._abs(engine_path))

    def mixxx_track(self, engine_path: str):
        return self.resolver.resolve(self._abs(engine_path))

    def _unique_name(self, table: str, name: str) -> str:
        cand, n = name, 2
        while self.con.execute(f"SELECT 1 FROM {table} WHERE name = ?", (cand,)).fetchone():
            cand, n = f"{name} ({n})", n + 1
        return cand

    # -- import steps ----------------------------------------------------
    def import_playlist(self, tl: TrackList, report: Report) -> None:
        ids = self._resolve(tl, report)
        if not ids:
            return
        self._engine_sets.append(set(ids))
        self._engine_names.add(tl.name.casefold())
        if self._write_playlist(tl.name, ids, report):
            report.playlists += 1

    def _existing(self, table: str, members: str, key: str, wanted: str, ids: list[int], ordered: bool) -> bool:
        """A list named `wanted` (or "wanted (n)") with exactly these tracks is already there."""
        order = " ORDER BY position" if ordered else ""
        for (lid, name) in self.con.execute(f"SELECT id, name FROM {table} WHERE name = ? OR name LIKE ?",
                                           (wanted, wanted.replace("%", "_") + " (%)")):
            have = [r[0] for r in self.con.execute(f"SELECT track_id FROM {members} WHERE {key} = ?{order}", (lid,))]
            if (have == ids) if ordered else (set(have) == set(ids)):
                return True
        return False

    def _write_playlist(self, wanted: str, ids: list[int], report: Report) -> str | None:
        if self._existing("Playlists", "PlaylistTracks", "playlist_id", wanted, ids, ordered=True):
            report.already += 1
            return None
        name = self._unique_name("Playlists", wanted)
        (pos,) = self.con.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM Playlists").fetchone()
        cur = self.con.execute(
            "INSERT INTO Playlists (name, position, hidden, date_created, date_modified, locked) "
            "VALUES (?, ?, 0, ?, ?, 0)",
            (name, pos, self.now, self.now),
        )
        pid = cur.lastrowid
        self.con.executemany(
            "INSERT INTO PlaylistTracks (playlist_id, track_id, position, pl_datetime_added) VALUES (?, ?, ?, ?)",
            [(pid, tid, i + 1, self.now) for i, tid in enumerate(ids)],
        )
        return name

    def import_crate(self, tl: TrackList, report: Report) -> None:
        ids = list(dict.fromkeys(self._resolve(tl, report)))
        if not ids:
            return
        self._engine_sets.append(set(ids))
        self._engine_names.add(tl.name.casefold())
        wanted = tl.name.replace("/", " - ")
        if self._existing("crates", "crate_tracks", "crate_id", wanted, ids, ordered=False):
            report.already += 1
            return
        name = self._unique_name("crates", wanted)
        cur = self.con.execute("INSERT INTO crates (name, count, show, locked) VALUES (?, ?, 1, 0)", (name, len(ids)))
        self.con.executemany(
            "INSERT OR IGNORE INTO crate_tracks (crate_id, track_id) VALUES (?, ?)", [(cur.lastrowid, t) for t in ids]
        )
        report.crates += 1

    def _resolve(self, tl: TrackList, report: Report) -> list[int]:
        out = []
        for t in self.lib.resolve(tl)[0]:
            m = self.mixxx_track(t.path)
            if m:
                out.append(m[0])
            else:
                lp = self.local_path(t.path)
                if lp not in report.unmatched:
                    report.unmatched.append(lp)
        return out

    def import_track_data(self, report: Report, overwrite_cues: bool) -> None:
        for t in self.lib.tracks.values():
            m = self.mixxx_track(t.path)
            if not m:
                continue
            tid, sr = m
            report.matched += 1
            if t.play_count:
                cur = self.con.execute(
                    "UPDATE library SET timesplayed = ? WHERE id = ? AND timesplayed < ?", (t.play_count, tid, t.play_count)
                )
                report.playcounts += cur.rowcount
            loc = self.con.execute(
                "SELECT tl.location FROM library l JOIN track_locations tl ON tl.id = l.location WHERE l.id = ?",
                (tid,)).fetchone()[0]
            memo = Memo.for_audio(loc)
            if self.import_bpm:
                self._import_bpm(tid, sr, t.bpm, memo, report)
            if memo is None:
                continue
            rows = self._cue_rows(tid, sr, memo, overwrite_cues)
            self.con.executemany(
                "INSERT INTO cues (track_id, type, position, length, hotcue, label, color) VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            n_hot = sum(1 for r in rows if r[1] != CUE_MAIN)
            report.cues += n_hot
            report.tracks_with_cues += 1 if n_hot else 0

    import_bpm = True

    def _import_bpm(self, tid: int, sr: int, db_bpm: int | None, memo: Memo | None, report: Report) -> None:
        """Engine's BPM as a Mixxx beat grid, unless Mixxx analysed the track itself or the BPM is locked.

        Grids made by Mixxx from a BPM tag (empty beats_sub_version, first beat at 0) are replaced.
        With a memo the grid gets Engine's decimal BPM and the beat phase that fits Engine's beat markers;
        without one, Engine's integer BPM with the first beat at 0 (what Mixxx does for tags).
        """
        row = self.con.execute("SELECT beats, beats_sub_version, bpm_lock FROM library WHERE id = ?", (tid,)).fetchone()
        beats, sub, lock = row
        if lock or (beats is not None and sub):
            report.bpm_kept += 1
            return
        grid = engine_grid(memo, sr) if memo is not None else None
        if grid is None and db_bpm:
            grid = (float(db_bpm), 0)
        if grid is None:
            return
        bpm, first = grid
        self.con.execute(
            "UPDATE library SET bpm = ?, beats = ?, beats_version = ?, beats_sub_version = '' WHERE id = ?",
            (bpm, encode_beatgrid(bpm, first), BEATGRID_VERSION, tid))
        report.bpm_grids += 1

    # -- iTunes ----------------------------------------------------------
    def import_itunes(self, it, skip: list[str], report: Report) -> None:
        """iTunes user playlists (smart ones skipped): an iTunes playlist whose tracks are the same as an
        imported Engine list is not imported again; one that shares its name with an Engine list but differs
        is imported as "<name> (iTunes)"."""
        pats = [re.compile(p, re.I) for p in skip]
        for pl in it.user_playlists(skip_smart=True):
            if any(p.search(pl.name) for p in pats):
                report.itunes_skipped.append(pl.name)
                continue
            ids = []
            for i in pl.track_ids:
                t = it.tracks.get(i)
                if t is None or not t.path:
                    continue
                m = self.resolver.resolve(t.path, t.size)
                if m:
                    ids.append(m[0])
                else:
                    lp = self.resolver.local_path(t.path)
                    if lp not in report.unmatched:
                        report.unmatched.append(lp)
            if not ids:
                continue
            if set(ids) in self._engine_sets:
                report.itunes_same += 1
                continue
            name = pl.name + ITUNES_SUFFIX if pl.name.casefold() in self._engine_names else pl.name
            if self._write_playlist(name, ids, report):
                report.itunes_playlists += 1

    def _cue_rows(self, tid: int, sr: int, memo: Memo, overwrite: bool) -> list[tuple]:
        """Rows to insert, slot by slot. Mixxx's own markers (intro/outro/N60 etc.) are never touched.

        A hot cue / loop slot is filled only if it is empty in Mixxx, or if overwrite is set.
        The main cue is replaced if overwrite is set or Mixxx's one is still the automatic one
        placed in the first second of the track.
        """
        used = {
            h: rid
            for rid, h in self.con.execute(
                "SELECT id, hotcue FROM cues WHERE track_id = ? AND hotcue >= 0", (tid,)
            )
        }
        rows = []

        def take_slot(slot: int) -> bool:
            if slot not in used:
                return True
            if overwrite:
                self.con.execute("DELETE FROM cues WHERE id = ?", (used[slot],))
                return True
            return False

        if memo.cue is not None:
            pos = ticks_to_samples(memo.cue, sr)
            main = self.con.execute(
                "SELECT id, position FROM cues WHERE track_id = ? AND type = ?", (tid, CUE_MAIN)
            ).fetchall()
            if overwrite or all(p <= 2 * sr for _, p in main):
                self.con.execute("DELETE FROM cues WHERE track_id = ? AND type = ?", (tid, CUE_MAIN))
                rows.append((tid, CUE_MAIN, pos, 0, -1, "", 0xFF0000))
                self.con.execute("UPDATE library SET cuepoint = ? WHERE id = ?", (pos, tid))
        for i, tk in enumerate(memo.hotcues):
            if tk is not None and take_slot(i):
                rows.append((tid, CUE_HOT, ticks_to_samples(tk, sr), 0, i, "", HOTCUE_COLORS[i]))
        a, b = memo.loop
        if a is not None and b is not None and b > a and take_slot(LOOP_SLOT):
            start = ticks_to_samples(a, sr)
            rows.append((tid, CUE_LOOP, start, ticks_to_samples(b, sr) - start, LOOP_SLOT, "Engine loop", LOOP_COLOR))
        return rows

    def run(self, playlists: bool, crates: bool, only: set[str] | None, overwrite_cues: bool,
            itunes=None, itunes_skip: list[str] | None = None) -> Report:
        report = Report()
        self.import_track_data(report, overwrite_cues)
        if playlists:
            for tl in self.lib.playlists:
                if only is None or tl.name in only:
                    self.import_playlist(tl, report)
        if crates:
            for tl in self.lib.crates:
                if only is None or tl.name in only:
                    self.import_crate(tl, report)
        if itunes is not None and only is None:
            self.import_itunes(itunes, DEFAULT_ITUNES_SKIP if itunes_skip is None else itunes_skip, report)
        report.fuzzy = self.resolver.fuzzy
        return report


def run_import(
    source: str,
    db: Path | None,
    path_map: list[tuple[str, str]],
    only: set[str] | None,
    playlists: bool = True,
    crates: bool = True,
    overwrite_cues: bool = False,
    dry_run: bool = False,
    itunes_xml: Path | None = None,
    itunes_skip: list[str] | None = None,
    import_bpm: bool = True,
) -> Report:
    db = db or default_db()
    if not db.exists():
        raise FileNotFoundError(f"{db} not found: start Mixxx once and let it scan your music folder")
    if mixxx_running() and not dry_run:
        raise RuntimeError("Mixxx is running: close it before importing")
    lib = Library.open(source)
    if not dry_run:
        backup = db.with_name(db.name + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        src, dst = sqlite3.connect(f"file:{db}?mode=ro", uri=True), sqlite3.connect(backup)
        try:
            src.backup(dst)  # consistent copy, WAL included
        finally:
            src.close()
            dst.close()
    imp = MixxxImporter(lib, db, path_map, dry_run=dry_run)
    imp.import_bpm = import_bpm
    itunes = None
    if itunes_xml is not None:
        from ..itunes import ITunesLibrary

        itunes = ITunesLibrary.load(itunes_xml)
    try:
        report = imp.run(playlists, crates, only, overwrite_cues, itunes=itunes, itunes_skip=itunes_skip)
        if dry_run:
            imp.con.rollback()
        else:
            imp.con.commit()
    finally:
        imp.con.close()
    return report
