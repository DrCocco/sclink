from pathlib import Path

import pytest

from denon_linux.egi.memo import Memo

S = Path(__file__).resolve().parent.parent / "samples" / "ddjmemo" / "sister-nancy"


@pytest.mark.skipif(not (S / "06 Bam Bam.engine-cues.mac").exists(), reason="samples not available")
def test_bam_bam_cues():
    m = Memo.read(S / "06 Bam Bam.engine-cues.mac")
    assert m.cue_ms == 1093
    assert m.hotcues_ms[:3] == [4380, 9042, None]
    assert m.loop_ms == (None, None)
    assert round(m.bpm, 1) == 164.8
    assert len(m.beats_ms) == len(m.beats_bpm10) == 398
    assert m.beats_ms[4] == 4380 and m.beats_bpm10[4] == 1462
    assert m.artwork_jpeg[:2] == b"\xff\xd8" and len(m.waveform) == 1024


def test_path_for():
    assert Memo.path_for("/a/b/06 Bam Bam.m4a") == Path("/a/b/.DDJMEMO/06 Bam Bam.mac")
    assert Memo.path_for("/a/x.MP3") == Path("/a/.DDJMEMO/x.mmp")
    assert Memo.path_for("/a/x.wav") == Path("/a/.DDJMEMO/x.maa")
