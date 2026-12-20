"""Mixxx beat grids ("BeatGrid-2.0": protobuf BeatGrid { Bpm bpm = 1 { double bpm = 1 }; Beat first_beat = 2
{ int32 frame_position = 1 } }), as found in library.beats, and conversion from Engine's beat data.

A grid with an empty beats_sub_version is what Mixxx makes from a file's BPM tag (first beat at frame 0);
grids from Mixxx's analyzer carry the analyzer settings in beats_sub_version.
"""
from __future__ import annotations

import math
import struct

from ..egi.memo import TICKS_PER_SECOND, Memo

BEATGRID_VERSION = "BeatGrid-2.0"


def _varint(n: int) -> bytes:
    n &= (1 << 64) - 1  # int32 fields are sign-extended to 64 bits
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def encode_beatgrid(bpm: float, first_frame: int) -> bytes:
    bpm_msg = b"\x09" + struct.pack("<d", bpm)  # field 1, wire type 1 (64-bit)
    beat_msg = b"\x08" + _varint(first_frame)  # field 1, varint
    return b"\x0a" + bytes([len(bpm_msg)]) + bpm_msg + b"\x12" + bytes([len(beat_msg)]) + beat_msg


def decode_beatgrid(blob: bytes) -> tuple[float, int] | None:
    """(bpm, first_frame) of a BeatGrid-2.0 blob, None if it is not one."""
    try:
        bpm, first, i = None, 0, 0
        while i < len(blob):
            tag = blob[i]
            n = blob[i + 1]
            body = blob[i + 2: i + 2 + n]
            if tag == 0x0A and body[:1] == b"\x09":
                bpm = struct.unpack("<d", body[1:9])[0]
            elif tag == 0x12 and body[:1] == b"\x08":
                v, shift = 0, 0
                for b in body[1:]:
                    v |= (b & 0x7F) << shift
                    shift += 7
                    if not b & 0x80:
                        break
                first = v - (1 << 64) if v >= 1 << 63 else v
            i += 2 + n
        return (bpm, first) if bpm else None
    except (IndexError, struct.error):
        return None


def engine_grid(memo: Memo, samplerate: int) -> tuple[float, int] | None:
    """Constant grid from an Engine memo: its BPM and the beat phase that fits most of its beat markers."""
    if not memo.bpm or memo.bpm <= 0 or not memo.beats:
        return None
    period = TICKS_PER_SECOND * 60.0 / memo.bpm  # ticks per beat
    # circular mean of the markers' phase within one beat
    s = sum(math.sin(2 * math.pi * b / period) for b in memo.beats)
    c = sum(math.cos(2 * math.pi * b / period) for b in memo.beats)
    phase = (math.atan2(s, c) / (2 * math.pi)) % 1.0 * period
    return round(memo.bpm, 3), round(phase * samplerate / TICKS_PER_SECOND)
