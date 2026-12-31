"""Web UI of the PC-Link server: choose and filter the track list on the computer, scroll it with the knob.

Served on 127.0.0.1 by PcLinkServer; this module is reloaded by `sclink pclink reload`.
API (JSON):
  GET  /api/library          tracks (Mixxx, under the shared roots), playlists, crates, roots
  GET  /api/players          linked players: state, loaded title, list shown, cursor
  POST /api/view             {players: [n] | null, name, paths: [...]}  show this list on the player(s)
  POST /api/cursor           {player, index}                            move the player's selection
  POST /api/load             {player, path, force}                      load a track
  POST /api/reload-library   re-read the Mixxx database
  GET  /nowplaying           "now playing" overlay of the players (OBS browser source; ?bg=transparent, ?layout=)
  GET  /nowplaying?setup=1   page that builds the overlay's address, with a preview
  GET  /api/lan              whether --ui-lan is on, and this computer's addresses
  GET  /api/suggest[?path=]  tracks to play after `path` (default: the track loaded last), with the reasons
  GET  /api/cover?path=...   cover art: embedded in the file, else Engine's .DDJMEMO artwork, else cover.jpg
"""
from __future__ import annotations

import re
import json
import logging
import sqlite3
import importlib
import time
from collections import OrderedDict
from pathlib import Path

from . import suggest

suggest = importlib.reload(suggest)  # `sclink pclink reload` reloads this module, and with it the suggester

log = logging.getLogger("pclink.webui")

STATE_NAMES = {1: "play", 2: "pause", 3: "cue"}
FOLDER_IMAGES = ("cover", "folder", "front", "album", "artwork")
_cover_cache: OrderedDict[str, tuple[str, bytes] | None] = OrderedDict()


def _sniff(data: bytes) -> str:
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


def _embedded_cover(path: Path) -> bytes | None:
    try:
        import mutagen
        from mutagen.id3 import ID3
        from mutagen.mp4 import MP4
    except ImportError:
        return None
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    if isinstance(f, MP4):
        covr = (f.tags or {}).get("covr")
        return bytes(covr[0]) if covr else None
    if getattr(f, "pictures", None):  # FLAC
        return f.pictures[0].data
    tags = f.tags
    if isinstance(tags, ID3):  # mp3, aiff, wav
        pics = tags.getall("APIC")
        front = [p for p in pics if p.type == 3]
        return (front or pics)[0].data if pics else None
    return None


def find_cover(path: Path) -> tuple[str, bytes] | None:
    key = str(path)
    if key in _cover_cache:
        _cover_cache.move_to_end(key)
        return _cover_cache[key]
    data = _embedded_cover(path)
    if data is None:
        try:
            from ..egi.memo import Memo

            m = Memo.for_audio(path)
            data = m.artwork_jpeg if m is not None and m.artwork_jpeg else None
        except Exception:
            data = None
    if data is None:
        try:
            for e in sorted(path.parent.iterdir()):
                if e.suffix.lower() in (".jpg", ".jpeg", ".png") and e.stem.lower() in FOLDER_IMAGES:
                    data = e.read_bytes()
                    break
        except OSError:
            pass
    out = (_sniff(data), data) if data else None
    _cover_cache[key] = out
    while len(_cover_cache) > 400:
        _cover_cache.popitem(last=False)
    return out


def _json(obj, status: int = 200):
    return status, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode()


def _err(msg: str, status: int = 400):
    return _json({"ok": False, "error": msg}, status)


def _year(discogs, tag) -> int | str:
    """The original year: the earliest of Discogs' and the tag's (compilations carry their own year in the tag)."""
    m = re.match(r"\s*(\d{4})", str(tag or ""))
    ys = [y for y in (discogs, int(m.group(1)) if m else None) if y and 1900 < y <= 2100]
    return min(ys) if ys else ""


def library_json(srv) -> dict:
    lib = srv.library
    ids = lib._by_id
    tracks, playlists, crates = [], [], []
    try:
        energy_of, dc = suggest.get(srv).info()
    except Exception:
        log.exception("energy levels / Discogs")
        energy_of, dc = {}, {}
    if lib.db.exists():
        con = sqlite3.connect(f"file:{lib.db}?mode=ro", uri=True)
        try:
            for tid, key, year, dur, rating, played in con.execute(
                "SELECT id, key, year, duration, rating, timesplayed FROM library WHERE mixxx_deleted = 0"
            ):
                t = ids.get(tid)
                if t is None:
                    continue
                tracks.append({"id": tid, "path": t.path, "title": t.title, "artist": t.artist, "album": t.album,
                               "genre": t.genre, "bpm": t.bpm, "key": key or "",
                               "year": _year(dc.get(tid, {}).get("year"), year), "label": dc.get(tid, {}).get("label") or "",
                               "duration": round(dur or 0), "rating": rating or 0, "played": played or 0,
                               "energy": energy_of.get(tid, 0)})
            for pid, name in con.execute("SELECT id, name FROM Playlists WHERE hidden = 0 ORDER BY name COLLATE NOCASE"):
                tl = [r[0] for r in con.execute(
                    "SELECT track_id FROM PlaylistTracks WHERE playlist_id = ? ORDER BY position", (pid,)) if r[0] in ids]
                playlists.append({"id": pid, "name": name, "tracks": tl})
            for cid, name in con.execute("SELECT id, name FROM crates WHERE show = 1 ORDER BY name COLLATE NOCASE"):
                tl = [r[0] for r in con.execute("SELECT track_id FROM crate_tracks WHERE crate_id = ?", (cid,))
                      if r[0] in ids]
                crates.append({"id": cid, "name": name, "tracks": tl})
        finally:
            con.close()
    return {"tracks": tracks, "playlists": playlists, "crates": crates, "roots": [str(r) for r in lib.roots]}


_extra_cache: OrderedDict[str, dict] = OrderedDict()
_onair: dict[int, dict] = {}  # player -> {path, since, played, last}


def _track_extra(srv, path: str) -> dict:
    """key / year / duration of a track from the Mixxx database (cached)."""
    if path in _extra_cache:
        return _extra_cache[path]
    extra = {"key": "", "year": "", "duration": 0}
    db = srv.library.db
    if db.exists():
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            r = con.execute("SELECT l.key, l.year, l.duration FROM library l JOIN track_locations t"
                            " ON l.location = t.id WHERE t.location = ?", (path,)).fetchone()
            if r:
                extra = {"key": r[0] or "", "year": r[1] or "", "duration": round(r[2] or 0)}
        except sqlite3.Error:
            pass
        finally:
            con.close()
    _extra_cache[path] = extra
    if len(_extra_cache) > 200:
        _extra_cache.popitem(last=False)
    return extra


def _play_clock(s, now: float) -> dict:
    """Seconds this track has been playing (play state only) and when it last started playing."""
    path = s.current.path if s.current else None
    c = _onair.get(s.player_no)
    if c is None or c["path"] != path:
        c = _onair[s.player_no] = {"path": path, "started": 0.0, "played": 0.0, "last": now, "was": False}
    playing = s.play_state == 1 and path is not None
    if playing and c["was"]:
        c["played"] += min(now - c["last"], 5.0)
    if playing and not c["was"]:
        c["started"] = now
    c["was"], c["last"] = playing, now
    return {"played": round(c["played"]), "started": c["started"]}


def _note_loads(srv, now: float):
    """Remember the tracks loaded on the players, newest last (seed and exclusions for suggestions)."""
    log_ = srv.__dict__.setdefault("_load_log", OrderedDict())
    last = srv.__dict__.setdefault("_last_loaded", {})
    for s in srv.ufcb.players.values():
        p = s.current.path if s.current else None
        if p and last.get(s.player_no) != p:
            last[s.player_no] = p
            log_.pop(p, None)
            log_[p] = now
            while len(log_) > 500:
                log_.popitem(last=False)


def players_json(srv) -> list[dict]:
    now = time.time()
    _note_loads(srv, now)
    out = []
    for s in sorted(srv.ufcb.players.values(), key=lambda s: s.player_no):
        track = None
        if s.current:
            t = s.current
            track = {"title": t.title or s.title, "artist": t.artist, "album": t.album, "genre": t.genre,
                     "bpm": t.bpm, **_track_extra(srv, t.path)}
        out.append({"player": s.player_no, "ip": s.ip, "linked": s.linked, "state": s.play_state,
                    "state_name": STATE_NAMES.get(s.play_state, "stop"), "title": s.title,
                    "loaded": s.current.path if s.current else None, "track": track, **_play_clock(s, now),
                    "browser": s.browser.state() if s.browser is not None else None})
    return out


def _sessions(srv, players):
    return [s for s in srv.ufcb.players.values() if players is None or s.player_no in players]


def handle(srv, method: str, path: str, query: dict, body: bytes):
    status, ctype, out = _handle(srv, method, path, query, body)
    if method == "POST" and path != "/api/view":
        log.info("%s %s -> %d %s", method, path, status, out[:120].decode("utf-8", "replace") if status != 200 else "")
    elif status >= 400:
        log.info("%s %s -> %d", method, path, status)
    return status, ctype, out


