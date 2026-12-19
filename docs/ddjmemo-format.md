# `.DDJMEMO/<track>.mac`: per-track analysis sidecar (Engine 1.x / SC2900)

For every analysed track, Engine writes `<track dir>/.DDJMEMO/<track name without extension>.mac`. The player reads it over NFS
(PC-Link) or from USB before playing the track. Little-endian throughout.

```
"MEMO"  u32 size_of_rest
then chunks: char tag[4], u32 len, u8 data[len]
```

| tag | len | meaning | notes |
|---|---|---|---|
| CUEP | 4 | cue point position, ms (i32, -1 = unset) | ms inferred, see below |
| H1PT…H8PT | 4 | hot cue 1–8 position, ms | -1 = empty |
| LPP1, LPP2 | 4 | loop in / out, ms | |
| CUEB | 4 | BPM × 10 at the cue point | 1648 ↔ BPM 164.8 |
| H1PB…H8PB | 4 | BPM × 10 at each hot cue | |
| LP1B, LP2B | 4 | BPM × 10 at loop in / out | |
| WAVE | 1024 | overview waveform, one byte per column | |
| BEAT | 4+4+8n | `f32 bpm, u32 n, u32 beat_ms[n], u32 bpm10[n]` | beat grid / tempo map |
| DPIC | var | album art, JPEG | shown on the player display |
| WVCL | 3072 | overview waveform colour, 1024 × RGB | |

Samples: `samples/ddjmemo/` (gitignored). In 400 random tracks from the Mac library only one had hot cues set.
Units: BEAT positions grow up to about 171000 for a 196.6 s track, so they are ms; cue positions are assumed to use the same unit.
TODO: confirm with a track whose cue was set at a known time, and check how WAVE/WVCL are computed.
