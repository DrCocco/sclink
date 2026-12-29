import struct
from pathlib import Path

from sclink.pclink.nfs import FileSystem, RpcServices
from sclink.pclink.rpc import Call, putf16
from sclink.pclink.ufcb import TrackInfo, UfcbServer, response, status1, status2


def test_status_reply_matches_engine():
    # captured Engine reply to a Status call (checksum 0x29)
    assert response(1, status1(1), (0, 8)).hex() == "010001001800002900000800010000000000010002000300"


def test_status2_layout():
    t = TrackInfo("/m/a.mp3", title="T", artist="A", album="B", genre="G", bpm=120)
    p = status2(t)
    assert len(p) == 0xA10
    assert struct.unpack_from("<hh", p, 0) == (0, 120)
    assert p[4:6] == b"G\x00" and p[0x204:0x206] == b"A\x00" and p[0x404:0x406] == b"B\x00"
    assert p[0x604:0x606] == b"T\x00" and p[0x804:0x804 + 16] == "/m/a.mp3".encode("utf-16-le")
    r = response(2, p, (8, 8))
    assert struct.unpack_from("<h", r, 4)[0] == 0xA1C  # as in the capture


def test_load_flow():
    srv = UfcbServer()
    peer = ("169.254.97.112", 49153)
    link = bytes.fromhex("100000aa" "a9fe6170" "a9fe2456" "01000000")
    srv.handle(struct.pack(">HHI", 2, 1, len(link)) + link, peer)
    assert srv.load(2, TrackInfo("/m/a.mp3", title="T"))
    status = bytes.fromhex("18000018") + bytes(20)
    out = srv.handle(struct.pack(">HHI", 2, 2, len(status)) + status, peer)
    assert struct.unpack_from("<h", out, 8 + 2)[0] == 2  # STATUS2: load this track
    confirm = bytes.fromhex("18000019") + b"\x00\x01" + bytes(18)
    srv.handle(struct.pack(">HHI", 2, 2, len(confirm)) + confirm, peer)
    out = srv.handle(struct.pack(">HHI", 2, 2, len(status)) + status, peer)
    assert struct.unpack_from("<h", out, 8 + 2)[0] == 1


def test_nfs_policy(tmp_path):
    music = tmp_path / "music"
    (music / "x").mkdir(parents=True)
    (music / "x" / "a.mp3").write_bytes(b"abc")
    (tmp_path / "secret").write_text("no")
    fs = FileSystem([music], tmp_path / "state")
    (tmp_path / "state").mkdir()
    root = Path("/")
    p = root
    for part in music.parts[1:]:
        p = fs.lookup(p, part)
        assert p is not None
    assert fs.lookup(p, "x") and fs.lookup(p / "x", "a.mp3")
    assert fs.lookup(tmp_path, "secret") is None
    svc = RpcServices(fs, "/DENONDJ2")
    r = svc.mount(Call(1, 100005, 1, 1, putf16("/")), ("1.2.3.4", 1))
    assert struct.unpack_from(">I", r, 24)[0] == 0


def test_no_load_while_playing():
    srv = UfcbServer()
    peer = ("169.254.97.112", 49153)
    link = bytes.fromhex("100000aa" "a9fe6170" "a9fe2456" "01000000")
    srv.handle(struct.pack(">HHI", 2, 1, len(link)) + link, peer)
    playing = bytes.fromhex("18000019") + b"\x01" + bytes(19)
    srv.handle(struct.pack(">HHI", 2, 2, len(playing)) + playing, peer)
    assert not srv.load(2, TrackInfo("/m/a.mp3"))
    assert srv.load(2, TrackInfo("/m/a.mp3"), force=True)


def test_hotlist_roundtrip(tmp_path):
    from sclink.pclink import hotlist

    hotlist.write(tmp_path, [])
    assert (tmp_path / "SHRHTHDR.dat").read_bytes() == b"\x00" * 8
    a = hotlist.HotItem(2, "/music/a.mp3", title="A", artist="X", bpm=128)
    assert hotlist.append(tmp_path, a)
    assert not hotlist.append(tmp_path, a)  # no duplicates
    assert hotlist.append(tmp_path, hotlist.HotItem(0, "/music/b.mp3", title="B"))
    hdr = (tmp_path / "SHRHTHDR.dat").read_bytes()
    assert hdr == bytes.fromhex("00000000 02000000 01000200 01000000")
    assert len((tmp_path / "SHRHTLST.dat").read_bytes()) == 4 + 2 * 0xA0A
    items = hotlist.read(tmp_path)
    assert [(i.player_no, i.title, i.artist, i.bpm, i.path) for i in items] == [
        (2, "A", "X", 128, "/music/a.mp3"), (0, "B", "", 0, "/music/b.mp3")]
    assert hotlist.remove(tmp_path, "/music/a.mp3")
    assert [i.title for i in hotlist.read(tmp_path)] == ["B"]