def _handle(srv, method: str, path: str, query: dict, body: bytes):
    if method == "GET" and path in ("/", "/index.html"):
        return 200, "text/html; charset=utf-8", PAGE.encode()
    if method == "GET" and path in ("/nowplaying", "/nowplaying.html"):
        # ?setup=1: the page that builds the address of the overlay (also shared with --ui-lan, like /nowplaying)
        return 200, "text/html; charset=utf-8", (NPSETUP if "setup" in query else NOWPLAYING).encode()
    if method == "GET" and path == "/api/lan":
        from .server import _lan_addresses
        lan = bool(getattr(srv, "ui_lan", False))
        return _json({"lan": lan, "port": getattr(srv, "ui_port", 0), "ips": _lan_addresses() if lan else []})
    if method == "GET" and path == "/api/library":
        return _json(library_json(srv))
    if method == "GET" and path == "/api/players":
        return _json(players_json(srv))
    if method == "GET" and path == "/api/suggest":
        _note_loads(srv, time.time())
        loads = srv.__dict__.get("_load_log", OrderedDict())
        seed = (query.get("path") or [None])[0] or (next(reversed(loads)) if loads else None)
        if not seed:
            return _json({"seed": None, "items": [], "lastfm": "idle"})
        try:
            n = max(1, min(int((query.get("n") or ["25"])[0]), 100))
        except ValueError:
            n = 25
        mode = (query.get("energy") or ["same"])[0]
        return _json(suggest.get(srv).suggest(seed, n, exclude=set(loads),
                                              energy=mode if mode in suggest.ENERGY_STEP else "same"))
    if method == "GET" and path == "/api/cover":
        p = (query.get("path") or [""])[0]
        if p not in srv.library._by_path:
            return _err("not found", 404)
        c = find_cover(Path(p))
        if c is None:
            return 200, "image/svg+xml", NO_COVER.encode()
        return 200, c[0], c[1]
    if method != "POST":
        return _err("not found", 404)
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        return _err("bad JSON")
    if path == "/api/view":
        lib = srv.library
        tracks = [lib.track_for_path(Path(p)) for p in req.get("paths", []) if p in lib._by_path]
        hit = _sessions(srv, req.get("players"))
        lead = None
        for s in hit:
            if s.browser is not None:
                s.browser.set_view(req.get("name") or "PC", tracks, None if lead is None else lead.browser.track_index)
                lead = lead or s
        log.info("view %r (%d tracks) -> players %s", req.get("name"), len(tracks), [s.player_no for s in hit])
        return _json({"ok": True, "players": [s.player_no for s in hit]})
    if path == "/api/cursor":
        for s in _sessions(srv, [req.get("player")]):
            if s.browser is not None:
                s.browser.set_index(int(req.get("index", 0)))
                srv.ufcb.share_cursor(s)
        return _json({"ok": True})
    if path == "/api/load":
        p = Path(req.get("path", ""))
        if str(p) not in srv.library._by_path or not srv.fs.visible(p) or not p.is_file():
            return _err("track not in the shared library")
        t = srv.library.track_for_path(p)
        srv._export_root()
        hit = srv.ufcb.load(req.get("player"), t, force=bool(req.get("force")))
        if not hit:
            return _json({"ok": False, "playing": True, "error": "il lettore sta suonando"}, 409)
        return _json({"ok": True, "players": [s.player_no for s in hit], "title": t.title})
    if path == "/api/reload-library":
        srv.library.reload()
        return _json({"ok": True, "tracks": len(srv.library._by_id)})
    return _err("not found", 404)


I18N_JS = r"""
// i18n: English in the code, Italian when the browser asks for it (or ?lang=it)
const LANG = (new URLSearchParams(location.search).get("lang") || navigator.language || "en").slice(0, 2);
const IT = {
  "Now playing page (also for OBS)": "Pagina now playing (anche per OBS)",
  "Choose the now playing options and get the address for OBS": "Scegli le opzioni del now playing e copia l'indirizzo per OBS", "no player linked": "nessun lettore collegato",
  "Search title, artist, album…": "Cerca titolo, artista, album…", "All genres": "Tutti i generi", "from": "da", "to": "a",
  "All keys": "Tutte le key", "Clear": "Azzera", "Re-read the Mixxx database": "Rilegge il database di Mixxx",
  "Year": "Anno", "Energy": "Energia", "Any energy": "Ogni energia", "Energy: 1 calm … 5 peak time": "Energia: 1 calma … 5 picco",
  "Energy of the suggestions": "Energia dei suggerimenti", "Calmer: a step down": "Calma: un gradino sotto",
  "Same energy": "Stessa energia", "Lift: a step up": "Alza: un gradino sopra",
  "Title": "Titolo", "Artist": "Artista", "Genre": "Genere", "Time": "Durata", "Played": "Suonata",
  "All tracks": "Tutte le tracce", "Library": "Libreria", "none": "nessuna", "Folders": "Cartelle",
  "{n} tracks": "{n} tracce", "Mixxx library re-read": "Libreria di Mixxx riletta",
  "player {n} selection": "selezione lettore {n}", "loaded on player {n}": "caricata sul lettore {n}",
  "Showing the first {a} of {b}: filter to narrow down (the player gets them all).":
    "Mostrate le prime {a} di {b}: usa i filtri per restringere (sul lettore ci sono tutte).",
  "No tracks.": "Nessuna traccia.",
  "No player active: click a player at the top to send it the list":
    "Nessun lettore attivo: clicca su un lettore in alto per mandargli la lista",
  "\"{t}\" → player {n}": "\"{t}\" → lettore {n}", "Player {n} is playing": "Il lettore {n} sta suonando",
  "Load anyway": "Carica comunque", "error": "errore", "Choose a player at the top first": "Scegli prima un lettore in alto",
"PC list": "lista PC", "on the player": "dal lettore",
  "Click: the list chosen here goes to this player · drop a track here to load it":
    "Clic: la lista scelta qui va su questo lettore · trascina qui una traccia per caricarla",
  "Drop a track here to load it · click: bring this deck back to the list chosen here":
    "Trascina qui una traccia per caricarla · clic: riporta questo deck sulla lista scelta qui",
  "All decks are playing: drag the track onto one to load it there":
    "Tutti i deck stanno suonando: trascina la traccia su uno per caricarla lì",
  "Move left": "Sposta a sinistra", "Move right": "Sposta a destra", "pause": "pausa", "unlinked": "scollegato",
  "Waiting for players…": "In attesa dei lettori…",
  "Suggested": "Suggeriti", "Why": "Perché", "For": "Per",
  "Press ✦ Suggest on a deck to get tracks to play after its track": "Premi ✦ Suggerisci su un deck per avere brani da mettere dopo il suo",
  "Suggest": "Suggerisci", "Suggest tracks to play after this one": "Suggerisci brani da mettere dopo questo",
  "asking {s}…": "chiedo a {s}…", "{s} unreachable: cache and library only": "{s} non raggiungibile: solo cache e libreria",
};
const L = (s, v = {}) => ((LANG === "it" && IT[s]) || s).replace(/\{(\w+)\}/g, (_, k) => v[k]);
document.documentElement.lang = LANG === "it" ? "it" : "en";
for (const el of document.querySelectorAll("[data-l]")) el.textContent = L(el.dataset.l);
for (const el of document.querySelectorAll("[data-lp]")) el.placeholder = L(el.dataset.lp);
for (const el of document.querySelectorAll("[data-lt]")) el.title = L(el.dataset.lt);
for (const el of document.querySelectorAll("option[value='']")) el.textContent = L(el.textContent);
"""

