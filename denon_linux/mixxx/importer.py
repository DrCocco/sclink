"""Import an Engine 1.x library (playlists, crates, cues, play counts) into Mixxx.

Mixxx must not be running. Tracks are matched by their (remapped) absolute path against
Mixxx's track_locations, so let Mixxx scan the music folder first.

Mixxx conventions used (schema 39, Mixxx 2.5):
  * cue positions are stored as interleaved stereo sample offsets: frames * 2
  * cue types: 1 = hot cue, 2 = main cue, 4 = loop
"""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..egi.library import Library, TrackList
from ..egi.memo import Memo, ticks_to_frames

CUE_HOT, CUE_MAIN, CUE_LOOP = 1, 2, 4
# Mixxx default hot cue palette
HOTCUE_COLORS = [0xC50A08, 0x32BE44, 0x0044FF, 0xF8D200, 0x42D4F4, 0xAF00CC, 0xFCA6D7, 0xF2F2FF]
LOOP_COLOR = 0x00FF00
LOOP_SLOT = 8  # Engine has a single loop; store it as the 9th hot cue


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


class MixxxImporter:
    def __init__(self, lib: Library, db_path: Path, path_map: list[tuple[str, str]]):
        self.lib = lib
        self.db_path = db_path
        self.path_map = path_map
        self.con = sqlite3.connect(db_path)
        # Mixxx schemas keep legacy FKs to "library_old"; Mixxx does not enforce them, neither do we
        self.now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self._loc = {
            loc: (tid, sr or 44100)
            for tid, sr, loc in self.con.execute(
                "SELECT l.id, l.samplerate, tl.location FROM library l "
                "JOIN track_locations tl ON tl.id = l.location WHERE l.mixxx_deleted = 0"
            )
        }

    # -- helpers ---------------------------------------------------------
    def local_path(self, engine_path: str) -> str:
        p = engine_path if engine_path.startswith("/") else str(self.lib.root / engine_path)
        for old, new in self.path_map:
            if p.startswith(old):
                return new + p[len(old) :]
        return p

    def mixxx_track(self, engine_path: str):
        return self._loc.get(self.local_path(engine_path))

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
        name = self._unique_name("Playlists", tl.name)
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
        report.playlists += 1

    def import_crate(self, tl: TrackList, report: Report) -> None:
        ids = list(dict.fromkeys(self._resolve(tl, report)))
        if not ids:
            return
        name = self._unique_name("crates", tl.name.replace("/", " - "))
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
            memo = Memo.for_audio(self.local_path(t.path))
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

    def run(self, playlists: bool, crates: bool, only: set[str] | None, overwrite_cues: bool) -> Report:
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
) -> Report:
    db = db or default_db()
    if not db.exists():
        raise FileNotFoundError(f"{db} not found: start Mixxx once and let it scan your music folder")
    if mixxx_running() and not dry_run:
        raise RuntimeError("Mixxx is running: close it before importing")
    lib = Library.open(source)
    if not dry_run:
        backup = db.with_name(db.name + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(db, backup)
    imp = MixxxImporter(lib, db, path_map)
    try:
        report = imp.run(playlists, crates, only, overwrite_cues)
        if dry_run:
            imp.con.rollback()
        else:
            imp.con.commit()
    finally:
        imp.con.close()
    return report
