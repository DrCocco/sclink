import sqlite3
import struct

import numpy as np
import pytest

from sclink import memogen
from sclink.egi.memo import Memo
from sclink.mixxx.beats import encode_beatgrid


def test_memo_roundtrip_in_engine_order():
    m = Memo(cue=21, hotcues=[100, None, None, None, None, None, None, 900], loop=(450, 900), bpm=128.0,
             beats=[21, 442, 864], beats_bpm10=[1280, 1280, 1281], waveform=bytes(range(256)) * 4,
             waveform_color=b"\x01" * 3072, artwork_jpeg=b"\xff\xd8jpeg")
    data = m.to_bytes()
    assert data[:4] == b"MEMO" and struct.unpack_from("<I", data, 4)[0] == len(data) - 8
    r = Memo.parse(data)
    assert list(r.chunks)[:3] == ["CUEP", "H1PT", "H2PT"] and list(r.chunks)[-3:] == ["BEAT", "DPIC", "WVCL"]
    assert (r.cue, r.hotcues[0], r.hotcues[1], r.hotcues[7], r.loop) == (21, 100, None, 900, (450, 900))
    assert r.beats == [21, 442, 864] and r.beats_bpm10 == [1280, 1280, 1281]
    assert struct.unpack("<i", r.chunks["CUEB"])[0] == 1280 and struct.unpack("<i", r.chunks["H8PB"])[0] == 1281
    assert struct.unpack("<i", r.chunks["H2PB"])[0] == -1
    assert r.waveform == m.waveform and r.waveform_color == m.waveform_color and r.artwork_jpeg == m.artwork_jpeg


@pytest.mark.parametrize("first_sound, cue", [
    (0.0, 0.0),     # no silence: the start
    (2.05, 2.1),    # 50 ms ahead of a beat (1/10 beat): onto the beat
    (2.13, 2.1),    # a little after: onto the beat
    (1.85, 1.85),   # a pickup half a beat early: where the sound starts
    (0.30, 0.30),   # sound before the first beat, far from it
])
def test_cue_at_the_first_sound_snapped_to_a_near_beat(first_sound, cue):
    assert memogen.cue_at(first_sound, np.arange(0.6, 10, 0.5)) == pytest.approx(cue)


def test_beatmap_decoding():
    def varint(n):
        n &= (1 << 64) - 1
        out = bytearray()
        while True:
            b, n = n & 0x7F, n >> 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)

    def beat(frame, enabled=True):
        body = b"\x08" + varint(frame) + (b"" if enabled else b"\x10\x00")
        return b"\x0a" + bytes([len(body)]) + body

    assert memogen.decode_beatmap(beat(44100) + beat(66150, enabled=False) + beat(88200)) == [44100, 88200]


def test_analyse_finds_the_first_sound_and_the_bands():
    sr = memogen.SR
    x = np.zeros(sr * 4, np.float32)
    t = np.arange(sr) / sr
    x[sr * 2: sr * 3] = 0.5 * np.sin(2 * np.pi * 60 * t)  # 60 Hz from 2 s: lows only
    a = memogen.analyse(x)
    assert a.duration == pytest.approx(4.0)
    assert a.first_sound == pytest.approx(2.0, abs=0.01)
    col = np.frombuffer(a.waveform_color, np.uint8).reshape(3, 1024)
    mid = 640  # a column inside the tone
    assert col[0, mid] > 30 and col[1, mid] < col[0, mid] / 8 and col[2, mid] < col[0, mid] / 8
    assert np.frombuffer(a.waveform, np.uint8)[mid] > 30 and np.frombuffer(a.waveform, np.uint8)[10] == 0


def test_plan_takes_only_tracks_analysed_by_mixxx(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    for n in ("analysed.mp3", "tag.mp3", "engine.mp3", "unknown.m4a", "notes.txt", "hd.mp3"):
        (music / n).write_bytes(b"x")
    (music / ".DDJMEMO").mkdir()
    (music / ".DDJMEMO" / "engine.mmp").write_bytes(b"MEMO")
    db = tmp_path / "mixxx.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE track_locations (id INTEGER PRIMARY KEY, location TEXT);
        CREATE TABLE library (id INTEGER PRIMARY KEY, location INTEGER, bpm REAL, beats BLOB, beats_version TEXT,
                              beats_sub_version TEXT, samplerate INTEGER, mixxx_deleted INTEGER DEFAULT 0,
                              duration REAL DEFAULT 300);
        CREATE TABLE cues (id INTEGER PRIMARY KEY, track_id INTEGER, type INTEGER, position INTEGER, length INTEGER,
                           hotcue INTEGER);""")
    grid = encode_beatgrid(125.0, 4410)
    for i, (n, sub) in enumerate((("analysed.mp3", "QM"), ("tag.mp3", ""), ("engine.mp3", "QM")), 1):
        con.execute("INSERT INTO track_locations VALUES (?, ?)", (i, str(music / n)))
        con.execute("INSERT INTO library VALUES (?, ?, 125, ?, 'BeatGrid-2.0', ?, 44100, 0, 300)", (i, i, grid, sub))
    con.execute("INSERT INTO track_locations VALUES (4, ?)", (str(music / "hd.mp3"),))
    con.execute("INSERT INTO library VALUES (4, 4, 125, ?, 'BeatGrid-2.0', 'QM', 48000, 0, 300)", (grid,))
    con.execute("INSERT INTO cues VALUES (1, 1, 1, 88200, 0, 2)")  # hot cue 3 at 1 s
    con.commit()
    con.close()
    jobs, st = memogen.plan([music], db)
    assert [j.path.name for j in jobs] == ["analysed.mp3"]
    assert jobs[0].grid == ("grid", 125.0, 0.1) and jobs[0].cues == [(1, 1.0, 0.0, 2)]
    assert jobs[0].memo == music / ".DDJMEMO" / "analysed.mmp"
    assert (st["have"], st["tag_bpm"], st["not_in_mixxx"]) == (1, 1, 1) and st["pending"] == [2]
    assert st["rate"] == [(str(music / "hd.mp3"), 48000)]
    assert memogen.plan([music], db, exclude=("ANALYSED",))[0] == []
    assert memogen.plan([music], db, max_minutes=4)[1]["long"] == 3

    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE crates (id INTEGER PRIMARY KEY, name TEXT, count INTEGER, show INTEGER, locked INTEGER);
        CREATE TABLE crate_tracks (crate_id INTEGER, track_id INTEGER, UNIQUE (crate_id, track_id));""")
    con.close()
    assert memogen.set_crate(db, "To analyse", [2, 3]) == 2
    assert memogen.set_crate(db, "To analyse", st["pending"]) == 1  # replaced, not added
    con = sqlite3.connect(db)
    assert con.execute("SELECT c.name, c.count, t.track_id FROM crates c JOIN crate_tracks t ON t.crate_id = c.id").fetchall() \
        == [("To analyse", 1, 2)]