NO_COVER = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40"><rect width="40" height="40" fill="#22262b"/>
<circle cx="20" cy="20" r="11" fill="none" stroke="#3a4047" stroke-width="2"/><circle cx="20" cy="20" r="2.5" fill="#3a4047"/></svg>"""

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>sclink · PC-Link</title>
<style>
:root {
  --bg: #121417; --panel: #1a1d21; --panel2: #22262b; --line: #2e3339; --text: #e6e8eb; --dim: #8b929a;
  --accent: #e0a526; --p1: #4fa3ff; --p2: #ff6b8a; --p3: #6ad48a; --p4: #c58cff; --warn: #ff8a3d;
  font-family: system-ui, -apple-system, "Segoe UI", sans-serif; font-size: 14px;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); height: 100vh; display: grid;
       grid-template-rows: auto auto 1fr; grid-template-columns: 260px 1fr; }
header { grid-column: 1 / -1; display: flex; align-items: center; gap: 16px; padding: 10px 16px;
         background: var(--panel); border-bottom: 1px solid var(--line); }
header h1 { font-size: 15px; margin: 0; font-weight: 600; letter-spacing: .02em; }
header h1 span { color: var(--dim); font-weight: 400; }
header h1 a.np { color: var(--dim); font-weight: 400; font-size: 12px; text-decoration: none; margin-left: 8px;
                 border: 1px solid var(--line); border-radius: 10px; padding: 1px 8px; }
header h1 a.np:hover { color: var(--text); border-color: var(--dim); }
#players { display: flex; gap: 10px; flex: 1; min-width: 0; }
.player { display: flex; align-items: center; gap: 12px; padding: 8px 14px; border-radius: 8px; cursor: pointer;
          background: var(--panel2); border: 1px solid var(--line); flex: 1 1 0; min-width: 0; user-select: none; }
.player.target { border-color: var(--pc); box-shadow: 0 0 0 1px var(--pc) inset; }
.player .num { width: 26px; height: 26px; border-radius: 50%; display: grid; place-items: center; font-weight: 700;
               background: var(--pc); color: #111; flex: none; }
.player .info { display: flex; flex-direction: column; min-width: 0; flex: 1; }
.player .artist { color: var(--dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.player button.sug { flex: none; margin-left: auto; padding: 4px 10px; }
.player .state { font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: var(--dim); }
.player .state.play { color: var(--p3); }
.player .title { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-weight: 600; }
.notarget{align-self:center;color:#f5b041;font-weight:600;padding:0 12px}
.noplayer { color: var(--dim); }
#filters { grid-column: 2; display: flex; gap: 8px; align-items: center; padding: 8px 12px; flex-wrap: wrap;
           border-bottom: 1px solid var(--line); background: var(--panel); }
#filters input, #filters select { background: var(--panel2); color: var(--text); border: 1px solid var(--line);
           border-radius: 6px; padding: 6px 8px; font: inherit; }
#filters input[type=search] { width: 260px; }
#filters input.bpm { width: 70px; }
#filters label { color: var(--dim); font-size: 12px; display: flex; gap: 6px; align-items: center; }
button { background: var(--panel2); color: var(--text); border: 1px solid var(--line); border-radius: 6px;
         padding: 6px 10px; font: inherit; cursor: pointer; }
button:hover { border-color: var(--dim); }
#count { color: var(--dim); margin-left: auto; font-size: 12px; }
aside { grid-row: 2 / 4; background: var(--panel); border-right: 1px solid var(--line); overflow: auto; padding: 8px 0; }
aside h2 { font-size: 11px; text-transform: uppercase; letter-spacing: .08em; color: var(--dim); margin: 14px 14px 4px; }
.src { padding: 5px 14px; cursor: pointer; display: flex; gap: 6px; white-space: nowrap; overflow: hidden;
       text-overflow: ellipsis; border-left: 3px solid transparent; }
.src:hover { background: var(--panel2); }
.src.sel { background: var(--panel2); border-left-color: var(--accent); }
.src .n { color: var(--dim); margin-left: auto; font-size: 12px; }
.src .tw { width: 12px; color: var(--dim); flex: none; }
main { grid-column: 2; overflow: auto; }
table { width: 100%; border-collapse: collapse; }
thead th { position: sticky; top: 0; background: var(--panel); text-align: left; font-weight: 500; color: var(--dim);
           font-size: 12px; padding: 7px 8px; border-bottom: 1px solid var(--line); cursor: pointer; white-space: nowrap; }
thead th.sorted { color: var(--text); }
tbody td { padding: 5px 8px; border-bottom: 1px solid #1c1f23; white-space: nowrap; overflow: hidden;
           text-overflow: ellipsis; max-width: 230px; }
tbody tr { cursor: default; }
tbody tr:hover { background: #1b1f24; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
td.marks { width: 54px; padding-right: 0; }
.mark { display: inline-grid; place-items: center; width: 18px; height: 18px; border-radius: 4px; font-size: 11px;
        font-weight: 700; color: #111; margin-right: 2px; }
tr.cursor td { background: color-mix(in srgb, var(--pc) 14%, transparent); }
tr.cursor td:first-child { box-shadow: inset 3px 0 0 var(--pc); }
tr.loaded td.title { font-weight: 600; }
#toast { position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%); background: var(--panel2);
         border: 1px solid var(--line); padding: 10px 14px; border-radius: 8px; display: none; gap: 10px; align-items: center; }
#toast.show { display: flex; }
.hint { color: var(--dim); font-size: 12px; padding: 20px; }
#sugbar { display: none; align-items: center; gap: 12px; padding: 8px 12px; border-bottom: 1px solid var(--line);
          background: var(--panel); position: sticky; top: 0; z-index: 3; font-size: 13px; }
#sugbar.on { display: flex; }
#sugSeed b { color: var(--text); }
#sugSeed { color: var(--dim); }
#sugState { color: var(--dim); font-size: 12px; margin-left: auto; }
#sugbar button { background: var(--panel2); color: var(--text); border: 1px solid var(--line); border-radius: 6px;
                 padding: 4px 10px; cursor: pointer; }
td.energy span { display: inline-block; min-width: 22px; text-align: center; border-radius: 4px; font-weight: 700;
                 color: #111; font-size: 12px; }
.en1 { background: #4f7bd9; } .en2 { background: #4fb3c9; } .en3 { background: #8fcf6a; } .en4 { background: #f0b74a; }
.en5 { background: #f0605a; }
#sugEnergy { display: inline-flex; gap: 4px; align-items: center; }
#sugEnergy button.on { border-color: var(--text); background: var(--line); }
td.why { color: var(--dim); font-size: 12px; max-width: 260px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
td.cover { width: 40px; padding: 2px 4px 2px 0; }
td.cover img { width: 30px; height: 30px; border-radius: 3px; object-fit: cover; display: block; background: var(--panel2); }
tbody tr[draggable] { cursor: grab; }
.player img.cover { width: 52px; height: 52px; border-radius: 4px; object-fit: cover; flex: none; background: var(--panel); }
.player.drop { border-color: var(--p3); box-shadow: 0 0 0 2px var(--p3) inset; }
.player.drop.busy { border-color: var(--warn); box-shadow: 0 0 0 2px var(--warn) inset; }
.player .move { display: flex; flex-direction: column; gap: 2px; visibility: hidden; }
.player:hover .move { visibility: visible; }
.player .move button { padding: 0 5px; font-size: 10px; line-height: 14px; }
.dragging .player { border-style: dashed; }
#preview { position: sticky; bottom: 0; background: var(--panel); border-top: 1px solid var(--line); padding: 12px 14px;
           margin-top: 12px; display: none; }
#preview.show { display: block; }
#preview img { width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 6px; background: var(--panel2); }
#preview .t { font-weight: 600; margin-top: 8px; }
#preview .a { color: var(--dim); font-size: 12px; margin-top: 2px; }
</style>
</head>
<body>
<header>
  <h1>sclink <span>PC-Link</span> <a class="np" href="/nowplaying" target="_blank" data-lt="Now playing page (also for OBS)">▶ now playing</a>
    <a class="np" href="/nowplaying?setup=1" target="_blank" data-lt="Choose the now playing options and get the address for OBS">⚙ OBS</a></h1>
  <div id="players"><span class="noplayer" data-l="no player linked">no player linked</span></div>
</header>
<aside><div id="sources"></div>
  <div id="preview"><img id="pvImg" alt=""><div class="t" id="pvTitle"></div><div class="a" id="pvSub"></div></div></aside>
<div id="filters">
  <input type="search" id="q" data-lp="Search title, artist, album…" autocomplete="off">
  <select id="genre"><option value="">All genres</option></select>
  <label>BPM <input class="bpm" id="bpmMin" type="number" min="0" data-lp="from"> –
    <input class="bpm" id="bpmMax" type="number" min="0" data-lp="to"></label>
  <select id="key"><option value="">All keys</option></select>
  <select id="energy" data-lt="Energy: 1 calm … 5 peak time"><option value="">Any energy</option>
    <option value="1">⚡1</option><option value="2">⚡2</option><option value="3">⚡3</option><option value="4">⚡4</option>
    <option value="5">⚡5</option><option value="-2">⚡1–2</option><option value="+4">⚡4–5</option></select>
  <button id="reset" data-l="Clear">Clear</button>
  <button id="reloadLib" data-lt="Re-read the Mixxx database">↻ Mixxx</button>
  <span id="count"></span>
</div>
<main><div id="sugbar"><span id="sugSeed"></span>
  <span id="sugEnergy" data-lt="Energy of the suggestions"><span data-l="Energy">Energy</span>
    <button data-mode="down" data-lt="Calmer: a step down">↓</button><button data-mode="same" data-lt="Same energy">=</button>
    <button data-mode="up" data-lt="Lift: a step up">↑</button></span>
  <span id="sugState"></span>
</div><table>
  <thead><tr id="head"></tr></thead>
  <tbody id="rows"></tbody>
</table><div id="hint" class="hint"></div></main>
<div id="toast"><span id="toastMsg"></span><button id="toastBtn" style="display:none"></button></div>
<script>
/*I18N*/
const COLORS = ["--p1", "--p2", "--p3", "--p4"];
const pcolor = n => `var(${COLORS[(n - 1) % 4]})`;
const COLS = [
  {k: "marks", t: "", cls: "marks", nosort: true}, {k: "cover", t: "", cls: "cover", nosort: true},
  {k: "title", t: L("Title"), cls: "title"}, {k: "artist", t: L("Artist")}, {k: "album", t: "Album"},
  {k: "genre", t: L("Genre")}, {k: "bpm", t: "BPM", cls: "num"}, {k: "key", t: "Key"},
  {k: "energy", t: "⚡", cls: "num energy"}, {k: "year", t: L("Year"), cls: "num"},
  {k: "duration", t: L("Time"), cls: "num"}, {k: "played", t: L("Played"), cls: "num"},
  {k: "why", t: L("Why"), cls: "why", suggest: true},
];
const cols = () => COLS.filter(c => !c.suggest || src.kind === "suggest");
let SUG = {seed: null, items: [], lastfm: "idle"}, sugTimer = null, sugPath = "", byPath = new Map();
let LIB = null, byId = new Map(), view = [], players = [];
// one list for all the linked decks, with one cursor (the server keeps the decks' cursors together)
const decks = () => players.filter(p => p.linked);
let src = {kind: "all", id: null, name: L("All tracks")};
let sort = JSON.parse(localStorage.sort || '{"k": null, "dir": 1}');
let openDirs = new Set(JSON.parse(localStorage.openDirs || "[]"));
const $ = id => document.getElementById(id);
const coverUrl = p => "/api/cover?path=" + encodeURIComponent(p);
let order = JSON.parse(localStorage.order || "[]");  // player numbers, left to right
const fmtDur = s => s ? `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}` : "";
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"},
                                                       body: JSON.stringify(body)});
  return r.json();
}

function toast(msg, btn, fn) {
  $("toastMsg").textContent = msg;
  const b = $("toastBtn");
  b.style.display = btn ? "" : "none"; b.textContent = btn || ""; b.onclick = () => { hideToast(); fn(); };
  $("toast").classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(hideToast, btn ? 6000 : 2500);
}
function hideToast() { $("toast").classList.remove("show"); }

// ---- sources ------------------------------------------------------------
function folderTree() {
  const root = {name: "", path: "", dirs: new Map(), count: 0};
  for (const t of LIB.tracks) {
    const r = LIB.roots.find(r => t.path.startsWith(r + "/"));
    if (!r) continue;
    const parts = t.path.slice(r.length + 1).split("/"); parts.pop();
    let node = root; node.count++;
    let p = r;
    const rootName = r.split("/").pop();
    if (!node.dirs.has(r)) node.dirs.set(r, {name: rootName, path: r, dirs: new Map(), count: 0});
    node = node.dirs.get(r); node.count++;
    for (const part of parts) {
      p += "/" + part;
      if (!node.dirs.has(p)) node.dirs.set(p, {name: part, path: p, dirs: new Map(), count: 0});
      node = node.dirs.get(p); node.count++;
    }
  }
  return root;
}

function renderSources() {
  const el = $("sources");
  const item = (kind, id, name, n, extra = "") =>
    `<div class="src${src.kind === kind && src.id === id ? " sel" : ""}" data-kind="${kind}" data-id="${esc(id)}"
          data-name="${esc(name)}">${extra}<span>${esc(name)}</span><span class="n">${n}</span></div>`;
  let h = `<h2>${L("Library")}</h2>` + item("all", null, L("All tracks"), LIB.tracks.length)
        + item("suggest", null, L("Suggested"), SUG.items.length, "✦ ");
  h += `<h2>Playlist</h2>` + (LIB.playlists.map(p => item("playlist", p.id, p.name, p.tracks.length)).join("") ||
       `<div class="hint">${L("none")}</div>`);
  h += `<h2>Crate</h2>` + (LIB.crates.map(c => item("crate", c.id, c.name, c.tracks.length)).join("") ||
       `<div class="hint">${L("none")}</div>`);
  h += `<h2>${L("Folders")}</h2>`;
  const walk = (node, depth) => {
    for (const d of [...node.dirs.values()].sort((a, b) => a.name.localeCompare(b.name))) {
      const open = openDirs.has(d.path), has = d.dirs.size > 0;
      const tw = `<span class="tw" data-toggle="${esc(d.path)}" style="margin-left:${depth * 12}px">${has ? (open ? "▾" : "▸") : ""}</span>`;
      h += item("folder", d.path, d.name, d.count, tw);
      if (open) walk(d, depth + 1);
    }
  };
  walk(folderTree(), 0);
  el.innerHTML = h;
}

$("sources").addEventListener("click", e => {
  const tg = e.target.closest("[data-toggle]");
  if (tg && tg.textContent) {
    const p = tg.dataset.toggle;
    openDirs.has(p) ? openDirs.delete(p) : openDirs.add(p);
    localStorage.openDirs = JSON.stringify([...openDirs]);
    renderSources(); return;
  }
  const s = e.target.closest(".src");
  if (!s) return;
  src = {kind: s.dataset.kind, id: ["all", "suggest"].includes(s.dataset.kind) ? null :
         (s.dataset.kind === "folder" ? s.dataset.id : Number(s.dataset.id)), name: s.dataset.name};
  renderSources(); refresh(true);
});

function sourceTracks() {
  if (src.kind === "suggest")
    return SUG.items.map(it => { const t = byPath.get(it.path); return t && {...t, why: it.why.join(" · ")}; });
  if (src.kind === "playlist") return (LIB.playlists.find(p => p.id === src.id)?.tracks || []).map(i => byId.get(i));
  if (src.kind === "crate") return (LIB.crates.find(c => c.id === src.id)?.tracks || []).map(i => byId.get(i));
  if (src.kind === "folder") return LIB.tracks.filter(t => t.path.startsWith(src.id + "/"));
  return LIB.tracks;
}

// ---- filters ------------------------------------------------------------
function fillSelect(sel, values, label) {
  const cur = sel.value;
  sel.innerHTML = `<option value="">${label}</option>` +
    values.map(([v, n]) => `<option value="${esc(v)}">${esc(v)} (${n})</option>`).join("");
  sel.value = values.some(([v]) => v === cur) ? cur : "";
}
function counts(list, k) {
  const m = new Map();
  for (const t of list) if (t[k]) m.set(t[k], (m.get(t[k]) || 0) + 1);
  return [...m].sort((a, b) => String(a[0]).localeCompare(String(b[0])));
}

function applyFilters(list) {
  const q = $("q").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const g = $("genre").value, k = $("key").value, ev = $("energy").value;
  const en = t => !ev || (ev === "-2" ? t.energy && t.energy <= 2 : ev === "+4" ? t.energy >= 4 : t.energy === Number(ev));
  const lo = Number($("bpmMin").value) || 0, hi = Number($("bpmMax").value) || 0;
  return list.filter(t => t && en(t) && (!g || t.genre === g) && (!k || t.key === k) && (!lo || t.bpm >= lo) && (!hi || t.bpm <= hi)
    && q.every(w => (t.title + " " + t.artist + " " + t.album + " " + (t.label || "")).toLowerCase().includes(w)));
}

function sorted(list) {
  if (!sort.k) return list;
  const k = sort.k, d = sort.dir;
  return [...list].sort((a, b) => {
    const x = a[k], y = b[k];
    return (typeof x === "number" ? x - y : String(x).localeCompare(String(y), "it", {sensitivity: "base"})) * d;
  });
}

let pushTimer = null, lastPushed = "";
function refresh(push) {
  const base = sourceTracks().filter(Boolean);
  fillSelect($("genre"), counts(base, "genre"), L("All genres"));
  fillSelect($("key"), counts(base, "key"), L("All keys"));
  view = sorted(applyFilters(base));
  $("count").textContent = L("{n} tracks", {n: view.length});
  renderHead(); renderRows(); renderSugbar();
  // suggestions go to the decks too, once complete (not at every partial answer while they are being fetched)
  if (push && !(src.kind === "suggest" && SUG.lastfm === "fetching")) schedulePush();
}

function viewName() {
  const f = [];
  if ($("genre").value) f.push($("genre").value);
  if ($("bpmMin").value || $("bpmMax").value) f.push(`${$("bpmMin").value || ""}-${$("bpmMax").value || ""} BPM`);
  if ($("key").value) f.push($("key").value);
  if ($("energy").value) f.push("⚡" + $("energy").selectedOptions[0].textContent.slice(1));
  if ($("q").value.trim()) f.push(`"${$("q").value.trim()}"`);
  return src.name + (f.length ? " · " + f.join(" · ") : "");
}

function schedulePush() {
  clearTimeout(pushTimer);
  pushTimer = setTimeout(pushView, 250);
}
async function pushView() {
  const tg = decks().map(p => p.player);
  if (!tg.length) return;
  const paths = view.map(t => t.path), key = tg.join(",") + "|" + viewName() + "|" + paths.join("\n");
  if (key === lastPushed) return;
  lastPushed = key;
  await api("/api/view", {players: tg, name: viewName(), paths});
  pollPlayers();
}

for (const id of ["q", "genre", "key", "energy", "bpmMin", "bpmMax"])
  $(id).addEventListener("input", () => refresh(true));
$("reset").onclick = () => { for (const id of ["q", "genre", "key", "energy", "bpmMin", "bpmMax"]) $(id).value = ""; refresh(true); };
$("reloadLib").onclick = async () => { await api("/api/reload-library", {}); await loadLibrary(); toast(L("Mixxx library re-read")); };

// ---- table --------------------------------------------------------------
function renderHead() {
  $("head").innerHTML = cols().map(c => `<th class="${c.cls || ""}${sort.k === c.k ? " sorted" : ""}" data-k="${c.k}">${c.t}${
    sort.k === c.k ? (sort.dir > 0 ? " ▲" : " ▼") : ""}</th>`).join("");
}
$("head").addEventListener("click", e => {
  const th = e.target.closest("th"); if (!th) return;
  const c = COLS.find(c => c.k === th.dataset.k); if (c.nosort) return;
  if (sort.k === c.k) { sort.dir > 0 ? sort.dir = -1 : (sort = {k: null, dir: 1}); } else sort = {k: c.k, dir: 1};
  localStorage.sort = JSON.stringify(sort); refresh(true);
});

function playerOnView(p) {
  // the player shows our list if it is pinned to a list with the same name and length
  return p.browser && p.browser.pinned && p.browser.source === viewName() && p.browser.count === view.length;
}

function renderRows() {
  const cur = new Map(), loaded = new Map();
  for (const p of players) {
    if (playerOnView(p)) cur.set(p.browser.index, [...(cur.get(p.browser.index) || []), p.player]);
    if (p.loaded) loaded.set(p.loaded, [...(loaded.get(p.loaded) || []), p.player]);
  }
  const LIMIT = 3000;
  const rows = view.slice(0, LIMIT).map((t, i) => {
    const c = cur.get(i), l = loaded.get(t.path);
    const marks = (c || []).map(n => `<span class="mark" style="background:${pcolor(n)}" title="${L("player {n} selection", {n})}">${n}</span>`).join("")
      + (l ? `<span title="${L("loaded on player {n}", {n: l.join(", ")})}">▶</span>` : "");
    const style = c ? ` style="--pc:${pcolor(c[0])}"` : "";
    return `<tr data-i="${i}" draggable="true" class="${c ? "cursor" : ""}${l ? " loaded" : ""}"${style}>` + cols().map(col => {
      if (col.k === "cover") return `<td class="cover"><img loading="lazy" src="${coverUrl(t.path)}" alt=""></td>`;
      let v = col.k === "marks" ? marks : col.k === "duration" ? fmtDur(t.duration) : col.k === "bpm" ? (t.bpm || "")
            : col.k === "played" ? (t.played || "")
            : col.k === "energy" ? (t.energy ? `<span class="en${t.energy}">${t.energy}</span>` : "") : esc(t[col.k]);
      return `<td class="${col.cls || ""}" title="${col.k === "marks" ? "" : esc(t[col.k])}">${v}</td>`;
    }).join("") + "</tr>";
  });
  $("rows").innerHTML = rows.join("");
  $("hint").textContent = view.length > LIMIT ? L("Showing the first {a} of {b}: filter to narrow down (the player gets them all).", {a: LIMIT, b: view.length})
    : (!view.length ? L("No tracks.") : "");
}

$("rows").addEventListener("click", e => {
  const tr = e.target.closest("tr"); if (!tr) return;
  const i = Number(tr.dataset.i);
  const p = decks().find(playerOnView);  // the server moves the other decks on this list too
  if (p) api("/api/cursor", {player: p.player, index: i});
  setTimeout(pollPlayers, 100);
});
function preview(t) {
  if (!t) return;
  $("preview").classList.add("show");
  const u = coverUrl(t.path);
  if ($("pvImg").dataset.src !== u) { $("pvImg").src = u; $("pvImg").dataset.src = u; }
  $("pvTitle").textContent = t.title;
  $("pvSub").textContent = [t.artist, t.album, t.label, t.year, t.bpm ? t.bpm + " BPM" : "", t.key].filter(Boolean).join(" · ");
}
$("rows").addEventListener("mouseover", e => {
  const tr = e.target.closest("tr"); if (tr) preview(view[Number(tr.dataset.i)]);
});
$("rows").addEventListener("mouseleave", () => {
  const p = decks().find(playerOnView);
  if (p) preview(view[p.browser.index]);
});
let dragTrack = null;
$("rows").addEventListener("dragstart", e => {
  const tr = e.target.closest("tr"); if (!tr) return;
  dragTrack = view[Number(tr.dataset.i)];
  e.dataTransfer.setData("text/plain", dragTrack.title);
  e.dataTransfer.effectAllowed = "copy";
  const img = tr.querySelector("td.cover img");
  if (img) e.dataTransfer.setDragImage(img, 15, 15);
  document.body.classList.add("dragging");
});
document.addEventListener("dragend", () => {
  dragTrack = null; document.body.classList.remove("dragging");
  document.querySelectorAll(".player.drop").forEach(el => el.classList.remove("drop", "busy"));
});

async function loadOn(p, t) {
  const r = await api("/api/load", {player: p.player, path: t.path});
  if (r.ok) toast(L("\"{t}\" → player {n}", {t: t.title, n: p.player}));
  else if (r.playing) toast(L("Player {n} is playing", {n: p.player}), L("Load anyway"), async () => {
    await api("/api/load", {player: p.player, path: t.path, force: true}); toast(L("\"{t}\" → player {n}", {t: t.title, n: p.player})); });
  else toast(r.error || L("error"));
  setTimeout(pollPlayers, 300);
}

$("rows").addEventListener("dblclick", async e => {
  const tr = e.target.closest("tr"); if (!tr) return;
  const t = view[Number(tr.dataset.i)];
  // the free deck: not playing, leftmost first
  const pos = n => { const i = order.indexOf(n); return i < 0 ? 100 + n : i; };
  const free = decks().filter(p => p.state_name !== "play").sort((a, b) => pos(a.player) - pos(b.player));
  if (!players.length) return toast(L("no player linked"));
  if (!free.length) return toast(L("All decks are playing: drag the track onto one to load it there"));
  await loadOn(free[0], t);
});

// ---- players ------------------------------------------------------------
function renderPlayers() {
  const el = $("players");
  if (!players.length) { el.innerHTML = `<span class="noplayer">${L("no player linked")}</span>`; return; }
  const pos = n => { const i = order.indexOf(n); return i < 0 ? 100 + n : i; };
  const list = [...players].sort((a, b) => pos(a.player) - pos(b.player));
  el.innerHTML = list.map(p => {
    const b = p.browser, mine = playerOnView(p);
    const where = b && !mine && b.source ? `${b.pinned ? L("PC list") : L("on the player")}: ${b.source}` : "";
    const t = p.track || {};
    return `<div class="player${mine ? " target" : ""}" data-p="${p.player}" style="--pc:${pcolor(p.player)}"
              title="${L("Drop a track here to load it · click: bring this deck back to the list chosen here")}">
      <div class="move"><button data-move="-1" title="${L("Move left")}">◀</button>
        <button data-move="1" title="${L("Move right")}">▶</button></div>
      <div class="num">${p.player}</div>
      <img class="cover" src="${p.loaded ? coverUrl(p.loaded) : "data:,"}" alt="" ${p.loaded ? "" : 'style="visibility:hidden"'}>
      <div class="info"><span class="state ${p.state_name}">${L(p.state_name)}${p.linked ? "" : " · " + L("unlinked")}</span>
        <span class="title">${esc(t.title || p.title || "—")}</span>
        <span class="artist">${esc([t.artist, t.bpm && Math.round(t.bpm) + " BPM", t.key].filter(Boolean).join(" · "))}</span>
        ${where ? `<span class="state">${esc(where)}</span>` : ""}</div>
      ${p.loaded ? `<button class="sug" data-sug="${p.player}" title="${L("Suggest tracks to play after this one")}">✦ ${L("Suggest")}</button>` : ""}</div>`;
  }).join("");
}
function movePlayer(n, d) {
  const cur = [...document.querySelectorAll("#players .player")].map(el => Number(el.dataset.p));
  const i = cur.indexOf(n), j = i + d;
  if (i < 0 || j < 0 || j >= cur.length) return;
  [cur[i], cur[j]] = [cur[j], cur[i]];
  order = [...cur, ...order.filter(x => !cur.includes(x))];
  localStorage.order = JSON.stringify(order);
  renderPlayers();
}
$("players").addEventListener("dragover", e => {
  const el = e.target.closest(".player"); if (!el || !dragTrack) return;
  e.preventDefault(); e.dataTransfer.dropEffect = "copy";
  const p = players.find(p => p.player === Number(el.dataset.p));
  el.classList.add("drop"); el.classList.toggle("busy", p && p.state === 1);
});
$("players").addEventListener("dragleave", e => {
  const el = e.target.closest(".player");
  if (el && !el.contains(e.relatedTarget)) el.classList.remove("drop", "busy");
});
$("players").addEventListener("drop", e => {
  const el = e.target.closest(".player"); if (!el || !dragTrack) return;
  e.preventDefault(); el.classList.remove("drop", "busy");
  const p = players.find(p => p.player === Number(el.dataset.p));
  if (p) loadOn(p, dragTrack);
});
$("players").addEventListener("click", e => {
  const sg = e.target.closest("[data-sug]");
  if (sg) { const p = players.find(p => p.player === Number(sg.dataset.sug)); if (p?.loaded) askSuggest(p.loaded); return; }
  const mv = e.target.closest("[data-move]");
  if (mv) { movePlayer(Number(mv.closest(".player").dataset.p), Number(mv.dataset.move)); return; }
  const el = e.target.closest(".player"); if (!el) return;
  lastPushed = ""; pushView();  // a deck that went to its own menu gets the list again
});

let lastPlayers = "", lastCursor = "", lastDecks = "";
async function pollPlayers() {
  try { players = await api("/api/players"); } catch { players = []; }
  if (decks().map(p => p.player).join() !== lastDecks) { lastDecks = decks().map(p => p.player).join(); schedulePush(); }
  const s = JSON.stringify(players);
  if (s !== lastPlayers) {
    lastPlayers = s; renderPlayers(); renderRows();
    const p = decks().find(playerOnView);
    // follow the cursor only when it moves (knob, click), so the table can be scrolled freely
    const cursor = p ? `${p.browser.source}|${p.browser.index}` : "";
    if (p && cursor !== lastCursor) {
      document.querySelector(`tr[data-i="${p.browser.index}"]`)?.scrollIntoView({block: "nearest"});
      if (!$("rows").matches(":hover")) preview(view[p.browser.index]);
    }
    lastCursor = cursor;
  }
}

// ---- suggestions -------------------------------------------------------
// on request only (✦ on a deck), so the list stays put while you explore it
function askSuggest(path) {
  sugPath = path; SUG = {seed: null, items: [], lastfm: "fetching"};
  src = {kind: "suggest", id: null, name: L("Suggested")};
  renderSources(); refresh(false); loadSuggest();
}
async function loadSuggest() {
  clearTimeout(sugTimer);
  if (!sugPath) return;
  const asked = sugPath;
  let r; try { r = await api(`/api/suggest?n=30&energy=${sugMode}&path=` + encodeURIComponent(asked)); } catch { return; }
  if (asked !== sugPath) return;  // a newer request
  SUG = r;
  const n = document.querySelector('.src[data-kind="suggest"] .n');
  if (n) n.textContent = SUG.items.length;
  if (src.kind === "suggest") refresh(SUG.lastfm !== "fetching"); else renderSugbar();
  if (SUG.lastfm === "fetching") sugTimer = setTimeout(loadSuggest, 1500);
}
let sugMode = ["down", "same", "up"].includes(localStorage.sugMode) ? localStorage.sugMode : "same";
$("sugEnergy").addEventListener("click", e => {
  const b = e.target.closest("[data-mode]"); if (!b) return;
  sugMode = localStorage.sugMode = b.dataset.mode; renderSugbar();
  if (sugPath) loadSuggest();
});
function renderSugbar() {
  $("sugbar").classList.toggle("on", src.kind === "suggest");
  for (const b of document.querySelectorAll("#sugEnergy [data-mode]")) b.classList.toggle("on", b.dataset.mode === sugMode);
  const s = SUG.seed;
  $("sugSeed").innerHTML = s ? `${L("For")}: <b>${esc(s.title)}</b> — ${esc(s.artist)}${s.bpm ? " · " + s.bpm + " BPM" : ""}${s.key ? " · " + esc(s.key) : ""}${s.energy ? " · ⚡" + s.energy : ""}`
                             : (SUG.lastfm === "fetching" ? "" : L("Press ✦ Suggest on a deck to get tracks to play after its track"));
  const src_ = SUG.source || "ListenBrainz";
  $("sugState").textContent = {fetching: L("asking {s}…", {s: src_}), offline: L("{s} unreachable: cache and library only", {s: src_}),
    ok: "", idle: ""}[SUG.lastfm] || "";
}

async function loadLibrary() {
  LIB = await api("/api/library");
  byId = new Map(LIB.tracks.map(t => [t.id, t]));
  byPath = new Map(LIB.tracks.map(t => [t.path, t]));
  LIB.tracks.sort((a, b) => (a.artist + a.title).localeCompare(b.artist + b.title, "it", {sensitivity: "base"}));
  renderSources(); refresh(false);
}

loadLibrary().then(pollPlayers);
setInterval(pollPlayers, 700);
</script>
</body>
</html>
"""

