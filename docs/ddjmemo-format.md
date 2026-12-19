# `.DDJMEMO/<track>.mac`: per-track analysis sidecar (Engine 1.x / SC2900)

For every analysed track, Engine writes `<track dir>/.DDJMEMO/<track name without extension>.mac`. The player reads it over NFS
(PC-Link) or from USB before playing the track. Little-endian throughout.

```
"MEMO"  u32 size_of_rest
then chunks: char tag[4], u32 len, u8 data[len]
```

| tag | len | meaning | notes |
|---|---|---|---|
| CUEP | 4 | cue point position, ticks (i32, -1 = unset) | |
| H1PT…H8PT | 4 | hot cue 1–8 position, ticks | -1 = empty |
| LPP1, LPP2 | 4 | loop in / out, ticks | |
| CUEB | 4 | BPM × 10 of the beat at the cue | `bpm10[i]` where `beat[i] == CUEP` |
| H1PB…H8PB | 4 | BPM × 10 at each hot cue | |
| LP1B, LP2B | 4 | BPM × 10 at loop in / out | |
| WAVE | 1024 | overview waveform, one byte per column | |
| BEAT | 4+4+8n | `f32 bpm, u32 n, u32 beat[n] (ticks), u32 bpm10[n]` | beat grid / tempo map |
| DPIC | var | album art, JPEG | shown on the player display |
| WVCL | 3072 | overview waveform colour, 1024 × RGB | |

Samples: `samples/ddjmemo/` (gitignored). In 400 random tracks from the Mac library only one had hot cues set.
**Time unit: 1 tick = 1/900 s** (= 49 samples at 44.1 kHz, = 1/12 of a CD frame of 1/75 s). This is NOT ms.
Measured on 2026-12-19:
- Across 100+ tracks (mp3 and m4a), `(60000 / bpm) / median beat interval` = 1.110–1.111, which is 1000/900.
- Controlled test, "02 Come To Me (Original Mix).mp3": Engine stored H3PT = 127503. The same hit marked by hand in Mixxx
  was at 141.662 s, and 127503 / 900 = 141.670 s (8 ms apart).
- "06 Bam Bam.m4a": hot cues set at about 5 s and 10 s were stored as 4380 and 9042, which is 4.867 s and 10.047 s
  after beat snapping.
The SC2900 only plays 44.1 kHz, so "1/900 s" and "49 samples" cannot be told apart.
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

TODO: how WAVE/WVCL are computed.
