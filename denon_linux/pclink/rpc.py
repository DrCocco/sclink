"""Minimal ONC RPC (RFC 5531) over UDP + XDR helpers, as used by the FilSiNE stack in Denon players."""
from __future__ import annotations

import struct
from dataclasses import dataclass

CALL, REPLY = 0, 1
SUCCESS, PROG_UNAVAIL, PROC_UNAVAIL, GARBAGE_ARGS = 0, 1, 3, 4


@dataclass
class Call:
    xid: int
    prog: int
    vers: int
    proc: int
    args: bytes


def parse_call(d: bytes) -> Call | None:
    if len(d) < 40:
        return None
    xid, mtype, rpcvers, prog, vers, proc = struct.unpack_from(">6I", d, 0)
    if mtype != CALL or rpcvers != 2:
        return None
    _, clen = struct.unpack_from(">II", d, 24)
    o = 32 + ((clen + 3) & ~3)
    _, vlen = struct.unpack_from(">II", d, o)
    o += 8 + ((vlen + 3) & ~3)
    return Call(xid, prog, vers, proc, d[o:])


def reply(xid: int, body: bytes = b"", stat: int = SUCCESS) -> bytes:
    # accepted reply, AUTH_NULL verifier
    return struct.pack(">6I", xid, REPLY, 0, 0, 0, stat) + body


class Unpacker:
    def __init__(self, data: bytes):
        self.d = data
        self.o = 0

    def u32(self) -> int:
        (v,) = struct.unpack_from(">I", self.d, self.o)
        self.o += 4
        return v

    def fixed(self, n: int) -> bytes:
        v = self.d[self.o : self.o + n]
        self.o += (n + 3) & ~3
        return v

    def opaque(self) -> bytes:
        return self.fixed(self.u32())

    def utf16(self) -> str:
        return self.opaque().decode("utf-16-le", "replace").rstrip("\x00")


def p32(*v: int) -> bytes:
    return struct.pack(f">{len(v)}I", *v)


def popaque(b: bytes) -> bytes:
    return p32(len(b)) + b + b"\x00" * ((-len(b)) % 4)


def putf16(s: str) -> bytes:
    """Strings in the FilSiNE NFS/mount protocol are UTF-16LE, without terminator."""
    return popaque(s.encode("utf-16-le"))


def pascii(s: str) -> bytes:
    return popaque(s.encode("ascii"))
