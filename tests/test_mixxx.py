import sqlite3

from denon_linux.mixxx.importer import ticks_to_samples


def test_ticks_to_samples():
    # Mixxx stores cue positions as interleaved stereo samples (frames * 2); Engine ticks are 1/900 s
    assert ticks_to_samples(900, 44100) == 88200
    assert ticks_to_samples(127503, 44100) == 127503 * 49 * 2