NOWPLAYING = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Now playing · PC-Link</title>
<style>
/* Parameters (query string):
     layout=duo      both players side by side (default)
     layout=live     lower third with the track on air only
     layout=strip    compact bar with both players
     bg=transparent  for OBS browser sources (default: dark)
     players=1,2     which players, in this order (default: the order chosen in the main page)
     scale=1.25      zoom
     meta=0          hide BPM / key / genre;  time=0  hide the play time                                     */
:root {
  --p1: #4fa3ff; --p2: #ff6b8a; --p3: #6ad48a; --p4: #c58cff; --onair: #ff3b3b;
  --text: #f4f5f7; --dim: rgba(244, 245, 247, .62); --card: rgba(16, 18, 22, .78);
  font-family: "Inter", system-ui, -apple-system, "Segoe UI", sans-serif;
}
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; }
body { background: #0c0d10; color: var(--text); overflow: hidden; zoom: var(--scale, 1); }
body.transparent { background: transparent; }
.empty { position: fixed; inset: 0; display: grid; place-items: center; color: var(--dim); font-size: 18px; }
body.transparent .empty { display: none; }

/* ---------- card (duo) ---------- */
#stage { height: 100%; display: flex; gap: 2.2vw; padding: 3vw; align-items: center; justify-content: center; }
.card { position: relative; flex: 1 1 0; max-width: 820px; min-width: 0; border-radius: 22px; overflow: hidden;
        background: var(--card); box-shadow: 0 18px 50px rgba(0, 0, 0, .45);
        display: grid; grid-template-columns: minmax(120px, 36%) 1fr; gap: 26px; padding: 24px;
        transition: opacity .6s, filter .6s, transform .6s; border: 1px solid rgba(255, 255, 255, .07); }
.card .bgart { position: absolute; inset: -40px; background-size: cover; background-position: center;
               filter: blur(38px) saturate(1.4) brightness(.45); opacity: .9; z-index: 0; transition: background-image .8s; }
.card > :not(.bgart) { position: relative; z-index: 1; }
.card.idle { opacity: .5; filter: saturate(.3); transform: scale(.97); }
.cover { width: 100%; aspect-ratio: 1; border-radius: 14px; object-fit: cover; background: #22262b;
         box-shadow: 0 10px 30px rgba(0, 0, 0, .5); }
.info { display: flex; flex-direction: column; justify-content: center; min-width: 0; gap: 8px; }
.top { display: flex; align-items: center; gap: 10px; }
.deck { width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center; font-weight: 800;
        background: var(--pc); color: #0c0d10; font-size: 15px; }
.pill { font-size: 12px; font-weight: 700; letter-spacing: .14em; padding: 4px 10px; border-radius: 99px;
        background: rgba(255, 255, 255, .12); color: var(--dim); text-transform: uppercase; }
.pill.play { background: var(--onair); color: #fff; }
.pill.play::before { content: ""; display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: #fff;
                     margin-right: 7px; vertical-align: 1px; animation: pulse 1.4s infinite; }
@keyframes pulse { 50% { opacity: .25; } }
.time { margin-left: auto; font-variant-numeric: tabular-nums; color: var(--dim); font-size: 14px; }
.title { font-size: clamp(20px, 2.6vw, 40px); font-weight: 800; line-height: 1.08; letter-spacing: -.01em;
         display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.artist { font-size: clamp(15px, 1.6vw, 24px); font-weight: 500; color: var(--text); opacity: .9;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.album { font-size: clamp(12px, 1.1vw, 16px); color: var(--dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.meta { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 4px; }
.chip { font-size: 13px; font-weight: 600; padding: 3px 10px; border-radius: 8px; background: rgba(255, 255, 255, .1);
        font-variant-numeric: tabular-nums; }
.chip.bpm { box-shadow: inset 0 0 0 1px var(--pc); }
.nometa .meta, .notime .time { display: none; }
.swap { animation: swap .7s cubic-bezier(.2, .8, .2, 1); }
@keyframes swap { from { opacity: 0; transform: translateY(14px); } }

/* ---------- live: lower third with the track on air ---------- */
body.live #stage { align-items: flex-end; justify-content: flex-start; padding: 0 0 5vh 4vw; }
body.live .card { flex: 0 1 auto; max-width: 900px; grid-template-columns: 110px 1fr; gap: 20px; padding: 16px 28px 16px 16px;
                  border-radius: 16px; border-left: 5px solid var(--pc); }
body.live .card.hidden { display: none; }
body.live .card.idle { opacity: 1; filter: none; transform: none; }
body.live .title { font-size: 30px; -webkit-line-clamp: 1; }
body.live .artist { font-size: 20px; }
body.live .album, body.live .meta { display: none; }
body.live .label { font-size: 11px; font-weight: 800; letter-spacing: .22em; color: var(--pc); text-transform: uppercase; }
body.live .top { display: none; }
body:not(.live) .label { display: none; }
body.live .card.swap { animation: slidein .8s cubic-bezier(.2, .8, .2, 1); }
@keyframes slidein { from { opacity: 0; transform: translateX(-40px); } }

/* ---------- strip: compact bar with both players ---------- */
body.strip #stage { align-items: flex-end; padding: 0 2vw 3vh; gap: 14px; }
body.strip .card { grid-template-columns: 64px 1fr; gap: 14px; padding: 10px 16px 10px 10px; border-radius: 12px; max-width: 640px; }
body.strip .cover { border-radius: 8px; }
body.strip .title { font-size: 19px; -webkit-line-clamp: 1; }
body.strip .artist { font-size: 14px; }
body.strip .album, body.strip .meta { display: none; }
body.strip .info { gap: 3px; }
body.strip .deck { width: 20px; height: 20px; font-size: 11px; }
body.strip .pill { font-size: 10px; padding: 2px 7px; }
</style>
</head>
<body>
<div id="stage"></div>
<div class="empty" id="empty" data-l="Waiting for players…">Waiting for players…</div>
<script>
/*I18N*/
const Q = new URLSearchParams(location.search);
const layout = ["duo", "live", "strip"].includes(Q.get("layout")) ? Q.get("layout") : "duo";
document.body.classList.add(layout);
if (Q.get("bg") === "transparent" || Q.has("obs")) document.body.classList.add("transparent");
if (Q.get("meta") === "0") document.body.classList.add("nometa");
if (Q.get("time") === "0") document.body.classList.add("notime");
if (Q.get("scale")) document.body.style.setProperty("--scale", Q.get("scale"));
const only = Q.get("players") ? Q.get("players").split(",").map(Number) : null;
const COLORS = ["--p1", "--p2", "--p3", "--p4"];
const STATE = {play: "on air", pause: L("pause"), cue: "cue", stop: "stop"};
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const mmss = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const cover = p => "/api/cover?path=" + encodeURIComponent(p);
const cards = new Map();  // player -> {el, path}
let lastOnAir = null;

function order(list) {
  if (only) return only.map(n => list.find(p => p.player === n)).filter(Boolean);
  const o = JSON.parse(localStorage.order || "[]"), pos = n => { const i = o.indexOf(n); return i < 0 ? 100 + n : i; };
  return [...list].sort((a, b) => pos(a.player) - pos(b.player));
}

function card(n) {
  let c = cards.get(n);
  if (c) return c;
  const el = document.createElement("div");
  el.className = "card";
  el.style.setProperty("--pc", `var(${COLORS[(n - 1) % 4]})`);
  el.innerHTML = `<div class="bgart"></div><img class="cover" alt="">
    <div class="info"><div class="label">Now playing</div>
      <div class="top"><span class="deck">${n}</span><span class="pill"></span><span class="time"></span></div>
      <div class="title"></div><div class="artist"></div><div class="album"></div><div class="meta"></div></div>`;
  c = {el, path: undefined};
  cards.set(n, c);
  return c;
}

function update(c, p, idle, hidden) {
  const el = c.el, t = p.track || {title: p.title || "—"};
  if (c.path !== p.loaded) {
    c.path = p.loaded;
    const src = p.loaded ? cover(p.loaded) : "";
    el.querySelector(".cover").src = src || "data:,";
    el.querySelector(".cover").style.visibility = src ? "" : "hidden";
    el.querySelector(".bgart").style.backgroundImage = src ? `url("${src}")` : "none";
    el.querySelector(".title").textContent = t.title || "—";
    el.querySelector(".artist").textContent = t.artist || "";
    el.querySelector(".album").textContent = [t.album, t.year].filter(Boolean).join(" · ");
    el.querySelector(".meta").innerHTML = [
      t.bpm ? `<span class="chip bpm">${Math.round(t.bpm)} BPM</span>` : "",
      t.key ? `<span class="chip">${esc(t.key)}</span>` : "",
      t.genre ? `<span class="chip">${esc(t.genre)}</span>` : ""].join("");
    el.classList.remove("swap"); void el.offsetWidth; el.classList.add("swap");
  }
  const pill = el.querySelector(".pill");
  pill.className = "pill " + p.state_name;
  pill.textContent = (STATE[p.state_name] || p.state_name) + (p.linked ? "" : " · offline");
  const dur = p.track && p.track.duration;
  el.querySelector(".time").textContent = p.loaded && p.played ? mmss(p.played) + (dur ? " / " + mmss(dur) : "") : (dur ? mmss(dur) : "");
  el.classList.toggle("idle", idle);
  el.classList.toggle("hidden", hidden);
}

async function poll() {
  let list;
  try { list = await (await fetch("/api/players")).json(); } catch { return; }
  list = order(list);
  document.getElementById("empty").style.display = list.length ? "none" : "";
  const playing = list.filter(p => p.state_name === "play" && p.loaded);
  // on air = the deck that most recently started playing (the incoming track in a mix)
  const onAir = playing.sort((a, b) => b.started - a.started)[0];
  if (onAir) lastOnAir = onAir.player;
  const stage = document.getElementById("stage");
  list.forEach((p, i) => {
    const c = card(p.player);
    if (stage.children[i] !== c.el) stage.insertBefore(c.el, stage.children[i] || null);
    const live = layout === "live";
    update(c, p, playing.length > 0 && p.state_name !== "play",
           live ? p.player !== lastOnAir || !p.loaded : !p.loaded && layout !== "duo");
  });
  for (const [n, c] of cards) if (!list.some(p => p.player === n)) { c.el.remove(); cards.delete(n); }
}
poll();
setInterval(poll, 1000);
</script>
</body>
</html>
"""

NPSETUP = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Now playing setup · PC-Link</title>
<style>
:root { --bg: #14161a; --panel: #1c1f24; --panel2: #23272d; --line: #2e333a; --text: #e8eaed; --dim: #8b929b;
        --acc: #4fa3ff; font-family: "Inter", system-ui, -apple-system, "Segoe UI", sans-serif; font-size: 14px; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); display: grid; grid-template-columns: 340px 1fr;
       min-height: 100vh; }
aside { background: var(--panel); border-right: 1px solid var(--line); padding: 18px; overflow: auto; }
h1 { font-size: 16px; margin: 0 0 16px; } h1 span { color: var(--dim); font-weight: 400; }
fieldset { border: 0; padding: 0; margin: 0 0 18px; }
legend { font-size: 11px; text-transform: uppercase; letter-spacing: .08em; color: var(--dim); margin-bottom: 8px; }
.opt { display: flex; gap: 10px; align-items: flex-start; padding: 8px 10px; border: 1px solid var(--line);
       border-radius: 8px; margin-bottom: 6px; cursor: pointer; background: var(--panel2); }
.opt:has(input:checked) { border-color: var(--acc); box-shadow: 0 0 0 1px var(--acc) inset; }
.opt small { display: block; color: var(--dim); margin-top: 2px; }
.row { display: flex; gap: 8px; align-items: center; margin-bottom: 6px; }
.row label { display: flex; gap: 6px; align-items: center; cursor: pointer; }
input[type=range] { flex: 1; }
select, input[type=text], button { background: var(--panel2); color: var(--text); border: 1px solid var(--line);
  border-radius: 6px; padding: 6px 8px; font: inherit; }
button { cursor: pointer; } button:hover { border-color: var(--dim); }
.deck { display: flex; align-items: center; gap: 6px; padding: 4px 8px; border: 1px solid var(--line); border-radius: 6px;
        background: var(--panel2); }
.deck button { padding: 0 6px; font-size: 11px; }
.hint { color: var(--dim); font-size: 12px; line-height: 1.45; }
main { display: flex; flex-direction: column; padding: 18px; gap: 14px; min-width: 0; }
.url { display: flex; gap: 8px; } .url input { flex: 1; font-family: ui-monospace, monospace; font-size: 13px; }
#box { position: relative; width: 100%; aspect-ratio: 16 / 9; border-radius: 8px; overflow: hidden; border: 1px solid var(--line);
       background: #0c0d10; }
#box.checker { background: repeating-conic-gradient(#2a2d33 0 25%, #1f2227 0 50%) 0 0 / 24px 24px; }
#box iframe { position: absolute; left: 0; top: 0; border: 0; transform-origin: 0 0; background: transparent; }
.obs { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 10px 14px; }
.obs b { color: var(--text); }
.toast { position: fixed; bottom: 18px; right: 18px; background: var(--acc); color: #111; padding: 8px 14px;
         border-radius: 8px; font-weight: 600; opacity: 0; transition: opacity .2s; }
.toast.on { opacity: 1; }
</style>
</head>
<body>
<aside>
  <h1>Now playing <span data-l="setup">setup</span></h1>
  <fieldset><legend data-l="Layout">Layout</legend>
    <label class="opt"><input type="radio" name="layout" value="duo" checked><div><span data-l="Both decks">Both decks</span>
      <small data-l="Cards side by side, for a full-screen scene">Cards side by side, for a full-screen scene</small></div></label>
    <label class="opt"><input type="radio" name="layout" value="live"><div><span data-l="On air">On air</span>
      <small data-l="Lower third with the track playing now only">Lower third with the track playing now only</small></div></label>
    <label class="opt"><input type="radio" name="layout" value="strip"><div><span data-l="Strip">Strip</span>
      <small data-l="Compact bar with both decks, over the camera">Compact bar with both decks, over the camera</small></div></label>
  </fieldset>
  <fieldset><legend data-l="Background">Background</legend>
    <div class="row"><label><input type="radio" name="bg" value="transparent" checked> <span data-l="Transparent (OBS)">Transparent (OBS)</span></label>
      <label><input type="radio" name="bg" value=""> <span data-l="Dark">Dark</span></label></div>
  </fieldset>
  <fieldset><legend data-l="Decks">Decks</legend>
    <div id="decks" class="row" style="flex-wrap:wrap"></div>
    <div class="hint" data-l="Untick a deck to hide it; ◀ ▶ change the order. All unticked or none linked: every deck, in the order of the main page.">Untick a deck to hide it; ◀ ▶ change the order.</div>
  </fieldset>
  <fieldset><legend data-l="Show">Show</legend>
    <div class="row"><label><input type="checkbox" id="meta" checked> <span data-l="BPM, key, genre">BPM, key, genre</span></label></div>
    <div class="row"><label><input type="checkbox" id="time" checked> <span data-l="Play time">Play time</span></label></div>
  </fieldset>
  <fieldset><legend data-l="Size">Size</legend>
    <div class="row"><input type="range" id="scale" min="0.5" max="2" step="0.05" value="1"><span id="scaleV">100%</span></div>
  </fieldset>
  <fieldset><legend data-l="Language">Language</legend>
    <select id="lang"><option value="">Auto</option><option value="en">English</option><option value="it">Italiano</option></select>
  </fieldset>
  <fieldset><legend data-l="Address">Address</legend>
    <select id="host"></select>
    <div class="hint" id="hostHint"></div>
  </fieldset>
</aside>
<main>
  <div class="url"><input type="text" id="url" readonly><button id="copy" data-l="Copy">Copy</button>
    <button id="open" data-l="Open">Open</button></div>
  <div class="row"><span class="hint" data-l="Preview at">Preview at</span>
    <select id="res"><option value="1920x1080">1920 × 1080</option><option value="1280x720">1280 × 720</option>
      <option value="2560x1440">2560 × 1440</option></select></div>
  <div id="box"><iframe id="pv"></iframe></div>
  <div class="obs hint" id="obs"></div>
</main>
<div class="toast" id="toast"></div>
<script>
/*I18N*/
const $ = id => document.getElementById(id);
const IT2 = {
  "setup": "impostazioni", "Layout": "Layout", "Both decks": "Entrambi i deck",
  "Cards side by side, for a full-screen scene": "Schede affiancate, per una scena a tutto schermo",
  "On air": "In onda", "Lower third with the track playing now only": "Banda in basso con solo il brano in onda",
  "Strip": "Striscia", "Compact bar with both decks, over the camera": "Barra compatta con entrambi i deck, sopra la camera",
  "Background": "Sfondo", "Transparent (OBS)": "Trasparente (OBS)", "Dark": "Scuro", "Decks": "Deck",
  "Untick a deck to hide it; ◀ ▶ change the order. All unticked or none linked: every deck, in the order of the main page.":
    "Togli la spunta per nascondere un deck; ◀ ▶ cambiano l'ordine. Nessuna spunta o nessun deck collegato: tutti, nell'ordine della pagina principale.",
  "Show": "Mostra", "BPM, key, genre": "BPM, tonalità, genere", "Play time": "Tempo di riproduzione", "Size": "Dimensione",
  "Language": "Lingua", "Address": "Indirizzo", "Copy": "Copia", "Open": "Apri", "Preview at": "Anteprima a",
  "Copied": "Copiato", "this computer": "questo computer",
  "For OBS on this computer.": "Per OBS su questo computer.",
  "For OBS on another computer: it opens this address over the network.": "Per OBS su un altro computer: apre questo indirizzo dalla rete.",
  "Only this computer: start the server with --ui-lan to reach this page from the OBS computer.":
    "Solo questo computer: avvia il server con --ui-lan per aprire la pagina dal computer di OBS.",
  "In OBS: Sources → + → Browser, URL as above, width {w} and height {h}. Tick “Refresh browser when scene becomes active” if the page looks stuck.":
    "In OBS: Fonti → + → Browser, URL come sopra, larghezza {w} e altezza {h}. Spunta “Aggiorna il browser quando la scena diventa attiva” se la pagina sembra ferma.",
  "no deck linked": "nessun deck collegato",
};
Object.assign(IT, IT2);
for (const el of document.querySelectorAll("[data-l]")) el.textContent = L(el.dataset.l);

const SAVE = JSON.parse(localStorage.npSetup || "{}");
let decks = SAVE.decks || [];  // [{n, on}]
const pcolor = n => ["#4fa3ff", "#ff6b8a", "#6ad48a", "#c58cff"][(n - 1) % 4];

function setForm() {
  for (const k of ["layout", "bg"]) if (k in SAVE)
    for (const r of document.querySelectorAll(`input[name=${k}]`)) r.checked = r.value === SAVE[k];
  if ("meta" in SAVE) $("meta").checked = SAVE.meta;
  if ("time" in SAVE) $("time").checked = SAVE.time;
  if (SAVE.scale) $("scale").value = SAVE.scale;
  if (SAVE.lang) $("lang").value = SAVE.lang;
  if (SAVE.res) $("res").value = SAVE.res;
}
const val = name => document.querySelector(`input[name=${name}]:checked`).value;

function renderDecks() {
  $("decks").innerHTML = decks.length ? decks.map((d, i) => `<span class="deck" style="border-color:${d.on ? pcolor(d.n) : ""}">
      <button data-mv="${i}" data-d="-1">◀</button>
      <label><input type="checkbox" data-on="${i}" ${d.on ? "checked" : ""}> ${d.n}</label>
      <button data-mv="${i}" data-d="1">▶</button></span>`).join("")
    : `<span class="hint">${L("no deck linked")}</span>`;
}
$("decks").addEventListener("click", e => {
  const b = e.target.closest("[data-mv]"); if (!b) return;
  const i = Number(b.dataset.mv), j = i + Number(b.dataset.d);
  if (j < 0 || j >= decks.length) return;
  [decks[i], decks[j]] = [decks[j], decks[i]]; renderDecks(); update();
});
$("decks").addEventListener("change", e => {
  const c = e.target.closest("[data-on]"); if (!c) return;
  decks[Number(c.dataset.on)].on = c.checked; renderDecks(); update();
});

function url() {
  const q = new URLSearchParams();
  const layout = val("layout"); if (layout !== "duo") q.set("layout", layout);
  if (val("bg")) q.set("bg", "transparent");
  const on = decks.filter(d => d.on).map(d => d.n);
  if (on.length && on.length < decks.length || on.length && on.join() !== decks.map(d => d.n).sort((a, b) => a - b).join())
    q.set("players", on.join(","));
  if (!$("meta").checked) q.set("meta", "0");
  if (!$("time").checked) q.set("time", "0");
  if (Number($("scale").value) !== 1) q.set("scale", $("scale").value);
  if ($("lang").value) q.set("lang", $("lang").value);
  const s = q.toString().replace(/%2C/g, ",");
  return "/nowplaying" + (s ? "?" + s : "");
}

let lastSrc = "";
function update() {
  $("scaleV").textContent = Math.round($("scale").value * 100) + "%";
  const path = url();
  $("url").value = $("host").value + path;
  const [w, h] = $("res").value.split("x").map(Number);
  const pv = $("pv"); pv.style.width = w + "px"; pv.style.height = h + "px";
  pv.style.transform = `scale(${$("box").clientWidth / w})`;
  $("box").style.aspectRatio = `${w} / ${h}`;
  $("box").classList.toggle("checker", !!val("bg"));
  if (path !== lastSrc) { lastSrc = path; pv.src = path; }
  $("obs").textContent = L("In OBS: Sources → + → Browser, URL as above, width {w} and height {h}. Tick “Refresh browser when scene becomes active” if the page looks stuck.", {w, h});
  const local = /^(localhost|127\.|\[::1\])/.test(location.host);
  $("hostHint").textContent = $("host").selectedIndex > 0 || !local ? L("For OBS on another computer: it opens this address over the network.")
    : (HOSTS.length > 1 ? L("For OBS on this computer.") : L("Only this computer: start the server with --ui-lan to reach this page from the OBS computer."));
  localStorage.npSetup = JSON.stringify({layout: val("layout"), bg: val("bg"), meta: $("meta").checked, time: $("time").checked,
    scale: $("scale").value, lang: $("lang").value, res: $("res").value, decks, host: $("host").value});
}

let HOSTS = [location.origin];
async function init() {
  setForm();
  try {
    const net = await (await fetch("/api/lan")).json();  // only on this computer; elsewhere location is the LAN address
    if (net.lan) HOSTS = [location.origin, ...net.ips.map(ip => `http://${ip}:${net.port}`)];
  } catch {}
  $("host").innerHTML = HOSTS.map((h, i) => `<option value="${h}">${h}${i === 0 && /localhost|127\./.test(h) ? " (" + L("this computer") + ")" : ""}</option>`).join("");
  if (SAVE.host && HOSTS.includes(SAVE.host)) $("host").value = SAVE.host;
  try {
    const ps = await (await fetch("/api/players")).json();
    const known = new Set(decks.map(d => d.n));
    for (const p of ps) if (!known.has(p.player)) decks.push({n: p.player, on: true});
  } catch {}
  renderDecks(); update();
}
for (const el of document.querySelectorAll("aside input, aside select, #res")) el.addEventListener("input", update);
addEventListener("resize", update);
function toast(t) { $("toast").textContent = t; $("toast").classList.add("on"); setTimeout(() => $("toast").classList.remove("on"), 1400); }
$("copy").onclick = async () => {
  try { await navigator.clipboard.writeText($("url").value); }
  catch { $("url").select(); document.execCommand("copy"); }
  toast(L("Copied"));
};
$("open").onclick = () => window.open(url(), "_blank");
init();
</script>
</body>
</html>
"""

PAGE = PAGE.replace("/*I18N*/", I18N_JS)
NOWPLAYING = NOWPLAYING.replace("/*I18N*/", I18N_JS)
NPSETUP = NPSETUP.replace("/*I18N*/", I18N_JS)
