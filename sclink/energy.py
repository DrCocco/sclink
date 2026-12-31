"""Energy of a track, 1 (calm) to 5 (peak time), relative to your library.

From the audio (decoded with ffmpeg, mono 11025 Hz), over the body of the track (frames within 10 dB of its loud
half, so quiet intros and outros do not count): loudness, the share of the lows (< 150 Hz: kick and bass), how hard the
lows hit (spectral flux below 150 Hz), how hard everything hits (flux over all bands), how regular the beat is
(autocorrelation of the low-band onsets at 0.3-1 s), plus the BPM from Mixxx. The score is a weighted sum of these,
standardised over the library; levels are its quintiles, so about a fifth of the tracks gets each level. Features are
cached in ~/.local/share/sclink/energy.sqlite (by path, size and mtime): only new or changed files are decoded again.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import numpy as np

from .memogen import decode

SR = 11025

AUDIO = {".mp3", ".m4a", ".mp4", ".aac", ".wav", ".aif", ".aiff", ".flac", ".ogg"}
WEIGHTS = {"loud": 0.25, "low": 0.20, "flow": 0.20, "bpm": 0.15, "beat": 0.10, "flux": 0.10}
VERSION = 3
LEVELS = 5


def db_path() -> Path:
    return Path.home() / ".local" / "share" / "sclink" / "energy.sqlite"


def features(x: np.ndarray) -> dict:
    N, H = 1024, 256  # 93 ms windows, 23 ms hop
    m = (len(x) - N) // H
    if m < 64:
        raise ValueError("too short")
    frames = np.lib.stride_tricks.sliding_window_view(x, N)[::H][:m]
    db = 10 * np.log10((frames ** 2).mean(1) + 1e-10)
    loud = float(np.sort(db)[m // 2:].mean())
    body = db > loud - 10
    win = np.hanning(N).astype(np.float32)
    S = np.concatenate([np.abs(np.fft.rfft(frames[i:i + 2048] * win, axis=1)).astype(np.float32)
                        for i in range(0, m, 2048)])
    f = np.fft.rfftfreq(N, 1 / SR)
    lowb = f < 150
    P = S[body] ** 2
    low = float(P[:, lowb].sum() / (P.sum() + 1e-10))
    L = np.log1p(1000 * S)
    fl = np.maximum(np.diff(L, axis=0, prepend=L[:1]), 0)
    flux = float(fl[body].mean())
    flow = float(fl[body][:, lowb].mean())
    env = fl[:, lowb].sum(1)
    env = env[: 8000] - env[: 8000].mean()
    ac = np.correlate(env, env, "full")[len(env) - 1:]
    beat = float(np.clip(ac[int(0.3 * SR / H): int(1.0 * SR / H)].max() / (ac[0] + 1e-10), 0, 1))
    return {"v": VERSION, "loud": loud, "low": low, "flow": flow, "flux": flux, "beat": beat}
def analyse(path: Path) -> dict:
    return features(decode(path, SR))


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as con:
            con.execute("CREATE TABLE IF NOT EXISTS features (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, f TEXT)")

    def _db(self):
        return sqlite3.connect(self.path, timeout=10)

    def fresh(self) -> dict[str, tuple[int, float]]:
        with self._db() as con:
            return {p: (s, m) for p, s, m in con.execute("SELECT path, size, mtime FROM features")}

    def stale(self) -> set[str]:
        """Paths analysed by an older version of the features (failures, stored as null, are not retried)."""
        with self._db() as con:
            return {p for p, f in con.execute("SELECT path, f FROM features") if f and f != "null"
                    and json.loads(f).get("v") != VERSION}

    def put(self, path: str, size: int, mtime: float, f: dict | None):
        with self._db() as con:
            con.execute("INSERT OR REPLACE INTO features VALUES (?, ?, ?, ?)", (path, size, mtime, json.dumps(f)))

    def all(self) -> dict[str, dict]:
        with self._db() as con:
            out = {}
            for p, f in con.execute("SELECT path, f FROM features"):
                d = json.loads(f) if f else None
                if d and d.get("v") == VERSION:
                    out[p] = d
            return out


def todo(roots: list[Path], store: Store, exclude: tuple[str, ...] = ()) -> list[tuple[Path, int, float]]:
    have = store.fresh()
    stale = store.stale()
    excl = [e.lower() for e in exclude]
    out = []
    for root in roots:
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if not x.startswith(".")]
            for fn in files:
                p = Path(d) / fn
                if fn.startswith(".") or p.suffix.lower() not in AUDIO or any(e in str(p).lower() for e in excl):
                    continue
                st = p.stat()
                if have.get(str(p)) != (st.st_size, st.st_mtime) or str(p) in stale:
                    out.append((p, st.st_size, st.st_mtime))
    return out


def work(item: tuple[Path, int, float]) -> tuple[str, int, float, dict | None, str]:
    p, size, mtime = item
    try:
        return str(p), size, mtime, analyse(p), ""
    except Exception as e:  # unreadable or too short: remembered, so it is not decoded again
        return str(p), size, mtime, None, str(e)[:200]


def levels(feats: dict[str, dict], bpm_of: dict[str, float]) -> dict[str, int]:
    """Energy 1..5 for every path with features, as quintiles of the weighted standardised score."""
    paths = list(feats)
    if not paths:
        return {}
    cols = {k: np.array([feats[p][k] for p in paths], float) for k in WEIGHTS if k != "bpm"}
    cols["beat"] = cols["beat"] * np.clip(cols["flow"] / 0.2, 0, 1)  # a "regular beat" of almost nothing is no beat
    bpm = np.array([bpm_of.get(p) or 0.0 for p in paths], float)
    # half/double time: fold into 80..160, unknown -> the median
    with np.errstate(divide="ignore", invalid="ignore"):
        b = np.where(bpm > 0, bpm, np.nan)
        b = np.where(b < 80, b * 2, b)
        b = np.where(b > 175, b / 2, b)
    b = np.where(np.isnan(b), np.nanmedian(b) if np.isfinite(b).any() else 120, b)
    cols["bpm"] = b

    def z(v):
        lo, hi = np.percentile(v, [2, 98])
        v = np.clip(v, lo, hi)
        return (v - v.mean()) / (v.std() + 1e-10)

    score = sum(WEIGHTS[k] * z(cols[k]) for k in WEIGHTS)
    edges = np.percentile(score, np.linspace(0, 100, LEVELS + 1)[1:-1])
    lv = np.searchsorted(edges, score, side="right") + 1
    return dict(zip(paths, (int(v) for v in lv)))
