"""Write Engine analysis sidecars (.DDJMEMO/<track>.mac etc., see docs/ddjmemo-format.md) for tracks that have none,
so the SC2900 does not analyse them itself when they are loaded.

From Mixxx: BPM and beat grid (only grids made by Mixxx's analyser: a grid from the file's BPM tag starts at 0,
which says nothing about where the beats are), hot cues and the first saved loop. From the audio (decoded with ffmpeg):
- the overview waveform: per column, the level of the lows / mids / highs (WVCL, planar R, G, B) and their sum (WAVE),
  scaled as Engine does (fitted on Engine's own files: r = 0.97 / 0.93 / 0.92, and 0.997 for WAVE);
- the first sound (-50 dB from the loud parts, which is where Engine put its cue: median 1 ms off): the cue goes there,
  so the silence before it is skipped, and onto the beat when the sound starts within 1/8 beat of one (a drum pickup
  half a beat before the grid's first beat keeps its own place).
The players only play 44.1 kHz audio, so other sample rates are left out; so are tracks longer than `max_minutes`
(mixes and live sets, whose tempo drifts: the player follows it better on its own).
Album art (DPIC) comes from the file's tags, 240 pixels wide like Engine's. Files written by Engine are never touched.
"""
from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .egi.memo import MEMO_EXT, TICKS_PER_SECOND, Memo
from .mixxx.beats import decode_beatgrid

log = logging.getLogger("memo")

SR = 22050  # analysis rate: enough for the highs band (4 kHz up)
COLUMNS = 1024
BANDS = ((0, 250), (250, 4000), (4000, SR / 2))
BAND_SCALE = (171.0, 167.0, 435.0)  # band RMS -> byte, fitted on Engine's files
WAVE_SCALE = 0.9  # WAVE = 0.9 x (R + G + B)
HOP = 128  # level frames for the first sound, 5.8 ms
FIRST_SOUND_DB = -50
CUE_HOT, CUE_LOOP = 1, 4


@dataclass
class Audio:
    duration: float
    waveform: bytes
    waveform_color: bytes
    first_sound: float  # seconds


def decode(path: Path, rate: int = SR) -> np.ndarray:
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(rate),
                        "-f", "f32le", "-"], capture_output=True, timeout=300)
    if r.returncode or not r.stdout:
        raise RuntimeError(r.stderr.decode(errors="replace").strip()[-200:] or "ffmpeg failed")
    return np.frombuffer(r.stdout, np.float32)


def analyse(x: np.ndarray) -> Audio:
    duration = len(x) / SR
    cols = np.array_split(x, COLUMNS)
    rgb = np.zeros((COLUMNS, 3))
    for i, c in enumerate(cols):
        if not len(c):
            continue
        f = np.abs(np.fft.rfft(c)) ** 2 * 2 / len(c) ** 2
        fr = np.fft.rfftfreq(len(c), 1 / SR)
        rgb[i] = [np.sqrt(f[(fr >= lo) & (fr < hi)].sum()) for lo, hi in BANDS]
    rgb = np.clip(np.rint(rgb * BAND_SCALE), 0, 255)
    wave = np.clip(np.rint(rgb.sum(1) * WAVE_SCALE), 0, 255).astype(np.uint8)
    color = rgb.astype(np.uint8).T.copy()  # planar: 1024 R, 1024 G, 1024 B

    # first sound: the first 5.8 ms frame within 50 dB of the loud parts
    n = len(x) // HOP
    rms = np.sqrt((x[: n * HOP].reshape(n, HOP) ** 2).mean(1)) if n else np.zeros(1)
    ref = np.percentile(rms, 99)
    loud = np.nonzero(rms > ref * 10 ** (FIRST_SOUND_DB / 20))[0] if ref > 0 else []
    first = (loud[0] * HOP / SR) if len(loud) else 0.0
    return Audio(duration, wave.tobytes(), color.tobytes(), first)


SNAP = 1 / 8  # of a beat


def cue_at(first_sound: float, beats) -> float:
    """The first sound, moved onto the nearest beat when it is within 1/8 beat of it."""
    if len(beats) == 0:
        return first_sound
    i = int(np.searchsorted(beats, first_sound))
    j = min((k for k in (i - 1, i) if 0 <= k < len(beats)), key=lambda k: abs(beats[k] - first_sound))
    period = (beats[-1] - beats[0]) / (len(beats) - 1) if len(beats) > 1 else 0.5
    return float(beats[j]) if abs(beats[j] - first_sound) <= period * SNAP else first_sound


