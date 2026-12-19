"""Engine 1.x per-track analysis sidecar: <track dir>/.DDJMEMO/<track stem><memo ext> (see MEMO_EXT)

See docs/ddjmemo-format.md. Little-endian: "MEMO", u32 size, then chunks (tag[4], u32 len, data).
Positions are milliseconds (beat-snapped by Engine); the matching *B chunks hold BPM x 10.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

UNSET = -1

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
    cue_ms: int | None = None
    hotcues_ms: list[int | None] = field(default_factory=lambda: [None] * 8)
    loop_ms: tuple[int | None, int | None] = (None, None)
    bpm: float | None = None
    beats_ms: list[int] = field(default_factory=list)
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
        m.cue_ms = pos("CUEP")
        m.hotcues_ms = [pos(f"H{i}PT") for i in range(1, 9)]
        m.loop_ms = (pos("LPP1"), pos("LPP2"))
        beat = chunks.get("BEAT")
        if beat and len(beat) >= 8:
            m.bpm = round(struct.unpack_from("<f", beat, 0)[0], 3)
            (n,) = struct.unpack_from("<I", beat, 4)
            if len(beat) >= 8 + 8 * n:
                m.beats_ms = list(struct.unpack_from(f"<{n}I", beat, 8))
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