def test_hotlist_write_access(tmp_path):
    from sclink.pclink.ufcb import UfcbServer

    srv = UfcbServer(hotlist_dir=tmp_path)

    def hot(player, op):
        body = struct.pack(">HHI", player, 8, 8) + bytes([4, 0, 0, 0, op, player, 0xE0, 0])
        out = srv.handle(body, ("169.254.0.%d" % player, 1))
        return struct.unpack_from("<h", out, 8 + 12)[0]

    assert hot(2, 0) == 1
    assert hot(1, 0) == 0  # player 2 holds it
    hot(2, 1)
    assert hot(1, 0) == 1


def test_webui_view_and_load(tmp_path):
    import json as _json

    from sclink.pclink import webui
    from sclink.pclink.browser import Browser

    class Lib:
        roots = [tmp_path]
        db = tmp_path / "none.sqlite"
        _by_id = {}

        def __init__(self, paths):
            self._by_path = {p: TrackInfo(path=p, title=Path(p).stem) for p in paths}

        def track_for_path(self, p):
            return self._by_path[str(p)]

        def all_tracks(self):
            return list(self._by_path.values())

    a, b = str(tmp_path / "a.mp3"), str(tmp_path / "b.mp3")
    lib = Lib([a, b])
    srv = type("S", (), {})()
    srv.library = lib
    srv.ufcb = UfcbServer(lib, hotlist_dir=tmp_path)
    body = struct.pack(">HHI", 2, 2, 24) + bytes([20, 0, 0, 0, 2, 1, 0, 0]) + b"\0" * 16
    srv.ufcb.handle(body, ("169.254.0.2", 1))  # player 2 says hello (paused)
    s = srv.ufcb.players[("169.254.0.2", 2)]
    s.browser = Browser(lib)
    st, _, out = webui.handle(srv, "POST", "/api/view", {},
                              _json.dumps({"players": [2], "name": "Techno", "paths": [b, a, "/x.mp3"]}).encode())
    assert st == 200 and _json.loads(out)["players"] == [2]
    assert [t.path for t in s.browser.tracks()] == [b, a]
    s.browser.scroll(True)
    assert s.browser.enter(0).path == a
    s.browser.window(3)  # BACK does nothing on a list chosen on the PC
    assert s.browser.active == 8 and s.browser.state()["source"] == "Techno"
    webui.handle(srv, "POST", "/api/cursor", {}, b'{"player": 2, "index": 0}')
    assert s.browser.selected_track().path == b
    st, _, out = webui.handle(srv, "GET", "/api/players", {}, b"")
    assert _json.loads(out)[0]["browser"]["index"] == 0


def test_players_share_one_cursor_on_a_pc_list(tmp_path):
    import json as _json

    from sclink.pclink import webui
    from sclink.pclink.browser import Browser

    class Lib:
        roots = [tmp_path]
        db = tmp_path / "none.sqlite"
        _by_id = {}

        def __init__(self, paths):
            self._by_path = {p: TrackInfo(path=p, title=Path(p).stem) for p in paths}

        def track_for_path(self, p):
            return self._by_path[str(p)]

        def all_tracks(self):
            return list(self._by_path.values())

    paths = [str(tmp_path / f"{i}.mp3") for i in range(5)]
    lib = Lib(paths)
    srv = type("S", (), {})()
    srv.library = lib
    srv.ufcb = UfcbServer(lib, hotlist_dir=tmp_path)
    for n in (1, 2):
        srv.ufcb.handle(struct.pack(">HHI", n, 2, 24) + bytes([20, 0, 0, 0, 2, 1, 0, 0]) + b"\0" * 16,
                        (f"169.254.0.{n}", 1))
    s1, s2 = srv.ufcb.players[("169.254.0.1", 1)], srv.ufcb.players[("169.254.0.2", 2)]
    for s in (s1, s2):
        s.browser = Browser(lib)
    s2.browser.track_index = 3  # player 2 was somewhere else before
    webui.handle(srv, "POST", "/api/view", {}, _json.dumps({"players": [1, 2], "name": "Set", "paths": paths}).encode())
    assert s1.browser.track_index == s2.browser.track_index == 0  # same start row
    scroll_down = struct.pack(">HHI", 1, 4, 8) + bytes([8, 0, 0, 9, 1, 0, 0, 0])
    srv.ufcb.handle(scroll_down, ("169.254.0.1", 1))
    srv.ufcb.handle(scroll_down, ("169.254.0.1", 1))
    assert s1.browser.track_index == s2.browser.track_index == 2  # the knob of player 1 moves player 2 too
    webui.handle(srv, "POST", "/api/cursor", {}, _json.dumps({"player": 2, "index": 4}).encode())
    assert s1.browser.track_index == 4  # a click for player 2 moves player 1 too
    s2.browser.set_view("Other", lib.all_tracks()[:2])  # player 2 now shows a different list
    srv.ufcb.handle(struct.pack(">HHI", 1, 4, 8) + bytes([8, 0, 0, 8, 0, 0, 0, 0]), ("169.254.0.1", 1))
    assert s1.browser.track_index == 3 and s2.browser.track_index == 0  # ...and is no longer moved
