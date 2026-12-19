import sqlite3

from denon_linux.mixxx.importer import ms_to_samples


def test_ms_to_samples():
    # Mixxx stores cue positions as interleaved stereo samples (frames * 2)
    assert ms_to_samples(4380, 44100) == 386316
    assert ms_to_samples(1000, 48000) == 96000
