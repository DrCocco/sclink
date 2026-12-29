"""Track suggestions: what to play after a track, from the user's own library.

Signals, combined into one score per candidate:
- Last.fm "similar tracks" and "similar artists" (optional, needs a free API key), matched to the library. Answers
  are cached on disk, so suggestions keep working at a gig without internet.
- The user's playlists: tracks placed next to the seed (or in the same list) in Mixxx playlists, history included.
- Mixability: BPM close to the seed (half/double time allowed) and a harmonically compatible key (Camelot wheel).
- Same genre: a small bonus.

Network calls never run on the server's event loop: a worker thread fetches Last.fm in the background and the web
UI polls until the answer is there. This module is reloaded by `sclink pclink reload`.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

log = logging.getLogger("pclink.suggest")

LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
CACHE_DAYS = 90
MIX_WEIGHT = 0.5  # how much mixability scales affinity (0 = ignore, 1 = unmixable tracks drop to zero)


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "sclink"


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "sclink"


def lastfm_key() -> str | None:
    """SCLINK_LASTFM_KEY, else ~/.config/sclink/lastfm.key."""
    k = os.environ.get("SCLINK_LASTFM_KEY", "").strip()
    if not k:
        f = config_dir() / "lastfm.key"
        k = f.read_text().strip() if f.is_file() else ""
    return k or None


# -- text matching ----------------------------------------------------------------------------------------------

_MIX = re.compile(r"\s*[\(\[][^\)\]]*(original|extended|radio|club|mix|edit|remaster|version|feat|ft\.)[^\)\]]*[\)\]]",
                  re.I)
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring|with)\s+.*$", re.I)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"^the\s+", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def norm_title(s: str) -> str:
    return norm(_FEAT.sub("", _MIX.sub("", s or "")))


def norm_artist(s: str) -> str:
    s = _FEAT.sub("", s or "")
    return norm(re.split(r"\s*(?:,|&| x | vs\.? | and )\s*", s, maxsplit=1, flags=re.I)[0])


# -- mixability -------------------------------------------------------------------------------------------------

def camelot(key_id: int) -> tuple[int, str] | None:
    """Mixxx ChromaticKey (1-12 C..B major, 13-24 C..B minor) -> Camelot (number, 'A' minor / 'B' major)."""
    if not key_id or not 1 <= key_id <= 24:
        return None
    minor = key_id > 12
    k = (key_id - 1) % 12
    if minor:
        k = (k + 3) % 12  # relative major
    return (7 + 7 * k) % 12 + 1, "A" if minor else "B"


def key_score(a: int, b: int) -> float | None:
    """1 same key, 0.8 neighbours on the wheel or relative major/minor, 0.4 energy boost (+2), 0 clash."""
    ca, cb = camelot(a), camelot(b)
    if ca is None or cb is None:
        return None
    (na, ma), (nb, mb) = ca, cb
    d = min((na - nb) % 12, (nb - na) % 12)
    if (na, ma) == (nb, mb):
        return 1.0
    if (d == 1 and ma == mb) or (d == 0 and ma != mb):
        return 0.8
    if d == 2 and ma == mb:
        return 0.4
    return 0.0


def bpm_score(a: float, b: float) -> float | None:
    """1 at the same tempo, 0 at 8% or more apart; half and double time count as the same tempo."""
    if not a or not b:
        return None
    r = b / a
    off = min(abs(r - 1), abs(r * 2 - 1), abs(r / 2 - 1))
    return max(0.0, 1 - off / 0.08)


def camelot_name(key_id: int) -> str:
    c = camelot(key_id)
    return f"{c[0]}{c[1]}" if c else ""


# -- similarity from the web, cached, fetched by a worker thread ----------------------------------------------

UA = "sclink/0.1 ( https://github.com/DrCocco/sclink )"
LB = "https://labs.api.listenbrainz.org"
LB_ARTISTS = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
LB_RECORDINGS = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"


class Unavailable(Exception):
    """The service refused for now (rate limit, maintenance): try again later, keep nothing."""


class LastFm:
    """Similar tracks and artists: from Last.fm when there is a usable key (new keys need Last.fm Pro), otherwise
    from ListenBrainz (free, no key: the track is identified by artist and title, then its similar recordings and
    its artist's similar artists are asked for)."""

    def __init__(self, key: str | None, path: Path):
        self.key = key
        self.source = "Last.fm" if key else "ListenBrainz"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._db() as con:
            con.execute("CREATE TABLE IF NOT EXISTS answers (q TEXT PRIMARY KEY, at REAL, body TEXT)")
        self.pending: set[str] = set()
        self.lock = threading.Lock()
        self.jobs: queue.Queue = queue.Queue()
        self.offline_until = 0.0
        self.thread = threading.Thread(target=self._work, name="similarity", daemon=True)
        self.thread.start()

    def _db(self):
        return sqlite3.connect(self.path, timeout=5)

    def supports(self, method: str) -> bool:
        return method in ("track.getsimilar", "artist.getsimilar")

    def _q(self, method: str, artist: str, track: str = "") -> str:
        ns = "" if self.source == "Last.fm" else "lb:"
        return f"{ns}{method}|{norm_artist(artist)}|{norm_title(track)}"

    def cached(self, method: str, artist: str, track: str = "") -> list | None:
        """The cached answer (list of items), or None when it was never fetched."""
        if not self.supports(method):
            return None
        with self._db() as con:
            r = con.execute("SELECT body FROM answers WHERE q = ?", (self._q(method, artist, track),)).fetchone()
        return json.loads(r[0]) if r else None

    def want(self, method: str, artist: str, track: str = "", hint: str = "") -> str:
        """Queue a fetch if needed. Returns 'cached', 'fetching' or 'offline'. `hint`: a title by `artist`, which
        ListenBrainz needs to identify an artist."""
        if not self.supports(method):
            return "cached"
        q = self._q(method, artist, track)
        with self._db() as con:
            r = con.execute("SELECT at FROM answers WHERE q = ?", (q,)).fetchone()
        if r and time.time() - r[0] < CACHE_DAYS * 86400:
            return "cached"
        if time.time() < self.offline_until:
            return "cached" if r else "offline"
        with self.lock:
            if q not in self.pending:
                self.pending.add(q)
                self.jobs.put((q, method, artist, track or hint))
        return "fetching"

    def busy(self) -> bool:
        with self.lock:
            return bool(self.pending)

    def _work(self):
        while True:
            q, method, artist, track = self.jobs.get()
            try:
                if not self.supports(method):
                    continue  # Last.fm was dropped meanwhile
                wait = self.offline_until - time.time()
                if wait > 0:  # busy or no network: wait, then try (the job is not lost)
                    time.sleep(wait)
                if self.source == "Last.fm":
                    items = self._lastfm(method, artist, track)
                else:
                    items = self._listenbrainz(method, artist, track)
                if items is not None:
                    with self._db() as con:
                        con.execute("INSERT OR REPLACE INTO answers VALUES (?, ?, ?)", (q, time.time(), json.dumps(items)))
            except Unavailable as e:
                log.info("%s busy (%s): retrying in a minute", self.source, e)
                self.offline_until = time.time() + 60
            except OSError as e:  # no network: stop trying for a while, answer from the cache
                log.info("%s unreachable (%s): suggestions from the cache and the library for 5 minutes", self.source, e)
                self.offline_until = time.time() + 300
            except Exception:
                log.exception("%s: %s %s - %s", self.source, method, artist, track)
            finally:
                with self.lock:
                    self.pending.discard(q)
                time.sleep(0.25 if self.source == "Last.fm" else 1.1)  # MusicBrainz allows one request a second

    @staticmethod
    def _get(url: str) -> dict | list:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504):
                raise Unavailable(f"HTTP {e.code}") from None
            try:
                return json.loads(e.read() or b"{}")
            except ValueError:
                return {"error": e.code, "message": f"HTTP {e.code}"}

    def _lastfm(self, method: str, artist: str, track: str) -> list | None:
        params = {"method": method, "artist": artist, "api_key": self.key, "format": "json", "limit": "100",
                  "autocorrect": "1"}
        if track:
            params["track"] = track
        d = self._get(LASTFM_URL + "?" + urllib.parse.urlencode(params))
        if "error" in d:
            if d["error"] == 6:  # track/artist not known: cache the empty answer
                return []
            if d["error"] in (10, 26, 33):  # invalid / suspended key, or "Pro Required"
                log.warning("Last.fm: %s; using ListenBrainz instead", d.get("message"))
                self.source = "ListenBrainz"
                return None
            log.warning("Last.fm %s: %s", method, d.get("message"))
            return None
        if method == "track.getsimilar":
            return [{"artist": t.get("artist", {}).get("name", ""), "title": t.get("name", ""),
                     "match": float(t.get("match") or 0)} for t in d.get("similartracks", {}).get("track", [])]
        return [{"artist": a.get("name", ""), "match": float(a.get("match") or 0)}
                for a in d.get("similarartists", {}).get("artist", [])]

    def _lookup(self, artist: str, title: str) -> dict | None:
        """MusicBrainz ids of a track from artist and title (ListenBrainz labs, cached)."""
        q = f"lb:acr|{norm_artist(artist)}|{norm_title(title)}"
        with self._db() as con:
            r = con.execute("SELECT body FROM answers WHERE q = ?", (q,)).fetchone()
        if r:
            return json.loads(r[0]) or None
        args = urllib.parse.urlencode({"artist_credit_name": artist, "recording_name": title})
        d = self._get(f"{LB}/acr-lookup/json?{args}")
        hit = d[0] if isinstance(d, list) and d else {}
        ids = {"artist_mbids": hit.get("artist_mbids") or [], "recording_mbid": hit.get("recording_mbid")} if hit else {}
        with self._db() as con:
            con.execute("INSERT OR REPLACE INTO answers VALUES (?, ?, ?)", (q, time.time(), json.dumps(ids)))
        time.sleep(1.0)
        return ids or None

    def _listenbrainz(self, method: str, artist: str, title: str) -> list | None:
        if not title:
            return None  # nothing to identify the artist with
        ids = self._lookup(artist, title)
        if not ids:
            return []  # unknown to MusicBrainz
        if method == "track.getsimilar":
            if not ids.get("recording_mbid"):
                return []
            d = self._get(f"{LB}/similar-recordings/json?recording_mbids={ids['recording_mbid']}&algorithm={LB_RECORDINGS}")
            if isinstance(d, dict):
                return None
            rows = [x for x in d if x.get("recording_name")]
            top = max((x.get("score") or 0 for x in rows), default=0) or 1
            return [{"artist": x.get("artist_credit_name", ""), "title": x["recording_name"],
                     "match": round((x.get("score") or 0) / top, 3)} for x in rows]
        if not ids.get("artist_mbids"):
            return []
        mbid = ids["artist_mbids"][0]
        d = self._get(f"{LB}/similar-artists/json?artist_mbids={mbid}&algorithm={LB_ARTISTS}")
        if isinstance(d, dict):
            log.warning("ListenBrainz: %s", d.get("message") or d)
            return None
        rows = [a for a in d if a.get("artist_mbid") != mbid and a.get("name")]
        top = max((a.get("score") or 0 for a in rows), default=0) or 1
        return [{"artist": a["name"], "match": round((a.get("score") or 0) / top, 3)} for a in rows]