def cover_jpeg(path: Path) -> bytes:
    """The file's embedded artwork as a 240 pixel wide JPEG (b"" when there is none)."""
    try:
        import mutagen
        f = mutagen.File(path)
    except Exception:
        return b""
    data = None
    if f is not None:
        tags = getattr(f, "tags", None) or {}
        for k in getattr(tags, "keys", lambda: [])():
            if k.startswith("APIC"):
                data = tags[k].data
                break
        if data is None and "covr" in tags and tags["covr"]:
            data = bytes(tags["covr"][0])
        if data is None and getattr(f, "pictures", None):
            data = f.pictures[0].data
    if not data:
        return b""
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", "-", "-vf", "scale=240:-2", "-q:v", "4", "-f", "mjpeg",
                        "-frames:v", "1", "-"], input=data, capture_output=True, timeout=30)
    return r.stdout if r.returncode == 0 else b""


def _pb_fields(buf: bytes):
    """(field number, wire type, value) of a protobuf message: ints for varints, bytes for length-delimited."""
    i = 0
    while i < len(buf):
        key, i = _pb_varint(buf, i)
        field, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _pb_varint(buf, i)
        elif wt == 1:
            v, i = buf[i:i + 8], i + 8
        elif wt == 2:
            n, i = _pb_varint(buf, i)
            v, i = buf[i:i + n], i + n
        elif wt == 5:
            v, i = buf[i:i + 4], i + 4
        else:
            raise ValueError("protobuf wire type")
        yield field, wt, v


def _pb_varint(buf: bytes, i: int) -> tuple[int, int]:
    v = shift = 0
    while True:
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return v, i


def decode_beatmap(blob: bytes) -> list[int]:
    """Frame positions of a Mixxx "BeatMap-1.0" (BeatMap { repeated Beat beat = 1 { int32 frame_position = 1;
    bool enabled = 2 [default = true] } })."""
    frames = []
    for f, wt, v in _pb_fields(blob):
        if f == 1 and wt == 2:
            pos, enabled = None, True
            for g, wt2, w in _pb_fields(v):
                if g == 1 and wt2 == 0:
                    pos = w - (1 << 64) if w >= 1 << 63 else w
                elif g == 2 and wt2 == 0:
                    enabled = bool(w)
            if pos is not None and enabled:
                frames.append(pos)
    return sorted(frames)


def grid_beats(grid, duration: float) -> tuple[float, list[float], list[int]]:
    """(BPM, beat times in s, BPM x 10 at each beat) from ("grid", bpm, first s) or ("map", [beat s])."""
    if grid[0] == "grid":
        _, bpm, first = grid
        period = 60.0 / bpm
        beats = list(np.arange(first % period, duration, period))
        return bpm, beats, [round(bpm * 10)] * len(beats)
    beats = [b for b in grid[1] if 0 <= b <= duration]
    iv = np.diff(beats)
    bpm = float(60.0 * len(iv) / (beats[-1] - beats[0])) if len(iv) else 0.0  # the average, like Engine
    local = [round(600.0 / d) for d in iv] + ([round(600.0 / iv[-1])] if len(iv) else [])
    return bpm, beats, local


def to_ticks(seconds: float) -> int:
    return round(seconds * TICKS_PER_SECOND)


def build(path: Path, grid: tuple, cues: list[tuple[int, float, float, int]]) -> Memo:
    """grid: from Mixxx's analyser, ("grid", bpm, a beat in s) or ("map", [beat s]).
    cues: (type, position s, length s, hotcue index) from Mixxx."""
    a = analyse(decode(path))
    m = Memo()
    m.waveform, m.waveform_color = a.waveform, a.waveform_color
    bpm, beats, bpm10 = grid_beats(grid, a.duration)
    m.bpm = float(round(bpm, 3))
    m.beats = [to_ticks(b) for b in beats]
    m.beats_bpm10 = bpm10
    m.cue = to_ticks(cue_at(a.first_sound, beats))
    for typ, pos, length, hot in cues:
        if typ == CUE_HOT and 0 <= hot < 8:
            m.hotcues[hot] = to_ticks(pos)
        elif typ == CUE_LOOP and length > 0 and m.loop == (None, None):
            m.loop = (to_ticks(pos), to_ticks(pos + length))
    m.artwork_jpeg = cover_jpeg(path)
    return m


@dataclass
class Job:
    path: Path
    memo: Path
    grid: tuple
    cues: list


