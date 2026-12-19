# Engine 1.5.2: reverse engineering notes

## Installer
- Mac: `Engine_1.5.2_Build0009_Setup.dmg` (UDIF, zlib) → HFS+ → `.pkg` (xar) → `EngineApplication.pkg/Payload`
  (gzip cpio) → `Engine.app`. Extract with `tools/dmg.py` + `tools/xar.py`, then `gzip -dc Payload | cpio -id`.
- Windows: `Engine_1.5.2_Build0009_.exe` is a WiX Burn bundle. The attached container is a CAB at offset 1392184
  (size 9720191). Inside it, `a0` = App.msi; extract with `msiextract`. Result: `Program Files/Denon/Engine/{Engine.exe, egi.dll, iodrv.dll}`.
  - **`egi.dll`** is the database engine as a standalone DLL with 47 C exports:
    `egi_ini_drv/tem_drv` (I/O driver), `egi_cre/opn/cls/del_wks` (workspace), `egi_cre/opn/cls/del/clr_idx` (index/table),
    `egi_ins/del/get_dat`, `egi_upd_mtd`, cursors (`egi_pre_{btc,mtc,ftc,ktc,ztc,all,and}`, `egi_exe/int/mov/cls_cur`, `egi_get_key/cnt/mtd`),
    lists (`egi_cre_lst/arr`, `egi_add/del/rel_lst`), `egi_exp_dmp`/`egi_imp_dmp` (dump export/import), `egi_syn_cch`, `egi_get_ver/err`.
    `egi_cre_wks` takes a page size of 0x1000/0x2000/0x4000/0x8000 (default 0x1000) and a block size of 0x200, so the format is page-based.
  - **`iodrv.dll`**: file I/O shim (`f_open/read/write/seek/...`) plus in-memory variants (`m_*`).
  - Since `egi.dll` runs under Wine, it can serve as an **oracle** for reading and writing reference databases.

## Binary
- `Engine.app/Contents/MacOS/Engine`: Mach-O i386, about 10 MB, JUCE framework. C++ symbols are **not stripped**.
- Developer paths found: `/Volumes/Document/engine/JS01/JS01/...`, `MusicManager/Filsine/NFSLIB/mac/10.5/libNFSAll.a`.

## Subsystems (from symbols)
| Area | Symbols / strings |
|---|---|
| Database "EGI" | `egi_cre_idx`, `egi_get_dat`, `egi_exe_cur`, `egi_cre_wks`, `EGI_CACHE_SIZE_{BDB,IDB,MDB,ODB,PDB}`, `edt_*_idx_export`, "database V2" |
| Crate/Playlist files | `crate.dcl`, `.CRATE`, `.dpl`, `CrateFileReader/Writer`, `PlayerCrateFile`, `PlayerPlaylistFile` |
| Imports | Serato (`SeratoDB::SeratoCrate`, `.crate`, `SubCrates/`, `SmartCrates/`), iTunes XML, M3U/M3U8, "DDJMM" (Engine Music Manager, Windows only) |
| PC-Link discovery/status | `PlayerLink::DMPlayer`, `DMServer`, `PlayerEmulator`, `NicConnectionMonitor`, `PlayerTimeoutMonitor`, `FilSiNEKiller`, `iBroadcastAddr`, `sendto/recvfrom` |
| NFS server (FilSiNE) | `PortMapperd`, `Mountd`, `NFSDaemon*`, `tkfAddExportListEntry`, `pmap_get_port`, `NFSClient` |
| Drive detection | DiskArbitration (`DARegisterDiskAppearedCallback` …) |

## PC-Link (from the Engine 1.5 user guide)
- Wired LAN only, DHCP router recommended; each player needs a distinct **network ID**.
- The computer shows each player's status: play/pause/cue, network ID and loaded title.
- Players browse the Engine Library on the computer and USB drives attached to it; there is a shared **Hotlist**.
- Folders with 2048 or more subfolders, or 1024 or more tracks, are not shown.

## Database / PlayerLink strings (Engine.exe)
- Folders/files: `egiWork`, `egiSub`, `info.engbk` (backup), `crate.dcl`, `.CRATE`, `.PLAYLIST`, `.HISTORY`, `.RECENT`, `.HOTLIST`,
  `SHRHTHDR.dat` / `SHRHTLST.dat` (shared hotlist), marker `DENONDJ2`.
