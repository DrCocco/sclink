# Engine 1.x "EGI" database format

Reverse-engineered from Engine 1.5.2. Sources: the Mac binary (static EGI with symbols: `_edt_fm_*`, `_edt_bt_*`,
`_edt_mt_idx_*`, `_edt_vrow_*`) and a real USB Engine Target. All integers are little-endian.
The implementation is `denon_linux/egi/reader.py`.

## Files
`DENONDJ2/egiWork/N.egi`. Every file starts with:

| off | type | value |
|---|---|---|
| 0 | u16 | magic `0x3535` |
| 2 | u16 | block type held by this file (0 = system, 1 = indexes, 2, 3, 5 = heaps …) |
| 4 | u16 | 2 |
| 6 | u16 | 1 |

`0.egi` (type 0) continues with the file-manager header: u16 page size at 8 (0x4000), u16 0x10 at 10, u16 0x7fff at 12,
u16 5 at 0x4c (number of files), followed by the file types in order (0,1,2,5,3). At 0x70 there are 6 per-type headers of
12 bytes. The u32 at +0 is the last used block, and it matches the file size: `(size / page) - 1`.

Block `n` of type `t` sits at offset `n * page_size` in the file of type `t`. Page 0 is the header.
Large databases may split one type over several files (`block % blocks_per_file`); not seen yet.

## Index catalog (0.egi, from 0xC010, 0x8c bytes per entry, sorted by name)
| off | meaning |
|---|---|
| 0x00 | u16 kind: 0 = B-tree, 4 = M-tree (master), 1 = full-text (KEY_SCH) |
| 0x02 | u16 number of key columns |
| 0x08 | u16 fill factor (0x50) |
| 0x0a | u16 data size |
| 0x0c | u16 key type (6 = int, 9 = string → variable-length entries) |
| 0x12 | char[32] name |
| 0x34 | u32 root block (B-tree) / descriptor block (M-tree), in type 1 |
| 0x38 | u32 record-list ("crl") block |
| 0x3c | u32 segment id |

## B-tree node (one block)
`u32 prev, u32 next, u32 rightmost_child (0 = leaf), u32 count`, then entries from 0x10.
- Fixed keys: internal entry = `u32 child, key`; leaf entry = `data, key` (sizes from the descriptor).
- Variable keys (`_edt_bt_var_*`): each entry starts with a u16 total length. Internal entries then hold a u32 child.

## M-tree (master) index
The descriptor block (catalog +0x34) holds a nested B-tree descriptor named `<NAME>_sysmt`: root at +0x34, key = record id (int),
data = u32 vrow pointer. At +0x6c there is a vrow descriptor: +0x14 u16 unit (8), +0x16 u16 size-field length (2), +0x18 u16 shift (11),
+0x1a u16 heap block type (5).

vrow pointer → `block = ptr >> shift`, `offset = (ptr & ((1<<shift)-1)) * unit`.
A row is `char tag ('t' = live, 'f' = freed/forward)`, then a u16 size, then data. Rows continue across blocks: a heap block has an
8-byte header whose u32 at +4 is the next block, and data resumes at offset 8.

String masters (ART, ALB, GNR, PTH, FNM, CMM, MSK, LBL, MSC_TITLE) store NUL-terminated UTF-16LE text.

## MSC_MST (track) row: 15 × u32
| # | field | notes |
|---|---|---|
| 0 | genre id → GNR_MST | |
| 1 | artist id → ART_MST | |
| 2 | album id → ALB_MST | |
| 3 | directory id → PTH_MST | path relative to the drive, ends with `/` |
| 4 | comment id → CMM_MST | |
| 5 | key id → MSK_MST | |
| 6 | BPM + 1 | |
| 7 | play count + 1 | confirmed: went from 3 to 4 after a play via PC-Link |
| 8 | year + 1 | |
| 9 | date added | `day | month0 << 8 | year << 16` (month 0-based) |
| 10 | duration s + 1 | inferred |
| 11 | track number + 1 | |
| 12 | bitrate kbps + 1 | WAV → 1411 |
| 13 | label id → LBL_MST | |
| 14 | filename id → FNM_MST | |

Other per-track masters: MSC_TITLE (string), MSC_MEMO (u32 state), MSC_ISFILE (u32).
Browse (`*_TBL`), sort (`*_SRT`, `*_UNQ_SRT`) and search (`KEY_SCH`) indexes are derived data. A writer must rebuild them.

## List files (.dpl / crate.dcl)
`u32 count, u32 ids[count], u32 crc`, with crc = CRC-32/MPEG-2 over the preceding bytes. See `denon_linux/egi/listfile.py`.

## Not yet known
- Where cue points, loops and beat grid live. Engine's TagManager and SeratoPerformanceData suggest they are written into the audio file tags.
- Waveform/overview data.
- The layout of TBL/SRT/KEY_SCH. Needed for the writer.