def plan(roots: list[Path], mixxx_db: Path, redo: set[str] = frozenset(), match: str = "",
         exclude: tuple[str, ...] = (), max_minutes: float = 15) -> tuple[list[Job], dict]:
    """The tracks under `roots` without an Engine memo (or with one sclink wrote, listed in `redo`) that Mixxx has
    analysed. `match`: only paths containing this text; `exclude`: not those containing one of these (case ignored).
    stats["pending"]: Mixxx ids of the tracks Mixxx still has to analyse."""
    con = sqlite3.connect(f"file:{mixxx_db}?mode=ro", uri=True)
    rows = {loc: r for loc, *r in con.execute(
        "SELECT tl.location, l.id, l.bpm, l.beats, l.beats_version, l.beats_sub_version, l.samplerate, l.duration "
        "FROM library l "
        "JOIN track_locations tl ON tl.id = l.location WHERE l.mixxx_deleted = 0")}
    stats = {"tracks": 0, "have": 0, "todo": 0, "tag_bpm": 0, "no_bpm": 0, "not_in_mixxx": 0, "pending": [],
             "rate": [], "long": 0}
    excl = [e.lower() for e in exclude]
    jobs = []
    for root in roots:
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if not x.startswith(".")]
            for f in files:
                p = Path(d) / f
                low = str(p).lower()
                if f.startswith(".") or p.suffix.lower() not in MEMO_EXT or (match and match.lower() not in low) \
                        or any(e in low for e in excl):  # dot files: macOS "._" metadata; Mixxx skips them too
                    continue
                stats["tracks"] += 1
                mp = Memo.path_for(p)
                if mp.exists() and str(mp) not in redo:
                    stats["have"] += 1
                    continue
                r = rows.get(str(p))
                if not r:
                    stats["not_in_mixxx"] += 1
                    continue
                tid, bpm, beats, ver, sub, sr, duration = r
                if max_minutes and (duration or 0) > max_minutes * 60:
                    stats["long"] += 1
                    continue
                if sr and sr != 44100:  # the players cannot play it
                    stats["rate"].append((str(p), sr))
                    continue
                grid = None
                if beats and sub and sr:  # only grids from Mixxx's analyser (the player does better than a tag)
                    if ver == "BeatGrid-2.0":
                        g = decode_beatgrid(beats)
                        grid = ("grid", g[0], g[1] / sr) if g and g[0] > 0 else None
                    elif ver == "BeatMap-1.0":
                        try:
                            fr = decode_beatmap(beats)
                        except (ValueError, IndexError):
                            fr = []
                        grid = ("map", [f / sr for f in fr]) if len(fr) > 1 else None
                if grid is None:
                    stats["tag_bpm" if bpm else "no_bpm"] += 1
                    stats["pending"].append(tid)
                    continue
                cues = [(t, pos / 2 / sr, ln / 2 / sr, hot) for t, pos, ln, hot in con.execute(
                    "SELECT type, position, length, hotcue FROM cues WHERE track_id = ? AND type IN (1, 4) "
                    "ORDER BY position", (tid,))]
                stats["todo"] += 1
                jobs.append(Job(p, mp, grid, cues))
    con.close()
    return jobs, stats


def write(job: Job) -> Memo:
    m = build(job.path, job.grid, job.cues)
    job.memo.parent.mkdir(exist_ok=True)
    tmp = job.memo.with_name(job.memo.name + ".tmp")
    tmp.write_bytes(m.to_bytes())
    os.replace(tmp, job.memo)
    return m


def set_crate(mixxx_db: Path, name: str, track_ids: list[int]) -> int:
    """Make the Mixxx crate `name` hold exactly `track_ids` (created when missing). Mixxx must be closed."""
    con = sqlite3.connect(mixxx_db, timeout=5)
    try:
        with con:
            r = con.execute("SELECT id FROM crates WHERE name = ?", (name,)).fetchone()
            cid = r[0] if r else con.execute("INSERT INTO crates (name, count, show, locked) VALUES (?, 0, 1, 0)",
                                             (name,)).lastrowid
            con.execute("DELETE FROM crate_tracks WHERE crate_id = ?", (cid,))
            con.executemany("INSERT OR IGNORE INTO crate_tracks (crate_id, track_id) VALUES (?, ?)",
                            [(cid, t) for t in track_ids])
            con.execute("UPDATE crates SET count = ? WHERE id = ?", (len(set(track_ids)), cid))
    finally:
        con.close()
    return len(set(track_ids))


class Registry:
    """The memos sclink wrote (so they can be redone; Engine's are never touched)."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.paths = set(json.loads(path.read_text()))
        except (OSError, ValueError):
            self.paths = set()

    def add(self, p: Path):
        self.paths.add(str(p))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.paths), indent=0))
        os.replace(tmp, self.path)