- Engine writes **`PlayerLink.log`**. Its log lines name the message types: `Link … host=`, `Status : …, USB=, Volume=`, `Window`, `Scroll`,
  `Enter`, `Clear`, `M-info : ofs=`, `HotList : …, order`, `Title : id=`, `SetExport`/`DelExport`, `Time Out`.
  This suggests the PC drives the browse UI on the player (Window/Scroll/Enter), with NFS exports for the files.

## USB Engine Target layout (from a real drive, label DDJ-MUSIC, FAT32)
```
DENONDJ2/
  egiWork/0.egi … 4.egi   EGI database (0.egi = 64 KB workspace header; 1-4 hold indexes)
  .PLAYLIST/<name>.dpl     playlists
  .CRATE/<name>/crate.dcl  crates (sub-crates = nested dirs)
  .HISTORY/History.dpl     last 1000 played (written by player; CRC did not match)
  .RECENT/Recent.dpl       last 100 added
  DDJ_MUSIC/<Artist>/...   audio copied by Engine
```
- **List files (.dpl/.dcl) are decoded**: `u32 count, u32 track_id[count], u32 crc` (LE), where crc = CRC-32/MPEG-2 over the preceding bytes.
  Implemented in `denon_linux/egi/listfile.py`; round-trip is byte-identical on all samples.
- `.egi` files start with magic `35 35`, then u16 file number, u16 2, u16 1. Strings are UTF-16. Index names are visible, e.g. `PTH_MST_sysmt`,
  `ART_MST_sysmt`, `LBL_MST_…`, `FNM_MST_…`, `MSK_MST_…`, `CMM_MST_…`, `ALB_MST_…`, `GNR_MST_…`. One file holds reversed strings, probably the n-gram search index.
- Schema (from `EgiAppli::createMm*Index`): MASTER (M-tree: MUSIC, MUSIC_TITLE, MUSIC_MEMO, MUSIC_ISFILE, GENRE, ARTIST, ALBUM, PATH,
  COMMENT, MUSICKEY, FILENAME, LABEL), BROWSE (B-tree tables: PATH, COMMENT, MUSICKEY, GENRE, ARTIST, ALBUM, BPM, PLAYBACKCOUNT,
  RECORDINGYEAR, DATEADDED, DURATION, TRACKNUMBER, FILENAME, MEMO, LABEL, …), plus SORT and SEARCH indexes.
- The Mac binary statically links the EGI engine with **all 511 internal functions named**: `edt_fm_*` (file/blocks), `edt_bm_*`,
  `edt_cm_*` (cache), `edt_bt_*` (B-tree), `edt_ft_*` (full-text), `edt_ibt_*`, `edt_cur_*`, plus EUC text normalisation.
- Engine is also an **NFS client** (`NFSClientWrapper::NFSMount/NFSGetExport…`). In PC-Link the computer mounts the USB drive
  attached to the player, so the player is an NFS server as well.

## Open questions
- Where on disk the Mac Engine Library lives, and the names of its files.
- EGI file layout.
- PlayerLink UDP ports and packet formats.
- NFS version and quirks.

## Prior art (web search, 2026-12)
- No open-source project targets SC2900/SC3900 PC-Link or the Engine 1.x database.
- Engine 1.5.2 has **no SQLite**. The format that libdjinterop and Mixxx export (Engine Prime / Engine DJ, `m.db`) is a different, later format.
- One forum report (tmotion, Feb 2019, community.enginedj.com/t/11098): USB drives exported by **Engine Prime 1.x in "MCX8000 mode"**
  play on the SC2900 with waveforms, but hot cues and loops are not recognised. So Engine Prime probably still writes a legacy
  (EGI?) database for the MCX8000. Engine Prime 1.6.1 is the last version with MCX8000 export, and it runs on 64-bit OSes. That makes it a second
  reference sample generator and a possible short-term workaround.
- Forum workarounds people use: old Intel Mac, Windows laptop on the LAN for PC-Link, VM, dual boot.
- SC3900 as a MIDI controller in Mixxx: nm2107/mixxx-midi-mappings (not related to library/PC-Link).
- Related work for newer hardware: lesleyxyz/engine-link (Engine OS remote library), DeathCamel58/denon-reverse-engineering,
  Pioneer analogues: Deep Symmetry crate-digger (NFSv2 client), pyrekordbox.
