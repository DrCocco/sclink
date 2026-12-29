import json
import sqlite3
import time

from sclink.pclink import suggest
from sclink.pclink.ufcb import TrackInfo


def test_camelot_and_mixability():
    assert suggest.camelot(1) == (8, "B")    # C major
    assert suggest.camelot(22) == (8, "A")   # A minor
    assert suggest.camelot(8) == (9, "B")    # G major
    assert suggest.camelot(12) == (1, "B")   # B major
    assert suggest.key_score(22, 22) == 1.0
    assert suggest.key_score(22, 1) == 0.8   # relative major
    assert suggest.key_score(22, 17) == 0.8  # E minor = 9A, a neighbour of 8A
    assert suggest.key_score(22, 2) == 0.0   # C# major = 3B, a clash
    assert suggest.key_score(22, 0) is None
    assert suggest.bpm_score(124, 124) == 1.0
    assert suggest.bpm_score(124, 62) == 1.0  # half time
    assert suggest.bpm_score(124, 140) == 0.0
    assert suggest.norm_title("Hoping (Herbert's High Dub)") == "hoping herbert s high dub"
    assert suggest.norm_title("Face De Bouc (Original Mix)") == "face de bouc"
    assert suggest.norm_artist("The Knife feat. Someone") == "knife"


class FakeLastFm:
    key = "x"

    def __init__(self, answers):
        self.answers = answers

    def want(self, method, artist, track=""):
        return "cached"

    def cached(self, method, artist, track=""):
        return self.answers.get(method)


def test_suggestions_combine_lastfm_playlists_and_mixability(tmp_path):
    db = tmp_path / "mixxxdb.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE library (id INTEGER PRIMARY KEY, key_id INTEGER);
    CREATE TABLE Playlists (id INTEGER PRIMARY KEY, name TEXT, hidden INTEGER);
    CREATE TABLE PlaylistTracks (playlist_id INTEGER, track_id INTEGER, position INTEGER);
    CREATE TABLE crates (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE crate_tracks (crate_id INTEGER, track_id INTEGER);
    INSERT INTO library VALUES (1, 22), (2, 22), (3, 2), (4, 1), (5, 22);
    INSERT INTO Playlists VALUES (1, 'Saturday', 0);
    INSERT INTO PlaylistTracks VALUES (1, 1, 1), (1, 5, 2);
    """)
    con.commit()

    class Lib:
        pass

    lib = Lib()
    lib.db = db
    lib._by_id = {
        1: TrackInfo("/m/seed.mp3", "Seed", "Alpha", genre="House", bpm=124),
        2: TrackInfo("/m/twin.mp3", "Twin (Extended Mix)", "Beta", genre="House", bpm=125),     # Last.fm track
        3: TrackInfo("/m/clash.mp3", "Clash", "Beta", genre="House", bpm=140),                  # Last.fm artist only
        4: TrackInfo("/m/other.mp3", "Other", "Gamma", genre="Techno", bpm=124),
        5: TrackInfo("/m/next.mp3", "Next", "Delta", genre="House", bpm=123),                   # after seed in a playlist
    }
    lfm = FakeLastFm({"track.getsimilar": [{"artist": "Beta", "title": "Twin", "match": 1.0}],
                      "artist.getsimilar": [{"artist": "Beta", "match": 0.9}]})
    r = suggest.Suggester(lib, lfm).suggest("/m/seed.mp3", 10, exclude={"/m/other.mp3"})
    paths = [i["path"] for i in r["items"]]
    assert paths[0] == "/m/twin.mp3" and "Last.fm: similar track" in r["items"][0]["why"]
    assert paths.index("/m/next.mp3") < paths.index("/m/clash.mp3")  # 140 BPM and a key clash rank lower
    assert "playlist: Saturday" in r["items"][paths.index("/m/next.mp3")]["why"]
    assert "/m/other.mp3" not in paths and "/m/seed.mp3" not in paths


def test_lastfm_cache_answers_without_network(tmp_path, monkeypatch):
    lf = suggest.LastFm(None, tmp_path / "c.sqlite")
    assert lf.want("track.getsimilar", "A", "B") == "nokey"
    with lf._db() as con:
        con.execute("INSERT INTO answers VALUES (?, ?, ?)",
                    (lf._q("track.getsimilar", "A", "B (Original Mix)"), time.time(), json.dumps([{"x": 1}])))
    assert lf.want("track.getsimilar", "A", "B") == "cached"  # same song, mix name ignored
    assert lf.cached("track.getsimilar", "A", "B") == [{"x": 1}]
