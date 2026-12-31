"""Track suggestions: what to play after a track, from the user's own library.

Signals, combined into one score per candidate:
- Last.fm "similar tracks" and "similar artists" (optional, needs a free API key), matched to the library. Answers
  are cached on disk, so suggestions keep working at a gig without internet.
- The user's playlists: tracks placed next to the seed (or in the same list) in Mixxx playlists, history included.
- Mixability: BPM close to the seed (half/double time allowed) and a harmonically compatible key (Camelot wheel).
- Style: Discogs styles when `sclink styles` looked them up, else the genre tag, grouped in families (house, techno,
  disco, pop, rock…); a track without either takes its artist's most common family. Discogs styles in common
  (Deep House with Deep House) lift a candidate within its family.
- Label (from Discogs): tracks on the seed's label are candidates and get a bonus, unless the label says little about
  the sound (majors, or labels whose tracks in the library are of many styles). Unrelated styles are pushed far down, so a house track gets house, not pop.
- Energy (1-5, from `sclink energy`): the same level as the seed, or a step down / up when asked.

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
PER_ARTIST = 2  # at most this many tracks of one artist, while there are others to suggest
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


# -- style families -------------------------------------------------------------------------------------------

# (family, pattern on the lower-case genre), first match wins: specific styles before the generic words
FAMILIES = [
    ("kids", r"bambini|children|kids|natale|christmas|xmas|showtunes|musical"),
    ("soundtrack", r"soundtrack|colonn[ae] sonor|score"),
    ("dnb", r"drum ?(and|&|'?n'?) ?bass|jungle|dnb|dubstep|breakbeat|breaks"),
    ("trance", r"trance|psy"),
    ("techno", r"techno|minimal|industrial|\bebm\b"),
    ("house", r"house|deep tech|jackin|garage|afro house"),
    ("disco", r"disco|italo|funk|boogie|nu.?jazz|acid jazz"),
    ("chill", r"ambient|ambiente|chill|lounge|downtempo|lo.?fi|new ?age|easy listening|trip.?hop|balearic"),
    ("dancepop", r"eurodance|electro.?pop|synth.?pop|dance.?pop|\bedm\b"),
    ("electronic", r"electr|elettr|dance"),  # "Dance", "Dance/elettronica": iTunes' generic tags
    ("urban", r"hip.?hop|rap\b|r&b|rnb|soul|urban|trap\b|afrobeat"),
    ("reggae", r"reggae|dub\b|ska\b|dancehall"),
    ("latin", r"latin|salsa|tropical|reggaeton|brasil|mpb|cumbia|spagnol"),
    ("jazz", r"jazz|swing|blues|fusion|big band"),
    ("rock", r"rock|metal|punk|grunge|indie|alternativ|new wave|guitar"),
    ("pop", r"pop|cantautor|singer|songwriter|anni [0-9]|italian"),
    ("world", r"world|mondo|europa|folk|international|internazional|percussion"),
    ("classical", r"classic|classica|opera|orchestr"),
]
_FAMILIES = [(f, re.compile(p)) for f, p in FAMILIES]
# families that mix well together (both ways); "electronic" is the generic tag of every electronic style
RELATED = {
    frozenset(("house", "techno")): 0.75, frozenset(("house", "disco")): 0.8, frozenset(("house", "dancepop")): 0.6,
    frozenset(("disco", "dancepop")): 0.7, frozenset(("disco", "urban")): 0.6, frozenset(("disco", "pop")): 0.55,
    frozenset(("dancepop", "pop")): 0.75, frozenset(("techno", "trance")): 0.6, frozenset(("house", "chill")): 0.45,
    frozenset(("pop", "rock")): 0.5, frozenset(("urban", "reggae")): 0.55, frozenset(("jazz", "urban")): 0.5,
    frozenset(("latin", "world")): 0.6, frozenset(("latin", "pop")): 0.5, frozenset(("chill", "jazz")): 0.45,
    frozenset(("techno", "dnb")): 0.45, frozenset(("house", "latin")): 0.4,
}
ELECTRONIC = {"house", "techno", "disco", "dancepop", "trance", "dnb", "chill"}
UNRELATED = 0.2  # style factor for families that do not go together
UNKNOWN = 0.7  # one of the two has no style


def family(genre: str) -> str | None:
    g = (genre or "").lower().strip()
    if not g or g in ("other", "misc", "genre", "tutte", "sconosciuto", "unknown") or "unclassifiable" in g:
        return None
    for f, rx in _FAMILIES:
        if rx.search(g):
            return f
    return None


def style_score(a: str | None, b: str | None) -> float:
    if a is None or b is None:
        return UNKNOWN
    if a == b:
        return 1.0
    if "electronic" in (a, b):
        other = b if a == "electronic" else a
        return 0.8 if other in ELECTRONIC else UNRELATED
    return RELATED.get(frozenset((a, b)), UNRELATED)


def discogs_family(styles: list[str], genres: list[str]) -> str | None:
    """The family most of a track's Discogs styles fall in (the first styles count most)."""
    votes: dict[str, float] = defaultdict(float)
    for i, st in enumerate(styles):
        f = family(st)
        if f:
            votes[f] += 1.0 / (1 + i)
    if not votes:
        for g in genres:  # "Electronic", "Rock", "Funk / Soul"…
            f = family(g)
            if f:
                return f
        return None
    return max(votes, key=votes.get)


