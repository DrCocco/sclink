"""Defences against hostile input: web pages in the browser, LAN hosts, corrupt files."""
import asyncio
import plistlib
import struct

from sclink.itunes import ITunesLibrary
from sclink.pclink.server import PcLinkServer, _Udp
from sclink.pclink.ufcb import UfcbServer


def _request(port, raw: bytes) -> bytes:
    async def go():
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(raw)
        await w.drain()
        data = await r.read(65536)
        w.close()
        return data
    return asyncio.run(asyncio.wait_for(go(), 5))


def test_web_ui_refuses_foreign_host_and_simple_posts(tmp_path):
    srv = PcLinkServer([tmp_path], tmp_path / "state", mixxx_db=tmp_path / "none.sqlite")

    async def main():
        server = await asyncio.start_server(srv._http, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        res = []
        for raw in (
            b"GET /api/players HTTP/1.1\r\nHost: localhost:1\r\nConnection: close\r\n\r\n",
            b"GET /api/players HTTP/1.1\r\nHost: evil.example:8477\r\nConnection: close\r\n\r\n",
            b"POST /api/cursor HTTP/1.1\r\nHost: localhost\r\nContent-Type: text/plain\r\n"
            b"Content-Length: 2\r\nConnection: close\r\n\r\n{}",
        ):
            res.append(await loop.run_in_executor(None, _request, port, raw))
        server.close()
        return res

    ok, rebind, simple = asyncio.run(main())
    assert ok.startswith(b"HTTP/1.1 200")
    assert rebind.startswith(b"HTTP/1.1 403")
    assert simple.startswith(b"HTTP/1.1 415")


def test_udp_ignores_hosts_outside_allowed_networks():
    import ipaddress

    seen = []
    u = _Udp("test", lambda d, a: seen.append(a), [ipaddress.ip_network("169.254.0.0/16")])
    u.datagram_received(b"x", ("192.168.1.5", 1))
    u.datagram_received(b"x", ("169.254.3.4", 1))
    assert seen == [("169.254.3.4", 1)]


def test_ufcb_ignores_implausible_player_numbers(tmp_path):
    u = UfcbServer(hotlist_dir=tmp_path)
    for n in (0, 9, 65535):
        assert u.handle(struct.pack(">HHI", n, 2, 0), ("169.254.0.2", 1)) == b""
    assert u.players == {}


def test_itunes_survives_folder_cycles_and_bad_numbers(tmp_path):
    xml = tmp_path / "lib.xml"
    xml.write_bytes(plistlib.dumps({
        "Tracks": {"1": {"Name": "a", "BPM": "124.5", "Size": {"x": 1}}, "bad": {"Name": "b"}},
        "Playlists": [
            {"Name": "A", "Playlist Persistent ID": "A", "Parent Persistent ID": "B", "Playlist Items": [{"Track ID": 1}]},
            {"Name": "B", "Playlist Persistent ID": "B", "Parent Persistent ID": "A", "Folder": True},
        ],
    }))
    lib = ITunesLibrary.load(xml)
    assert lib.tracks[1].bpm == 124 and lib.tracks[1].size == 0 and len(lib.tracks) == 1
    assert [p.track_ids for p in lib.playlists if p.name == "A"] == [[1]]
