from __future__ import print_function
# Hash of the audio payload only (tags skipped). Python 2.7 and 3 compatible.
# Reads a JSON list of paths from the PATHS variable (prepended by the caller) or from argv[1] (file of paths).
# Prints: md5 \t audio_bytes \t kind \t path
import hashlib
import json
import struct
import sys


def mp3_range(f, size):
    start, end = 0, size
    f.seek(0)
    h = f.read(10)
    while len(h) == 10 and h[:3] == b"ID3":
        b = bytearray(h[6:10])
        n = (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]
        start += 10 + n + (10 if bytearray(h)[5] & 0x10 else 0)
        f.seek(start)
        h = f.read(10)
    if end - start >= 128:
        f.seek(end - 128)
        if f.read(3) == b"TAG":
            end -= 128
    if end - start >= 32:
        f.seek(end - 32)
        ft = f.read(32)
        if ft[:8] == b"APETAGEX":
            n, flags = struct.unpack("<II", ft[12:20])
            end -= n + (32 if flags & 0x80000000 else 0)
    return [(start, end)]


def atoms(f, start, end):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            break
        n, typ = struct.unpack(">I4s", h)
        hdr = 8
        if n == 1:
            n = struct.unpack(">Q", f.read(8))[0]
            hdr = 16
        elif n == 0:
            n = end - pos
        if n < hdr:
            break
        yield typ, pos + hdr, pos + n
        pos += n


def mp4_range(f, size):
    r = [(a, b) for typ, a, b in atoms(f, 0, size) if typ == b"mdat"]
    return r or [(0, size)]


def chunks(f, start, end, fmt):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        h = f.read(8)
        if len(h) < 8:
            break
        typ, n = struct.unpack(fmt + "4sI", h)
        yield typ, pos + 8, min(pos + 8 + n, end)
        pos += 8 + n + (n & 1)


def riff_range(f, size):
    f.seek(0)
    h = f.read(12)
    if h[:4] == b"RIFF":
        r = [(a, b) for t, a, b in chunks(f, 12, size, "<") if t == b"data"]
    elif h[:4] == b"FORM":
        r = [(a + 8, b) for t, a, b in chunks(f, 12, size, ">") if t == b"SSND"]
    else:
        r = []
    return r or [(0, size)]


def audio_hash(path):
    low = path.lower()
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        if low.endswith(".mp3"):
            kind, rng = "mp3", mp3_range(f, size)
        elif low.endswith((".m4a", ".mp4", ".aac", ".alac")):
            kind, rng = "mp4", mp4_range(f, size)
        elif low.endswith((".wav", ".aif", ".aiff")):
            kind, rng = "pcm", riff_range(f, size)
        else:
            kind, rng = "file", [(0, size)]
        m = hashlib.md5()
        total = 0
        for a, b in rng:
            f.seek(a)
            left = b - a
            total += left
            while left > 0:
                buf = f.read(min(left, 1 << 20))
                if not buf:
                    break
                m.update(buf)
                left -= len(buf)
    return m.hexdigest(), total, kind


def main(paths):
    for p in paths:
        try:
            h, n, k = audio_hash(p)
        except Exception as e:
            h, n, k = "ERR", 0, str(e).replace("\t", " ")
        line = "%s\t%d\t%s\t%s" % (h, n, k, p)
        if sys.version_info[0] < 3 and isinstance(line, unicode):  # noqa: F821
            line = line.encode("utf-8")
        sys.stdout.write(line + "\n") if sys.version_info[0] < 3 else print(line, flush=True)


if __name__ == "__main__":
    try:
        PATHS  # noqa: F821  (prepended by the caller)
    except NameError:
        PATHS = open(sys.argv[1]).read().splitlines()
    main(PATHS)
