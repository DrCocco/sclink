# `.DDJMEMO/<track>.mac`: per-track analysis sidecar (Engine 1.x / SC2900)

For every analysed track, Engine writes `<track dir>/.DDJMEMO/<track name without extension>.mac`. The player reads it over NFS
(PC-Link) or from USB before playing the track. Little-endian throughout.

```
"MEMO"  u32 size_of_rest
then chunks: char tag[4], u32 len, u8 data[len]
```

| tag | len | meaning | notes |
|---|---|---|---|
| CUEP | 4 | cue point position, ms (i32, -1 = unset) | confirmed |
| H1PT…H8PT | 4 | hot cue 1–8 position, ms | -1 = empty |
| LPP1, LPP2 | 4 | loop in / out, ms | |
| CUEB | 4 | BPM × 10 of the beat at the cue | `bpm10[i]` where `beat_ms[i] == CUEP` |
| H1PB…H8PB | 4 | BPM × 10 at each hot cue | |
| LP1B, LP2B | 4 | BPM × 10 at loop in / out | |
| WAVE | 1024 | overview waveform, one byte per column | |
| BEAT | 4+4+8n | `f32 bpm, u32 n, u32 beat_ms[n], u32 bpm10[n]` | beat grid / tempo map |
| DPIC | var | album art, JPEG | shown on the player display |
| WVCL | 3072 | overview waveform colour, 1024 × RGB | |

Samples: `samples/ddjmemo/` (gitignored). In 400 random tracks from the Mac library only one had hot cues set.
Units: BEAT positions grow up to about 171000 for a 196.6 s track, so they are ms; cue positions are assumed to use the same unit.
## File name
`<audio dir>/.DDJMEMO/<audio stem><ext>`. The extension depends on the audio format, as set by
`DDJAudioFileExtension::GetType` → `MemoFileExtension::GetExtension` in the Engine binary:

| audio | memo |
|---|---|
| .mp3 | .mmp |
| .wav | .maa |
| .m4a | .mac |
| .mp4 | .map |
| .aac | .mwv |
| .aif | .maf |
| .aiff | .mff |

Seen in real libraries: .mmp and .mac.

## Who writes it
- **Engine desktop** writes the `.mac` (analysis, and cues set in Engine).
- **SC2900 in PC-Link mode does not persist cues.** Test of 2026-12-19 (`samples/hotcue.pcap`): hot cues 1/2 set on the player, then
  another track loaded. The player made only NFS GETATTR/LOOKUP/READ calls, no WRITE/CREATE and no new UFCB command, and the cues were gone
  after reloading. It reads `.DDJMEMO/<name>.mac` (looked up even when absent) before the audio.
- Not tested yet: whether the player writes cues back to a `.mac` on a USB drive.

TODO: confirm with a track whose cue was set at a known time, and check how WAVE/WVCL are computed.
