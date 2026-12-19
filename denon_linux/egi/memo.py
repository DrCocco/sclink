"""Engine 1.x per-track analysis sidecar: <track dir>/.DDJMEMO/<track stem><memo ext> (see MEMO_EXT)

See docs/ddjmemo-format.md. Little-endian: "MEMO", u32 size, then chunks (tag[4], u32 len, data).
Positions are in ticks of 1/900 s (= 49 samples at 44.1 kHz), NOT milliseconds; Engine snaps cues to
its beat grid. The matching *B chunks hold BPM x 10. Use ticks_to_ms / ticks_to_frames to convert.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

UNSET = -1
TICKS_PER_SECOND = 900


def ticks_to_ms(ticks: int) -> float:
    return ticks * 1000 / TICKS_PER_SECOND


def ticks_to_frames(ticks: int, samplerate: int) -> int:
    return round(ticks * samplerate / TICKS_PER_SECOND)


def ms_to_ticks(ms: float) -> int:
    return round(ms * TICKS_PER_SECOND / 1000)

# Engine's DDJAudioFileExtension::GetType -> MemoFileExtension::GetExtension (same type ids).
# Yes, wav -> .maa and aac -> .mwv: that is what the binary does.
MEMO_EXT = {
    ".mp3": ".mmp",
    ".wav": ".maa",
    ".m4a": ".mac",
    ".mp4": ".map",
    ".aac": ".mwv",
    ".aif": ".maf",
    ".aiff": ".mff",
}


@dataclass
class Memo:
    cue: int | None = None
    hotcues: list[int | None] = field(default_factory=lambda: [None] * 8)
    loop: tuple[int | None, int | None] = (None, None)
    bpm: float | None = None
    beats: list[int] = field(default_factory=list)
    beats_bpm10: list[int] = field(default_factory=list)
    waveform: bytes = b""
    waveform_color: bytes = b""
    artwork_jpeg: bytes = b""
    chunks: dict[str, bytes] = field(default_factory=dict, repr=False)

    @staticmethod
    def path_for(audio: str | Path) -> Path:
        audio = Path(audio)
        ext = MEMO_EXT.get(audio.suffix.lower())
        if ext is None:
            raise ValueError(f"unsupported audio format: {audio.suffix}")
        return audio.parent / ".DDJMEMO" / (audio.stem + ext)

    @classmethod
    def parse(cls, data: bytes) -> "Memo":
        if data[:4] != b"MEMO":
            raise ValueError("not a MEMO file")
        chunks: dict[str, bytes] = {}
        off = 8
        while off + 8 <= len(data):
            tag = data[off : off + 4].decode("latin1")
            (ln,) = struct.unpack_from("<I", data, off + 4)
            chunks[tag] = data[off + 8 : off + 8 + ln]
            off += 8 + ln

        def pos(tag: str) -> int | None:
            v = chunks.get(tag)
            if v is None or len(v) != 4:
                return None
            (x,) = struct.unpack("<i", v)
            return None if x == UNSET else x

        m = cls(chunks=chunks)
        m.cue = pos("CUEP")
        m.hotcues = [pos(f"H{i}PT") for i in range(1, 9)]
        m.loop = (pos("LPP1"), pos("LPP2"))
        beat = chunks.get("BEAT")
        if beat and len(beat) >= 8:
            m.bpm = round(struct.unpack_from("<f", beat, 0)[0], 3)
            (n,) = struct.unpack_from("<I", beat, 4)
            if len(beat) >= 8 + 8 * n:
                m.beats = list(struct.unpack_from(f"<{n}I", beat, 8))
                m.beats_bpm10 = list(struct.unpack_from(f"<{n}I", beat, 8 + 4 * n))
        m.waveform = chunks.get("WAVE", b"")
        m.waveform_color = chunks.get("WVCL", b"")
        m.artwork_jpeg = chunks.get("DPIC", b"")
        return m

    @classmethod
    def read(cls, path: str | Path) -> "Memo":
        return cls.parse(Path(path).read_bytes())

    @classmethod
    def for_audio(cls, audio: str | Path) -> "Memo | None":
        try:
            p = cls.path_for(audio)
        except ValueError:
            return None
        return cls.read(p) if p.exists() else None
