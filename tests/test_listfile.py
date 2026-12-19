from pathlib import Path

import pytest

from denon_linux.egi.listfile import ListFile, ListFileError, crc32_mpeg2

SAMPLES = Path(__file__).resolve().parent.parent / "samples" / "usb-target" / "DENONDJ2"


def test_crc_known_vector():
    # CRC-32/MPEG-2 check value
    assert crc32_mpeg2(b"123456789") == 0x0376E6E7


def test_roundtrip():
    lf = ListFile([0x15A7, 0x1C5E, 42])
    data = lf.to_bytes()
    back = ListFile.parse(data, strict=True)
    assert back.track_ids == lf.track_ids and back.crc_ok
    assert len(ListFile([]).to_bytes()) == 8


def test_bad_size():
    with pytest.raises(ListFileError):
        ListFile.parse(b"\x05\x00\x00\x00" + b"\x00" * 8)


@pytest.mark.skipif(not SAMPLES.exists(), reason="reference samples not available")
def test_samples_roundtrip_bytes():
    files = list(SAMPLES.glob(".PLAYLIST/*.dpl")) + list(SAMPLES.glob(".CRATE/**/crate.dcl"))
    assert files
    for f in files:
        data = f.read_bytes()
        lf = ListFile.parse(data, strict=True)
        assert lf.to_bytes() == data, f
