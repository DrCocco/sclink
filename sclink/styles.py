"""Styles from Discogs (Deep House, Tech House, Italo-Disco, Synth-pop…) for the tracks of the library.

Needs a Discogs personal access token (free account, Settings → Developers) in ~/.config/sclink/discogs.token or
SCLINK_DISCOGS_TOKEN. Artist and title of each track are sent to Discogs' database search; the styles of the first
matching releases are cached in ~/.cache/sclink/discogs.sqlite and used by the suggestions to keep to a style.
Discogs allows 60 requests a minute, so a whole library takes hours: `sclink styles` runs ahead of time, resumable.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

URL = "https://api.discogs.com/database/search"
UA = "sclink/0.1 +https://github.com/DrCocco/sclink"
SPACING = 1.05  # seconds between requests (60 a minute)


def token() -> str | None:
    t = os.environ.get("SCLINK_DISCOGS_TOKEN", "").strip()
    if not t:
        f = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "sclink" / "discogs.token"
        t = f.read_text().strip() if f.is_file() else ""
    return t or None


def cache_path() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "sclink" / "discogs.sqlite"


_MIX = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring|vs\.?|&|x|and|with)\s+.*$", re.I)


_TRACKNO = re.compile(r"^\s*(\d{1,3}|[a-d]\d{1,2})[\s._\-]+", re.I)


def query_of(artist: str, title: str) -> tuple[str, str]:
    """Main artist and bare title, the way Discogs lists them. Without an artist: ("", the whole title cleaned up),
    for a free-text search (the title is often "Artist - Title", sometimes the other way round)."""
    t = _MIX.sub("", title or "")
    if not (artist or "").strip():
        parts = [_TRACKNO.sub("", x).strip() for x in t.split(" - ")]
        return "", " ".join(x for x in parts if x and not x.isdigit())
    a = _FEAT.sub("", artist.split(",")[0]).strip()
    return a, _TRACKNO.sub("", t.split(" - ")[0]).strip()


class Cache:
    def __init__(self, path: Path | None = None):
        self.path = path or cache_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as con:
            con.execute("CREATE TABLE IF NOT EXISTS styles (q TEXT PRIMARY KEY, at REAL, body TEXT)")

    def _db(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def key(artist: str, title: str) -> str:
        a, t = query_of(artist, title)
        return f"{a.lower()}|{t.lower()}"

    def get(self, artist: str, title: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT body FROM styles WHERE q = ?", (self.key(artist, title),)).fetchone()
        return json.loads(r[0]) if r else None

    def all(self) -> dict[str, dict]:
        with self._db() as con:
            return {q: json.loads(b) for q, b in con.execute("SELECT q, body FROM styles")}

    def put(self, artist: str, title: str, body: dict):
        with self._db() as con:
            con.execute("INSERT OR REPLACE INTO styles VALUES (?, ?, ?)", (self.key(artist, title), time.time(),
                                                                            json.dumps(body)))


class RateLimited(Exception):
    pass


def _get(tok: str, params: dict) -> dict:
    req = urllib.request.Request(URL + "?" + urllib.parse.urlencode({**params, "per_page": "5"}),
                                 headers={"User-Agent": UA, "Authorization": f"Discogs token={tok}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited() from None
        raise


def search(tok: str, artist: str, title: str) -> dict:
    """{"styles": [...], "genres": [...]} from the first releases with this artist and track (empty if none)."""
    a, t = query_of(artist, title)
    d = _get(tok, {"type": "release", "artist": a, "track": t} if a else {"type": "release", "q": t})
    if a and not d.get("results"):  # tagged differently on Discogs: free text
        time.sleep(SPACING)
        d = _get(tok, {"type": "release", "q": f"{a} {t}"})
    styles, genres = Counter(), Counter()
    for i, res in enumerate(d.get("results", [])[:5]):
        w = 1.0 / (1 + i)  # the first results count most
        for s in res.get("style") or []:
            styles[s] += w
        for g in res.get("genre") or []:
            genres[g] += w
    return {"styles": [s for s, _ in styles.most_common(6)], "genres": [g for g, _ in genres.most_common(3)]}
