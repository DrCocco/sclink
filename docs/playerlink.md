# PC-Link / PlayerLink protocol

## Network
- Isolated switch, IPv4 link-local addresses (169.254.0.0/16, no DHCP).
- Linux setup: NetworkManager profile `denon-lan` on the Ethernet port with `ipv4.method link-local`, `never-default`.
- SC2900 seen at 169.254.97.112, MAC 00:05:cd:xx:xx:xx (00:05:cd = D&M Holdings).

## Services on the player (probed read-only on 2026-12-19)
The FilSiNE portmapper listens on **UDP 17484 (0x444c)**, not on 111. PMAP DUMP:

| program | ver | proto | port | notes |
|---|---|---|---|---|
| 0x44264D (4466253, ASCII "D&M") | 1 | udp | 17485 (0x444d) | PlayerLink command channel ("UFCB" in Engine: `_tkfUFCBd`) |
| 100003 NFS | 2 | udp | 2049 | |
| 100005 mountd | 1 | udp | 4321 | |
| 100000 portmapper | 2 | udp | 17484 | |

MOUNTPROC_EXPORT returns a single export `"/A/"` **encoded as UTF-16LE** (`2f 00 41 00 2f 00`), restricted to
`169.254.097.112/255.255.000.000`. Path names are UTF-16, as on Pioneer CDJs, so the Linux kernel NFS client cannot be used.
A userspace NFSv2 client is needed (Engine has one: `NFSClientWrapper`, `FilsineBridge::nfsMount`).

## Discovery (observed 2026-12-19, Linux listener with firewall open)
While looking for a computer, the player **broadcasts about once a second** to UDP **17484** an ONC RPC call
`PMAP_GETPORT` (prog 100000 v2 proc 3) with AUTH_UNIX credentials (machinename empty, uid/gid 0). The args are
`prog=100005 (mountd), vers=1, prot=17 (UDP), port=0`. Source port: 49153/49155. Sample:
```
74 63 ea 65 00000000 00000002 000186a0 00000002 00000003   xid CALL rpc2 PMAP v2 GETPORT
00000001 00000014 f0ef8933 00000000 00000000 00000000 00000000   AUTH_UNIX (stamp, "", uid 0, gid 0, 0 gids)
00000000 00000000                                                 verf AUTH_NULL
000186a5 00000001 00000011 00000000                               mountd v1 udp
```
Any host that answers presumably becomes a PC-Link computer. The answer is the mountd port, after which the player mounts the computer's export.

## Engine (computer side), from the Mac binary
Engine runs the same FilSiNE stack: `_tkfStartPortMapper` (UDP 17484), `_tkfUFCBd` (UDP 17485), `_tkfNFSd` (UDP 2049),
`_tkfMntd` (mountd, port from config). This lets players mount the computer's library.
PlayerLink handlers: `DMServer::userCb_{Link,Status,Window,Scroll,Enter,Clear,MusicInfo,HotList,Title}`, `makeRpcStatus1`,
`calculateCheckSum`, `DMPlayer::{autoLink,sendMusic,sendMusicPath,mountExportPath}`.

## Session flow (samples/pclink.pcap: Mac 169.254.36.86 running Engine, SC2900 169.254.97.112)
1. Player → broadcast 169.254.255.255:17484 `PMAP_GETPORT(mountd v1 udp)`. Engine answers with its mountd port (42039 = 0xa437, dynamic).
2. Player → mountd `EXPORT` → Engine returns `/Users/Shared/DENONDJ2` (UTF-16LE) for group `169.254.36.86/255.255.0.0`.
   **On the Mac the Engine Library lives in `/Users/Shared/DENONDJ2`.**
3. Player → `PMAP_GETPORT(nfs v2 udp)` → 2049. Player → mountd `MNT /Users/Shared/DENONDJ2` → file handle.
4. Player → UFCB (prog 0x44264D v1 proc 1, UDP 17485) `Link`. Then a steady loop of `Status` every ~50 ms, plus UI commands.
5. Player reads `SHRHTHDR.dat` / `SHRHTLST.dat` (shared hotlist) from the export root over NFS.
6. To load a track, the player looks it up by absolute path from the root handle, for example
   `/Users/<user>/Music/iTunes/iTunes Music/Sister Nancy/One, Two/`. It reads the sidecar
   **`.DDJMEMO/06 Bam Bam.mac`** (about 25 KB, probably cues, beat grid and waveform), then streams `06 Bam Bam.m4a` with 8 KB NFS READs.

### UFCB message body (after the RPC header; big-endian XDR framing)
`u16 0x0002, u16 cmd, u32 len, payload[len]`. The commands are from `DMServer::cmdToStr`:

| cmd | name | player → PC payload example | notes |
|---|---|---|---|
| 1 | Link | `10 00 00 aa  a9fe6170 a9fe2456 01000000` | player IP, PC IP |
| 2 | Status | `18 00 00 18 00…` (24 B) | sent about every 50 ms; Engine logs "Status : %2, 楽曲確定 (track confirmed):%3, USB=%4, Volume=%5" |
| 3 | Window | | |
| 4 | Scroll | `08 00 00 09 01 00 00 00` / `08 00 00 08 00 00 00 00` | up/down |
| 5 | Enter | | |
| 6 | Clear | | |
| 7 | MusicInfo | `08 00 00 0b 00 00 03 00` | reply carries 0x52 bytes with UTF-16 text (display rows) |
| 8 | HotList | `08 00 00 0d 00 05 00 00` | |
| 9 | Title | `08 00 00 0a 02 00 00 00` | |

The PC reply body echoes `00 02 00 <cmd>`, a length, then an inner header `01 00 01 00 <len> 00 00 <seq> 00 00 08 00 …`
with an incrementing sequence byte. Payload fields are little-endian; the outer framing is big-endian.
Tool: `tools/ufcb.py` (input: `tshark -T fields -e frame.number -e frame.time_relative -e ip.src -e udp.srcport -e udp.dstport -e udp.payload`).

## TODO
- Decode every payload field (decompile `DMServer::userCb_*`, `makeResponse`, `makeRpcStatus1`).
- `.DDJMEMO/*.mac` sidecar format.
- Decode the UFCB RPC procedures and arguments (decompile `_tkfUFCBd`, `DMServer::userCbMain`).
