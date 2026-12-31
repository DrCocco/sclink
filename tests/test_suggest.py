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
    source = "Last.fm"

    def __init__(self, answers):
        self.answers = answers

    def want(self, method, artist, track="", hint=""):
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


def test_similarity_cache_answers_without_network(tmp_path):
    lf = suggest.LastFm(None, tmp_path / "c.sqlite")  # no Last.fm key: ListenBrainz
    assert lf.source == "ListenBrainz"
    lf.offline_until = time.time() + 60  # keep the worker off the network
    with lf._db() as con:
        con.execute("INSERT INTO answers VALUES (?, ?, ?)",
                    (lf._q("artist.getsimilar", "The Alpha feat. X"), time.time(), json.dumps([{"artist": "B", "match": 1}])))
    assert lf.want("artist.getsimilar", "Alpha", hint="Song") == "cached"  # "The" and "feat." ignored
    assert lf.cached("artist.getsimilar", "Alpha") == [{"artist": "B", "match": 1}]
    assert lf.want("artist.getsimilar", "Gamma", hint="Song") == "offline"


def test_lastfm_pro_required_falls_back_to_listenbrainz(tmp_path, monkeypatch):
    lf = suggest.LastFm("oldkey", tmp_path / "c.sqlite")
    monkeypatch.setattr(lf, "_get", lambda url: {"error": 33, "message": "Pro Required"})
    assert lf._lastfm("artist.getsimilar", "A", "") is None
    assert lf.source == "ListenBrainz"


def test_listenbrainz_similar_artists_and_tracks(tmp_path, monkeypatch):
    lf = suggest.LastFm(None, tmp_path / "c.sqlite")
    lf.offline_until = time.time() + 60
    answers = {
        "acr-lookup": [{"artist_mbids": ["m1"], "recording_mbid": "r1"}],
        "similar-artists": [{"artist_mbid": "m1", "name": "Burnski", "score": 99},
                            {"artist_mbid": "m2", "name": "Max Cooper", "score": 42},
                            {"artist_mbid": "m3", "name": "Huxley", "score": 21}],
        "similar-recordings": [{"artist_credit_name": "Justice", "recording_name": "D.A.N.C.E.", "score": 10}],
    }
    calls = []

    def get(url):
        ep = url.split("/")[3]
        calls.append(ep)
        return answers[ep]

    monkeypatch.setattr(lf, "_get", get)
    monkeypatch.setattr(suggest.time, "sleep", lambda s: None)
    assert lf._listenbrainz("artist.getsimilar", "Burnski", "Me and You") == [
        {"artist": "Max Cooper", "match": 1.0}, {"artist": "Huxley", "match": 0.5}]
    assert lf._listenbrainz("track.getsimilar", "Burnski", "Me and You") == [
        {"artist": "Justice", "title": "D.A.N.C.E.", "match": 1.0}]
    assert calls == ["acr-lookup", "similar-artists", "similar-recordings"]  # the lookup is cached


def test_style_families():
    f = suggest.family
    assert f("Tech House") == f("Deep House") == f("Funky / Groove / Jackin' House") == "house"
    assert f("Italodisco") == f("Indie Dance / Nu Disco") == "disco"
    assert f("Dance/elettronica") == f("Dance") == f("Electronic") == "electronic"
    assert f("Musica per bambini") == f("Natale") == "kids"
    assert f("Other") is None and f("") is None and f("General Unclassifiable") is None
    s = suggest.style_score
    assert s("house", "house") == 1 and s("house", "electronic") == 0.8 and s("pop", "electronic") == suggest.UNRELATED
    assert s("house", "pop") == suggest.UNRELATED and s("house", "disco") > 0.5 and s(None, "pop") == suggest.UNKNOWN


def test_energy_modes():
    e = suggest.energy_score
    assert e(3, 3, "same") == 1 and e(3, 4, "same") == 0.7 and e(3, 5, "same") == 0.4
    assert e(3, 4, "up") == 1 and e(3, 3, "up") == 0.7 and e(3, 2, "up") == 0.25
    assert e(3, 2, "down") == 1 and e(3, 4, "down") == 0.25
    assert e(5, 5, "up") == 1  # already at the top
    assert e(None, 3) == e(3, None) == 0.8


def test_labels_that_say_something():
    st = {1: "house", 2: "house", 3: "house", 4: "pop", 5: "rock", 6: "pop"}
    assert suggest.label_says_something("Defected", [1, 2, 3], st)
    assert not suggest.label_says_something("Defected", [1], st)  # one track: nothing to learn
    assert not suggest.label_says_something("Mixed Bag", [1, 4, 5], st)  # many styles
    assert not suggest.label_says_something("Universal Music", [1, 2, 3], st)  # a major