# -- the engine -------------------------------------------------------------------------------------------------

class Suggester:
    def __init__(self, library, lastfm: LastFm | None = None):
        self.library = library
        self.lastfm = lastfm or LastFm(lastfm_key(), cache_dir() / "lastfm.sqlite")
        self._indexed_for = None

    def _index(self):
        """Per-track key/genre and lookup tables, rebuilt when the library is reloaded."""
        lib = self.library
        stamp = (id(lib._by_id), len(lib._by_id), lib.db.stat().st_mtime if lib.db.exists() else 0)
        if self._indexed_for == stamp:
            return
        self.id_of = {t.path: i for i, t in lib._by_id.items()}
        self.key_of: dict[int, int] = {}
        if lib.db.exists():
            con = sqlite3.connect(f"file:{lib.db}?mode=ro", uri=True)
            try:
                for tid, kid in con.execute("SELECT id, key_id FROM library WHERE key_id > 0"):
                    self.key_of[tid] = kid
            finally:
                con.close()
        self.by_name: dict[tuple[str, str], list[int]] = defaultdict(list)
        self.by_artist: dict[str, list[int]] = defaultdict(list)
        for tid, t in lib._by_id.items():
            a = norm_artist(t.artist)
            self.by_name[(a, norm_title(t.title))].append(tid)
            if a:
                self.by_artist[a].append(tid)
        self._indexed_for = stamp

    def _playlist_neighbours(self, seed: int) -> dict[int, tuple[float, str]]:
        """Tracks near the seed in the user's playlists: {id: (score 0..1, playlist name)}."""
        out: dict[int, tuple[float, str]] = {}
        con = sqlite3.connect(f"file:{self.library.db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT p.id, p.name, pt.position FROM PlaylistTracks pt JOIN Playlists p ON p.id = pt.playlist_id"
                " WHERE pt.track_id = ? AND p.hidden <> 1", (seed,)).fetchall()
            for pid, name, pos in rows:
                for tid, p2 in con.execute(
                        "SELECT track_id, position FROM PlaylistTracks WHERE playlist_id = ? AND position BETWEEN ? AND ?",
                        (pid, pos - 4, pos + 4)):
                    if tid == seed:
                        continue
                    d = abs(p2 - pos)
                    s = {1: 1.0, 2: 0.6, 3: 0.4, 4: 0.3}.get(d, 0.2)
                    if s > out.get(tid, (0, ""))[0]:
                        out[tid] = (s, name)
            for cid, name in con.execute(
                    "SELECT c.id, c.name FROM crate_tracks ct JOIN crates c ON c.id = ct.crate_id WHERE ct.track_id = ?",
                    (seed,)).fetchall():
                for (tid,) in con.execute("SELECT track_id FROM crate_tracks WHERE crate_id = ? LIMIT 400", (cid,)):
                    if tid != seed and 0.15 > out.get(tid, (0, ""))[0]:
                        out[tid] = (0.15, name)
        finally:
            con.close()
        return out

    def suggest(self, path: str, n: int = 20, exclude: set[str] = frozenset()) -> dict:
        self._index()
        lib = self.library
        seed_id = self.id_of.get(path)
        if seed_id is None:
            return {"seed": None, "items": [], "lastfm": "ok", "source": self.lastfm.source}
        seed = lib._by_id[seed_id]
        seed_key = self.key_of.get(seed_id, 0)
        seed_artist = norm_artist(seed.artist)

        # affinity sources: {id: [score, reasons]}
        cand: dict[int, list] = defaultdict(lambda: [0.0, []])
        states = []
        if seed.artist:
            states.append(self.lastfm.want("track.getsimilar", seed.artist, seed.title))
            states.append(self.lastfm.want("artist.getsimilar", seed.artist, hint=seed.title))
            for it in self.lastfm.cached("track.getsimilar", seed.artist, seed.title) or []:
                for tid in self.by_name.get((norm_artist(it["artist"]), norm_title(it["title"])), []):
                    c = cand[tid]
                    c[0] = max(c[0], 0.5 + 0.5 * it["match"])
                    c[1].append(f"{self.lastfm.source}: similar track")
            for it in (self.lastfm.cached("artist.getsimilar", seed.artist) or [])[:60]:
                for tid in self.by_artist.get(norm_artist(it["artist"]), []):
                    c = cand[tid]
                    c[0] = max(c[0], 0.25 + 0.35 * it["match"])
                    label = f"{self.lastfm.source}: similar artist"
                    if label not in c[1]:
                        c[1].append(label)
        for tid, (s, name) in self._playlist_neighbours(seed_id).items():
            c = cand[tid]
            c[0] = min(1.0, c[0] + 0.6 * s) if c[0] else 0.6 * s
            c[1].append(f"playlist: {name}")
        if len(cand) < n * 2:  # little affinity data: same artist, then same genre
            for tid in self.by_artist.get(seed_artist, []):
                if tid != seed_id and tid not in cand:
                    cand[tid] = [0.3, ["same artist"]]
            if seed.genre:
                for tid, t in lib._by_id.items():
                    if t.genre == seed.genre and tid not in cand and tid != seed_id:
                        cand[tid] = [0.12, ["same genre"]]

        seen_names = {(seed_artist, norm_title(seed.title))}
        items = []
        for tid, (aff, reasons) in cand.items():
            t = lib._by_id.get(tid)
            if t is None or tid == seed_id or t.path in exclude:
                continue
            ks = key_score(seed_key, self.key_of.get(tid, 0))
            bs = bpm_score(seed.bpm, t.bpm)
            parts = [x for x in (bs, ks) if x is not None]
            mix = sum(parts) / len(parts) if parts else 0.5
            score = aff * (1 - MIX_WEIGHT + MIX_WEIGHT * mix) + (0.05 if seed.genre and t.genre == seed.genre else 0)
            items.append((score, tid, t, reasons, bs, ks))
        items.sort(key=lambda x: -x[0])
        out = []
        for score, tid, t, reasons, bs, ks in items:
            name = (norm_artist(t.artist), norm_title(t.title))
            if name in seen_names:  # the same song in another file/version
                continue
            seen_names.add(name)
            why = list(dict.fromkeys(reasons))
            if any(w.endswith("similar track") for w in why):  # implies the artist is similar too
                why = [w for w in why if not w.endswith("similar artist")]
            if bs is not None and bs >= 0.75:
                why.append("BPM")
            if ks is not None and ks >= 0.8:
                why.append("key")
            out.append({"path": t.path, "title": t.title, "artist": t.artist, "album": t.album, "genre": t.genre,
                        "bpm": t.bpm, "key": camelot_name(self.key_of.get(tid, 0)), "score": round(score, 3),
                        "why": why})
            if len(out) >= n:
                break
        if "fetching" in states:
            state = "fetching"
        elif "offline" in states:
            state = "offline"
        else:
            state = "ok"
        return {"seed": {"path": seed.path, "title": seed.title, "artist": seed.artist, "bpm": seed.bpm,
                         "key": camelot_name(seed_key)}, "items": out, "lastfm": state, "source": self.lastfm.source}


def get(srv) -> Suggester:
    """The server's suggester, recreated after a reload (new module) or a library reload."""
    s = getattr(srv, "_suggester", None)
    if not isinstance(s, Suggester) or s.library is not srv.library:
        # keep the worker (and its thread) across library reloads, not across code reloads
        old = getattr(s, "lastfm", None)
        s = srv._suggester = Suggester(srv.library, old if isinstance(old, LastFm) else None)
    return s
