from pathlib import Path

import pytest

from denon_linux.egi.library import Library
from denon_linux.egi.reader import _decode_date, decode_utf16z

SAMPLES = Path(__file__).resolve().parent.parent / "samples" / "usb-target"
needs_samples = pytest.mark.skipif(not (SAMPLES / "DENONDJ2").exists(), reason="reference samples not available")


def test_decode_utf16z():
    assert decode_utf16z("Dance".encode("utf-16-le") + b"\0\0\0\0") == "Dance"
    assert decode_utf16z(b"\0\0\0\0") == ""


def test_decode_date():
    assert _decode_date(0x07E0001F).isoformat() == "2016-01-31"  # month is 0-based
    assert _decode_date(0x07E8051E).isoformat() == "2024-06-30"
    assert _decode_date(0) is None


@needs_samples
def test_sample_library():
    lib = Library.open(SAMPLES)
    assert len(lib.tracks) == 14596
    assert len(lib.playlists) == 158
    t = lib.tracks[10726]
    assert t.artist == "Bjarki" and t.title == "I Wanna Go Bang" and t.bpm == 130
    assert t.path.startswith("DENONDJ2/DDJ_MUSIC/B/Bjarki/")
    for pl in lib.playlists:
        _found, missing = lib.resolve(pl)
        assert set(missing) <= {0}, pl.name
