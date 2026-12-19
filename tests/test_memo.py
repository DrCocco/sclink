from pathlib import Path

import pytest

from denon_linux.egi.memo import Memo, ms_to_ticks, ticks_to_frames, ticks_to_ms

S = Path(__file__).resolve().parent.parent / "samples" / "ddjmemo" / "sister-nancy"


@pytest.mark.skipif(not (S / "06 Bam Bam.engine-cues.mac").exists(), reason="samples not available")
def test_bam_bam_cues():
    m = Memo.read(S / "06 Bam Bam.engine-cues.mac")
    assert m.cue == 1093
    assert m.hotcues[:3] == [4380, 9042, None]
    assert m.loop == (None, None)
    assert round(m.bpm, 1) == 164.8
    assert len(m.beats) == len(m.beats_bpm10) == 398
    assert m.beats[4] == 4380 and m.beats_bpm10[4] == 1462
    assert m.artwork_jpeg[:2] == b"\xff\xd8" and len(m.waveform) == 1024


def test_path_for():
    assert Memo.path_for("/a/b/06 Bam Bam.m4a") == Path("/a/b/.DDJMEMO/06 Bam Bam.mac")
    assert Memo.path_for("/a/x.MP3") == Path("/a/.DDJMEMO/x.mmp")
    assert Memo.path_for("/a/x.wav") == Path("/a/.DDJMEMO/x.maa")


def test_tick_units():
    # 1 tick = 1/900 s = 49 samples at 44.1 kHz
    assert ticks_to_ms(900) == 1000
    assert ticks_to_frames(127503, 44100) == 127503 * 49
    assert ms_to_ticks(1000) == 900
