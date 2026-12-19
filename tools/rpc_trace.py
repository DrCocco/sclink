#!/usr/bin/env python3
"""Trace portmapper / mountd / NFSv2 calls in a PC-Link capture (UTF-16LE names decoded).

usage: rpc_trace.py capture.pcap [--all]
Needs tshark. UFCB (prog 0x44264D) is left to tools/ufcb.py.
"""
import struct
import subprocess
import sys

NFS = {0: "NULL", 1: "GETATTR", 2: "SETATTR", 4: "LOOKUP", 5: "READLINK", 6: "READ", 8: "WRITE", 9: "CREATE",
       10: "REMOVE", 11: "RENAME", 13: "MKDIR", 16: "READDIR", 17: "STATFS"}
MNT = {0: "NULL", 1: "MNT", 2: "DUMP", 3: "UMNT", 4: "UMNTALL", 5: "EXPORT"}


def s16(b, o):
    (n,) = struct.unpack_from(">I", b, o)
    return b[o + 4 : o + 4 + n].decode("utf-16-le", "replace"), o + 4 + ((n + 3) & ~3)


def main():
    path = sys.argv[1]
    show_all = "--all" in sys.argv
    out = subprocess.run(
        ["tshark", "-r", path, "-o", "ip.defragment:TRUE", "-Y", "udp && !(udp.port==17485)", "-T", "fields",
         "-e", "frame.number", "-e", "frame.time_relative", "-e", "ip.src", "-e", "ip.dst", "-e", "udp.payload"],
        capture_output=True, text=True).stdout
    xids = {}
    handles = {}
    for line in out.splitlines():
        fn, t, src, dst, p = (line.split("\t") + [""] * 5)[:5]
        d = bytes.fromhex(p)
        if len(d) < 24:
            continue
        xid, mt = struct.unpack_from(">II", d, 0)
        if mt == 0:
            if len(d) < 40:
                continue
            prog, ver, proc = struct.unpack_from(">III", d, 12)
            _, ln = struct.unpack_from(">II", d, 24)
            o = 32 + ln
            _, vl = struct.unpack_from(">II", d, o)
            a = d[o + 8 + vl :]
            xids[xid] = (prog, proc, a)
            desc = None
            if prog == 100000 and proc == 3:
                desc = "PMAP GETPORT prog=%d v%d prot=%d" % struct.unpack_from(">III", a, 0)
            elif prog == 100005:
                desc = "MNT " + MNT.get(proc, str(proc))
                if proc in (1, 3):
                    desc += " " + repr(s16(a, 0)[0])
            elif prog == 100003:
                name = NFS.get(proc, str(proc))
                fh = handles.get(a[:32], a[:32].hex()[:12])
                if proc in (4, 9, 10, 13):
                    desc = f"NFS {name} {fh}/{s16(a, 32)[0]}"
                elif proc == 6:
                    off, cnt = struct.unpack_from(">II", a, 32)
                    desc = f"NFS READ {fh} off={off} n={cnt}" if show_all or off == 0 else None
                elif proc == 8:
                    _, off, _, n = struct.unpack_from(">IIII", a, 32)
                    desc = f"NFS WRITE {fh} off={off} n={n} data={a[52:52 + min(n, 48)].hex()}"
                elif proc == 2:
                    desc = f"NFS SETATTR {fh} attrs={a[32:64].hex()}"
                else:
                    desc = f"NFS {name} {fh}"
            if desc:
                print(fn, t[:8], src, "->", dst, desc)
        else:
            prog, proc, a = xids.get(xid, (None, None, b""))
            if prog == 100003 and proc in (4, 9) and len(d) >= 60:
                st = struct.unpack_from(">I", d, 24)[0]
                if st == 0:
                    handles[d[28:60]] = repr(s16(a, 32)[0])
            if prog == 100005 and proc == 1 and len(d) >= 60:
                handles[d[28:60]] = "<mnt>"
            if prog == 100000 and proc == 3:
                print(fn, t[:8], src, "->", dst, "  port", struct.unpack_from(">I", d, 24)[0])


if __name__ == "__main__":
    main()
