"""denon-linux: bridge between Linux and Denon DJ SC2900/SC3900 players."""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict
from pathlib import Path


def _safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "unnamed"


def cmd_dump(args) -> int:
    from .egi.library import Library

    lib = Library.open(args.source)
    base = Path(args.base) if args.base else lib.root

    lists = [("playlist", p) for p in lib.playlists] + [("crate", c) for c in lib.crates]
    if lib.history:
        lists.append(("history", lib.history))
    if lib.recent:
        lists.append(("recent", lib.recent))

    print(f"{len(lib.tracks)} tracks, {len(lib.playlists)} playlists, {len(lib.crates)} crates", file=sys.stderr)

    if args.format == "summary":
        for kind, tl in lists:
            found, missing = lib.resolve(tl)
            flag = "" if not missing else f"  ({len(missing)} missing ids)"
            print(f"{kind:8} {tl.name}: {len(found)} tracks{flag}")
        return 0

    if args.format == "json":
        def track_dict(t):
            d = asdict(t)
            d.pop("raw")
            d["path"] = t.path
            d["date_added"] = t.date_added.isoformat() if t.date_added else None
            return d

        out = {
            "tracks": [track_dict(t) for t in sorted(lib.tracks.values(), key=lambda t: t.id)],
            "lists": [
                {"kind": k, "name": tl.name, "track_ids": tl.track_ids, "crc_ok": tl.crc_ok} for k, tl in lists
            ],
        }
        text = json.dumps(out, ensure_ascii=False, indent=1)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        else:
            print(text)
        return 0

    # m3u
    if not args.out:
        print("--out DIR is required for m3u", file=sys.stderr)
        return 2
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    for kind, tl in lists:
        found, missing = lib.resolve(tl)
        sub = outdir / kind
        sub.mkdir(exist_ok=True)
        lines = ["#EXTM3U", f"#PLAYLIST:{tl.name}"]
        for t in found:
            lines.append(f"#EXTINF:{t.duration or -1},{t.artist} - {t.title}")
            lines.append(str(base / t.path))
        (sub / f"{_safe_name(tl.name.replace('/', ' - '))}.m3u8").write_text("\n".join(lines) + "\n", encoding="utf-8")
        if missing:
            print(f"warning: {kind} '{tl.name}': {len(missing)} ids not in database", file=sys.stderr)
    print(f"wrote {len(lists)} lists to {outdir}", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="denon-linux", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dump", help="dump an Engine 1.x library (USB drive or folder containing DENONDJ2)")
    d.add_argument("source", help="drive mount point or DENONDJ2 folder")
    d.add_argument("--format", choices=["summary", "json", "m3u"], default="summary")
    d.add_argument("--out", help="output file (json) or directory (m3u)")
    d.add_argument("--base", help="prefix for track paths in m3u (default: the drive root)")
    d.set_defaults(func=cmd_dump)

    for name, help_ in (
        ("import-engine", "import Engine playlists/crates into Mixxx (TODO)"),
        ("export-usb", "build an Engine Target on a USB drive from Mixxx (TODO)"),
        ("pclink", "PC-Link server for SC2900/SC3900 (TODO)"),
    ):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(func=lambda a, n=name: (print(f"'{n}' not implemented yet", file=sys.stderr), 1)[1])

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