MAJORS = re.compile(r"\b(universal|sony|emi|warner|columbia|polydor|virgin|atlantic|rca|epic|capitol|mercury|"
                    r"island|parlophone|arista|bmg|ariola|decca|cbs|wea|ricordi|fonit|cgd|carosello|philips|"
                    r"interscope|republic|ministry of sound|now that'?s what|k-tel|ddd|time records|"
                    r"various|unknown|self.?released)\b", re.I)


def label_says_something(label: str, ids: list[int], style_of: dict) -> bool:
    """A label helps only if it is not a major / compilation house and most of its tracks share a style."""
    if MAJORS.search(label) or len(ids) < 2:
        return False
    fams = [style_of.get(i) for i in ids if style_of.get(i)]
    if not fams:
        return False
    top = max(set(fams), key=fams.count)
    return fams.count(top) / len(fams) >= 0.6


def _dc_key(artist: str, title: str) -> str:
    from ..styles import Cache

    return Cache.key(artist, title)


# -- energy ----------------------------------------------------------------------------------------------------

ENERGY_STEP = {"down": -1, "same": 0, "up": 1}


def energy_score(seed: int | None, cand: int | None, mode: str = "same") -> float:
    """How well a track's energy level (1-5) fits: the seed's level, or a step down / up from it."""
    if not seed or not cand:
        return 0.8
    target = min(5, max(1, seed + ENERGY_STEP.get(mode, 0)))
    if mode == "up" and cand < seed or mode == "down" and cand > seed:
        return 0.25  # the wrong way
    return {0: 1.0, 1: 0.7, 2: 0.4}.get(abs(cand - target), 0.2)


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
        from .. import energy as _e

        from .. import styles as _s

        ep, sp = _e.db_path(), _s.cache_path()
        stamp = (id(lib._by_id), len(lib._by_id), lib.db.stat().st_mtime if lib.db.exists() else 0,
                 ep.stat().st_mtime if ep.exists() else 0, sp.stat().st_mtime if sp.exists() else 0)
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
        self.style_of: dict[int, str | None] = {}
        self.artist_of: dict[int, str] = {}
        self.discogs_of: dict[int, list[str]] = {}
        self.dc_info: dict[int, dict] = {}  # Discogs answer per track (label, year, cover, have, want)
        dc = self._discogs()
        for tid, t in lib._by_id.items():
            a = norm_artist(t.artist)
            title = t.title
            if not a and " - " in title:  # "Artist - Title" in the title, no artist tag
                guess, title = title.split(" - ", 1)
                a = norm_artist(guess)
            self.artist_of[tid] = a
            self.by_name[(a, norm_title(title))].append(tid)
            if a:
                self.by_artist[a].append(tid)
            ds = dc.get(_dc_key(t.artist, t.title)) if dc else None
            if ds:
                self.dc_info[tid] = ds
            if ds and ds.get("styles"):
                self.discogs_of[tid] = ds["styles"]
                self.style_of[tid] = discogs_family(ds["styles"], ds.get("genres") or []) or family(t.genre)
            else:
                self.style_of[tid] = family(t.genre)
        # no usable genre: the artist's most common style
        for a, ids in self.by_artist.items():
            fams = [self.style_of[i] for i in ids if self.style_of[i]]
            if fams:
                top = max(set(fams), key=fams.count)
                for i in ids:
                    if self.style_of[i] is None:
                        self.style_of[i] = top
        self.energy_of = self._energy()
        self.by_label: dict[str, list[int]] = defaultdict(list)
        for tid, ds in self.dc_info.items():
            lb = ds.get("label")
            if lb:
                self.by_label[lb.lower()].append(tid)
        self.good_labels = {lb for lb, ids in self.by_label.items() if label_says_something(lb, ids, self.style_of)}
        self._indexed_for = stamp

    @staticmethod
    def _discogs() -> dict[str, dict]:
        try:
            from .. import styles
        except ImportError:
            return {}
        p = styles.cache_path()
        return styles.Cache(p).all() if p.exists() else {}

    def _item(self, tid, t, reasons, bs, ks, es, seed_energy, score) -> dict:
        why = list(dict.fromkeys(reasons))
        if any(w.endswith("similar track") for w in why):  # implies the artist is similar too
            why = [w for w in why if not w.endswith("similar artist")]
        if bs is not None and bs >= 0.75:
            why.append("BPM")
        if ks is not None and ks >= 0.8:
            why.append("key")
        if es >= 0.99 and seed_energy:
            why.append("energy")
        return {"path": t.path, "title": t.title, "artist": t.artist, "album": t.album, "genre": t.genre,
                "bpm": t.bpm, "key": camelot_name(self.key_of.get(tid, 0)), "score": round(score, 3),
                "energy": self.energy_of.get(tid), "style": self.style_of.get(tid), "why": why}

    def info(self) -> tuple[dict[int, int], dict[int, dict]]:
        """Energy level and Discogs answer per track id."""
        self._index()
        return self.energy_of, self.dc_info

    def energy(self) -> dict[int, int]:
        """Energy level (1-5) per track id."""
        self._index()
        return self.energy_of

    def _energy(self) -> dict[int, int]:
        """Energy level per track id, from `sclink energy`'s store (empty if it was never run)."""
        try:
            from .. import energy
        except ImportError:  # numpy missing
            return {}
        path = energy.db_path()
        if not path.exists():
            return {}
        feats = energy.Store(path).all()
        lv = energy.levels(feats, {t.path: t.bpm for t in self.library._by_id.values()})
        return {self.id_of[p]: v for p, v in lv.items() if p in self.id_of}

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
                    "SELECT c.id, c.name FROM crate_tracks ct JOIN crates c ON c.id = ct.crate_id WHERE ct.track_id = ?"
                    " AND (SELECT COUNT(*) FROM crate_tracks x WHERE x.crate_id = c.id) <= 300",  # big crates: work lists
                    (seed,)).fetchall():
                for (tid,) in con.execute("SELECT track_id FROM crate_tracks WHERE crate_id = ? LIMIT 400", (cid,)):
                    if tid != seed and 0.15 > out.get(tid, (0, ""))[0]:
                        out[tid] = (0.15, name)
        finally:
            con.close()
        return out

    def suggest(self, path: str, n: int = 20, exclude: set[str] = frozenset(), energy: str = "same") -> dict:
        self._index()
        lib = self.library
        seed_id = self.id_of.get(path)
        if seed_id is None:
            return {"seed": None, "items": [], "lastfm": "ok", "source": self.lastfm.source}
        seed = lib._by_id[seed_id]
        seed_key = self.key_of.get(seed_id, 0)
        seed_artist = self.artist_of.get(seed_id) or norm_artist(seed.artist)
        seed_style = self.style_of.get(seed_id)
        seed_energy = self.energy_of.get(seed_id)

        # affinity sources: {id: [score, reasons]}
        cand: dict[int, list] = defaultdict(lambda: [0.0, []])
        states = []
        q_artist, q_title = seed.artist, seed.title
        if not q_artist and " - " in q_title:
            q_artist, q_title = (x.strip() for x in q_title.split(" - ", 1))
        if q_artist:
            states.append(self.lastfm.want("track.getsimilar", q_artist, q_title))
            states.append(self.lastfm.want("artist.getsimilar", q_artist, hint=q_title))
            for it in self.lastfm.cached("track.getsimilar", q_artist, q_title) or []:
                for tid in self.by_name.get((norm_artist(it["artist"]), norm_title(it["title"])), []):
                    c = cand[tid]
                    c[0] = max(c[0], 0.5 + 0.5 * it["match"])
                    c[1].append(f"{self.lastfm.source}: similar track")
            for it in (self.lastfm.cached("artist.getsimilar", q_artist) or [])[:60]:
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
        seed_label = (self.dc_info.get(seed_id, {}).get("label") or "").lower()
        if seed_label in self.good_labels:
            for tid in self.by_label[seed_label]:
                if tid == seed_id:
                    continue
                c = cand[tid]
                c[0] = min(1.0, c[0] + 0.15) if c[0] else 0.3
                c[1].append(f"label: {self.dc_info[tid]['label']}")
        artists = {self.artist_of.get(t) for t in cand}
        if len(cand) < n * 2 or len(artists) < n:  # little affinity data, or few artists: same artist, then style
            for tid in self.by_artist.get(seed_artist, []):
                if tid != seed_id and tid not in cand:
                    cand[tid] = [0.3, ["same artist"]]
            genre_ok = family(seed.genre) is not None  # not "Other", "Unclassifiable"…
            if genre_ok or seed_style:
                for tid, t in lib._by_id.items():
                    if tid in cand or tid == seed_id:
                        continue
                    if genre_ok and t.genre == seed.genre:
                        cand[tid] = [0.12, ["same genre"]]
                    elif seed_style and self.style_of.get(tid) == seed_style:
                        cand[tid] = [0.08, ["same style"]]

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
            ss = style_score(seed_style, self.style_of.get(tid))
            shared = []
            if seed_id in self.discogs_of and tid in self.discogs_of:
                a, b = self.discogs_of[seed_id], self.discogs_of[tid]
                shared = [x for x in a if x in b]
                ss *= 0.85 + 0.15 * len(shared) / max(1, len(set(a) | set(b))) * 2
            es = energy_score(seed_energy, self.energy_of.get(tid), energy)
            same_genre = t.genre == seed.genre and family(seed.genre) is not None
            score = (aff * (1 - MIX_WEIGHT + MIX_WEIGHT * mix) + (0.05 if same_genre else 0)) \
                * ss * es
            items.append((score, tid, t, reasons + shared[:1], bs, ks, ss, es))
        # ties (many fallbacks score the same): closer BPM first, then a shuffle that stays the same for this seed
        items.sort(key=lambda x: (-round(x[0], 3), abs((x[2].bpm or 0) - (seed.bpm or 0)),
                                  hash((seed_id, x[1])) & 0xFFFF))
        out, per_artist, spare = [], defaultdict(int), []
        for score, tid, t, reasons, bs, ks, ss, es in items:
            name = (self.artist_of.get(tid) or norm_artist(t.artist), norm_title(t.title))
            if name in seen_names:  # the same song in another file/version
                continue
            if per_artist[name[0]] >= PER_ARTIST and name[0]:
                spare.append((score, tid, t, reasons, bs, ks, ss, es))  # only if the list stays short
                continue
            seen_names.add(name)
            per_artist[name[0]] += 1
            out.append(self._item(tid, t, reasons, bs, ks, es, seed_energy, score))
            if len(out) >= n:
                break
        for score, tid, t, reasons, bs, ks, ss, es in spare:  # few other artists: fill up
            if len(out) >= n:
                break
            name = (self.artist_of.get(tid) or norm_artist(t.artist), norm_title(t.title))
            if name not in seen_names:
                seen_names.add(name)
                out.append(self._item(tid, t, reasons, bs, ks, es, seed_energy, score))
        if "fetching" in states:
            state = "fetching"
        elif "offline" in states:
            state = "offline"
        else:
            state = "ok"
        return {"seed": {"path": seed.path, "title": seed.title, "artist": seed.artist, "bpm": seed.bpm,
                         "key": camelot_name(seed_key), "energy": seed_energy, "style": seed_style}, "mode": energy, "items": out, "lastfm": state, "source": self.lastfm.source}


def get(srv) -> Suggester:
    """The server's suggester, recreated after a reload (new module) or a library reload."""
    s = getattr(srv, "_suggester", None)
    if not isinstance(s, Suggester) or s.library is not srv.library:
        # keep the worker (and its thread) across library reloads, not across code reloads
        old = getattr(s, "lastfm", None)
        s = srv._suggester = Suggester(srv.library, old if isinstance(old, LastFm) else None)
    return s
