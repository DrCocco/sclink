import plistlib
import sqlite3

from denon_linux.egi.memo import Memo
from denon_linux.itunes import ITunesLibrary
from denon_linux.mixxx.beats import decode_beatgrid, encode_beatgrid, engine_grid
from denon_linux.mixxx.importer import PathResolver


def test_beatgrid_matches_mixxx_blob():
    # blob written by Mixxx 2.5 for a 126 BPM track with the first beat at frame 0
    assert encode_beatgrid(126.0, 0).hex().upper() == "0A09090000000000805F4012020800"
    assert decode_beatgrid(encode_beatgrid(123.971, 12345)) == (123.971, 12345)


def test_engine_grid_phase():
    m = Memo()
    m.bpm = 120.0  # 450 ticks per beat
    m.beats = [100 + 450 * i for i in range(50)]
    bpm, first = engine_grid(m, 44100)
    assert bpm == 120.0 and abs(first - round(100 * 44100 / 900)) <= 1


def test_itunes_playlists(tmp_path):
    xml = tmp_path / "lib.xml"
    plistlib.dump({
        "Application Version": "12.9", "Music Folder": "file:///Users/x/Music/iTunes/iTunes%20Music/",
        "Tracks": {"1": {"Track ID": 1, "Name": "A", "BPM": 124, "Size": 10,
                         "Location": "file://localhost/Users/x/Music/iTunes/Caf%C3%A9/a.mp3"}},
        "Playlists": [
            {"Name": "Library", "Master": True, "Playlist Items": [{"Track ID": 1}]},
            {"Name": "Smart", "Smart Info": b"", "Playlist Items": [{"Track ID": 1}]},
            {"Name": "CD", "Folder": True, "Playlist Persistent ID": "F1"},
            {"Name": "Party", "Parent Persistent ID": "F1", "Playlist Items": [{"Track ID": 1}]},
        ],
    }, open(xml, "wb"))
    lib = ITunesLibrary.load(xml)
    assert lib.tracks[1].path == "/Users/x/Music/iTunes/Café/a.mp3" and lib.tracks[1].bpm == 124
    assert [(p.name, p.folder) for p in lib.user_playlists()] == [("Party", "CD")]


def test_path_resolver_fallbacks():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE library (id INTEGER, samplerate INTEGER, location INTEGER, mixxx_deleted INTEGER);
        CREATE TABLE track_locations (id INTEGER, location TEXT, filesize INTEGER, fs_deleted INTEGER);
        INSERT INTO library VALUES (1, 44100, 1, 0), (2, 44100, 2, 0), (3, 44100, 3, 0);
        INSERT INTO track_locations VALUES
          (1, '/m/iTunes/Who Is He_/01 Who Is He_ feat. K.mp3', 5, 0),
          (2, '/m/Beatport/Song.mp3', 7, 0),
          (3, '/m/iTunes/Café/x.mp3', 9, 0);
    """)
    r = PathResolver(con, [("/Users/x/Music", "/m")])
    assert r.resolve("/Users/x/Music/iTunes/Who Is He?/01 Who Is He? feat. K.mp3")[0] == 1  # SMB "_"
    assert r.resolve("/Users/x/Downloads/Song.mp3", 7)[0] == 2  # moved: unique name + size
    assert r.resolve("/Users/x/Music/iTunes/Café/x.mp3")[0] == 3  # NFD on the Mac
    assert r.resolve("/Users/x/Music/nothing.mp3") is None
