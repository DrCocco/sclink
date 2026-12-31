"""sclink: Linux bridge for Denon DJ SC2900/SC3900 players (Engine 1.x): PC-Link server, Mixxx import, Engine library tools."""
from __future__ import annotations

import argparse
import os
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


def _itunes_skip(args) -> list[str]:
    from .mixxx.importer import DEFAULT_ITUNES_SKIP

    skip = list(DEFAULT_ITUNES_SKIP) + args.itunes_skip
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "sclink" / "itunes-skip.txt"
    if cfg.is_file():
        skip += [l.strip() for l in cfg.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]
    return skip


def cmd_import_mixxx(args) -> int:
    from .mixxx.importer import run_import

    path_map = []
    for m in args.map or []:
        old, sep, new = m.partition("=")
        if not sep:
            print(f"bad --map {m!r}, expected OLD=NEW", file=sys.stderr)
            return 2
        path_map.append((old, new))
    only = set(args.only) if args.only else None
    r = run_import(
        args.source,
        Path(args.db) if args.db else None,
        path_map,
        only,
        playlists=not args.no_playlists,
        crates=not args.no_crates,
        overwrite_cues=args.overwrite_cues,
        dry_run=args.dry_run,
        itunes_xml=Path(args.itunes).expanduser() if args.itunes else None,
        itunes_skip=_itunes_skip(args),
        import_bpm=not args.no_bpm,
    )
    print(
        f"{'[dry run] ' if args.dry_run else ''}matched {r.matched} tracks ({r.fuzzy} by name), "
        f"{r.playlists} playlists, {r.crates} crates, {r.cues} hot cues/loops on {r.tracks_with_cues} tracks, "
        f"{r.playcounts} play counts updated, {r.bpm_grids} BPM grids from Engine "
        f"({r.bpm_kept} analysed by Mixxx kept)"
        + (f"; {r.already} playlists/crates already in Mixxx left as they are" if r.already else "")
    )
    if args.itunes:
        print(f"iTunes: {r.itunes_playlists} playlists imported, {r.itunes_same} identical to Engine ones skipped, "
              f"{len(r.itunes_skipped)} skipped by name: {', '.join(r.itunes_skipped)}")
    if r.unmatched:
        print(f"{len(r.unmatched)} tracks referenced by imported lists not found in Mixxx, e.g.:", file=sys.stderr)
        for u in r.unmatched[:10]:
            print("   ", u, file=sys.stderr)
    return 0


def cmd_pclink_serve(args) -> int:
    import asyncio
    import logging

    from .pclink.server import PcLinkServer
    from .pclink.ufcb import default_state_dir

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    srv = PcLinkServer(
        [Path(r).expanduser() for r in args.root],
        Path(args.state_dir).expanduser() if args.state_dir else default_state_dir(),
        bind=args.bind,
        allow=args.allow,
        mixxx_db=Path(args.mixxx_db) if args.mixxx_db else None,
        ui_port=args.ui_port,
        ui_lan=args.ui_lan,
    )
    try:
        asyncio.run(srv.run())
    except KeyboardInterrupt:
        pass
    return 0


def cmd_pclink_load(args) -> int:
    from .pclink.server import send_control

    r = send_control({"cmd": "load", "path": str(Path(args.file).expanduser().resolve()), "player": args.player,
                      "force": args.force})
    if not r.get("ok"):
        print("error:", r.get("error"), file=sys.stderr)
        return 1
    print(f"sent '{r['title']}' to player(s) {r['players']}")
    return 0


def cmd_pclink_status(args) -> int:
    from .pclink.server import send_control

    r = send_control({"cmd": "status"})
    for p in r.get("players", []):
        print(p)
    if not r.get("players"):
        print("no players yet")
    return 0


def cmd_suggest_cache(args) -> int:
    import time as _time

    from .pclink.browser import Library
    from .pclink.suggest import LastFm, cache_dir, lastfm_key

    key = lastfm_key()
    lib = Library([Path(r).expanduser() for r in args.root], Path(args.mixxx_db).expanduser() if args.mixxx_db else None)
    lf = LastFm(key, cache_dir() / "lastfm.sqlite")
    tracks = [t for t in lib.all_tracks() if t.artist]
    if args.limit:
        tracks = tracks[: args.limit]
    queued = 0
    for t in tracks:
        wants = [lf.want("artist.getsimilar", t.artist, hint=t.title)]
        if lf.source == "Last.fm" or args.tracks:
            wants.append(lf.want("track.getsimilar", t.artist, t.title))
        queued += wants.count("fetching")
    per = 0.35 if lf.source == "Last.fm" else 2.2
    print(f"{len(tracks)} tracks, {queued} {lf.source} requests to make (about {queued * per / 60:.0f} min); "
          "stop with Ctrl+C and run again later to continue")
    total = queued
    while lf.busy():
        left = lf.jobs.qsize()
        print(f"\r{total - left}/{total}", end="", flush=True)
        if _time.time() < lf.offline_until - 70:  # unreachable (a short busy pause is waited out)
            print(f"\n{lf.source} unreachable, stopping; run again later to continue", file=sys.stderr)
            return 1
        _time.sleep(2)
    print(f"\rdone: cache in {cache_dir() / 'lastfm.sqlite'}")
    return 0


def cmd_memo(args) -> int:
    import os
    import shutil
    from concurrent.futures import ProcessPoolExecutor, as_completed

    from . import memogen

    if not shutil.which("ffmpeg"):
        print("ffmpeg is needed (it decodes the audio for the waveform)", file=sys.stderr)
        return 1
    db = Path(args.mixxx_db).expanduser() if args.mixxx_db else Path.home() / ".mixxx" / "mixxxdb.sqlite"
    reg = memogen.Registry(Path.home() / ".local" / "share" / "sclink" / "memos-written.json")
    jobs, st = memogen.plan([Path(r).expanduser().resolve() for r in args.root], db,
                            redo=reg.paths if args.redo else set(), match=args.match or "",
                            exclude=tuple(args.exclude or ()), max_minutes=args.max_minutes)
    if args.crate:
        from datetime import datetime

        from .mixxx.importer import mixxx_running

        if mixxx_running():
            print("Mixxx is running: close it to write the crate", file=sys.stderr)
            return 1
        import sqlite3 as _sq

        backup = db.with_name(db.name + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        src, dst = _sq.connect(f"file:{db}?mode=ro", uri=True), _sq.connect(backup)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        n = memogen.set_crate(db, args.crate, st["pending"])
        print(f"crate \"{args.crate}\" in Mixxx: {n} tracks to analyse (backup: {backup.name}). In Mixxx open it, "
              "select all (Ctrl+A), right click → Analyze; then run this again")
        if not args.dry_run:
            print("(--crate only fills the crate: add --dry-run to be explicit, or run without --crate to write files)")
        return 0
    if args.limit:
        jobs = jobs[: args.limit]
    print(f"{st['tracks']} tracks: {st['have']} already have the analysis file, {st['todo']} can get one now")
    skipped = st["tag_bpm"] + st["no_bpm"] + st["not_in_mixxx"]
    if skipped:
        print(f"{skipped} skipped, the player analyses them itself: not analysed by Mixxx "
              f"({st['tag_bpm']} with a BPM from the tag only, {st['no_bpm']} without BPM, "
              f"{st['not_in_mixxx']} not in Mixxx). Analyse them in Mixxx and run this again.")
    if st["long"]:
        print(f"{st['long']} longer than {args.max_minutes:g} minutes left to the player (mixes, live sets)")
    if st["rate"]:
        print(f"{len(st['rate'])} not at 44.1 kHz, which the players cannot play (convert them to load them):")
        for path, sr in st["rate"][:10]:
            print(f"   {sr} Hz  {path}")
        if len(st["rate"]) > 10:
            print(f"   … and {len(st['rate']) - 10} more")
    if args.dry_run or not jobs:
        for j in jobs[:20]:
            print("  ", j.path)
        if len(jobs) > 20:
            print(f"   … and {len(jobs) - 20} more")
        return 0
    done = failed = 0
    workers = args.jobs or max(1, (os.cpu_count() or 2) // 2)
    try:
        with ProcessPoolExecutor(workers) as ex:
            futs = {ex.submit(memogen.write, j): j for j in jobs}
            for f in as_completed(futs):
                j = futs[f]
                try:
                    f.result()
                    reg.add(j.memo)
                    done += 1
                except Exception as e:
                    failed += 1
                    print(f"\n{j.path}: {e}", file=sys.stderr)
                print(f"\r{done + failed}/{len(jobs)}", end="", flush=True)
                if done % 50 == 0:
                    reg.save()
    except KeyboardInterrupt:
        print("\nstopped; run again to continue", file=sys.stderr)
    finally:
        reg.save()
    print(f"\n{done} written, {failed} failed")
    return 1 if failed else 0


def cmd_energy(args) -> int:
    import os
    import shutil
    from concurrent.futures import ProcessPoolExecutor

    from . import energy

    if not shutil.which("ffmpeg"):
        print("ffmpeg is needed (it decodes the audio)", file=sys.stderr)
        return 1
    store = energy.Store()
    items = energy.todo([Path(r).expanduser().resolve() for r in args.root], store, tuple(args.exclude or ()))
    if args.limit:
        items = items[: args.limit]
    workers = args.jobs or max(1, (os.cpu_count() or 2) * 3 // 4)
    print(f"{len(items)} tracks to analyse ({workers} at once); stop with Ctrl+C and run again to continue")
    done = failed = 0
    try:
        with ProcessPoolExecutor(workers) as ex:
            for path, size, mtime, f, err in ex.map(energy.work, items, chunksize=4):
                store.put(path, size, mtime, f)
                done += 1
                if err:
                    failed += 1
                if done % 20 == 0 or done == len(items):
                    print(f"\r{done}/{len(items)}", end="", flush=True)
    except KeyboardInterrupt:
        print("\nstopped; run again to continue", file=sys.stderr)
        return 1
    print(f"\n{done} analysed, {failed} unreadable; energy levels: {len(store.all())} tracks "
          "(the web UI picks them up by itself)")
    return 0


def cmd_styles(args) -> int:
    import time as _time

    from . import styles
    from .pclink.browser import Library
    from .pclink.suggest import family

    tok = styles.token()
    if not tok:
        print("No Discogs token: make one at https://www.discogs.com/settings/developers and save it in "
              "~/.config/sclink/discogs.token", file=sys.stderr)
        return 1
    lib = Library([Path(r).expanduser() for r in args.root], Path(args.mixxx_db).expanduser() if args.mixxx_db else None)
    cache = styles.Cache()
    have = {k for k, b in cache.all().items() if b.get("v") == styles.VERSION}
    seen, todo = set(), []
    excl = [e.lower() for e in args.exclude or ()]
    for t in lib.all_tracks():
        artist, title = t.artist, t.title
        if not title or any(e in t.path.lower() for e in excl):
            continue
        fam = family(t.genre)
        if not args.all and fam not in (None, "electronic", "house", "techno", "disco", "dancepop", "trance", "dnb",
                                         "chill"):
            continue  # pop, rock, jazz…: the genre tag is enough
        k = cache.key(artist, title)
        if k in have or k in seen:
            continue
        seen.add(k)
        todo.append((artist, title))
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(todo)} tracks to look up on Discogs (about {len(todo) * styles.SPACING / 3600:.1f} h); "
          "stop with Ctrl+C and run again to continue")
    found = 0
    try:
        for i, (artist, title) in enumerate(todo, 1):
            t0 = _time.time()
            for attempt in range(5):
                try:
                    body = styles.search(tok, artist, title)
                    break
                except styles.RateLimited:
                    _time.sleep(30)
                except OSError as e:
                    print(f"\nDiscogs unreachable ({e}); run again later to continue", file=sys.stderr)
                    return 1
            else:
                continue
            cache.put(artist, title, body)
            found += bool(body["styles"])
            print(f"\r{i}/{len(todo)}, {found} with styles", end="", flush=True)
            _time.sleep(max(0.0, styles.SPACING - (_time.time() - t0)))
    except KeyboardInterrupt:
        print("\nstopped; run again to continue", file=sys.stderr)
        return 1
    print(f"\ndone: {found} of {len(todo)} found on Discogs")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sclink", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sg = sub.add_parser("suggest-cache", help="fetch Last.fm similar tracks/artists for the whole library ahead "
                                                "of time, so suggestions work at a gig without internet")
    sg.add_argument("--root", action="append", required=True, help="music folder shared with the players (repeatable)")
    sg.add_argument("--mixxx-db", help="Mixxx database (default ~/.mixxx/mixxxdb.sqlite)")
    sg.add_argument("--limit", type=int, default=0, help="stop after this many tracks (0 = all)")
    sg.add_argument("--tracks", action="store_true", help="with ListenBrainz, also similar tracks for every track "
                    "(slow: ~3 s a track; by default only artists are cached ahead, tracks when they are loaded)")
    sg.set_defaults(func=cmd_suggest_cache)

    d = sub.add_parser("dump", help="dump an Engine 1.x library (USB drive or folder containing DENONDJ2)")
    d.add_argument("source", help="drive mount point or DENONDJ2 folder")
    d.add_argument("--format", choices=["summary", "json", "m3u"], default="summary")
    d.add_argument("--out", help="output file (json) or directory (m3u)")
    d.add_argument("--base", help="prefix for track paths in m3u (default: the drive root)")
    d.set_defaults(func=cmd_dump)

    im = sub.add_parser("import-mixxx", help="import Engine playlists, crates, cues and play counts into Mixxx")
    im.add_argument("source", help="drive mount point or folder containing DENONDJ2")
    im.add_argument("--map", action="append", metavar="OLD=NEW", help="rewrite track path prefixes (repeatable)")
    im.add_argument("--only", action="append", metavar="NAME", help="import only these playlists/crates (repeatable)")
    im.add_argument("--db", help="Mixxx database (default ~/.mixxx/mixxxdb.sqlite)")
    im.add_argument("--no-playlists", action="store_true")
    im.add_argument("--no-crates", action="store_true")
    im.add_argument("--overwrite-cues", action="store_true", help="replace cues already set in Mixxx")
    im.add_argument("--itunes", metavar="XML", help="also import playlists from this iTunes Music Library.xml")
    im.add_argument("--itunes-skip", action="append", default=[], metavar="REGEX",
                    help="also skip iTunes playlists whose name matches (repeatable); the defaults skip On-The-Go, "
                         "Purchased and unnamed playlists, and one regex per line is read from "
                         "~/.config/sclink/itunes-skip.txt")
    im.add_argument("--no-bpm", action="store_true", help="do not write Engine BPM/beat grids")
    im.add_argument("--dry-run", action="store_true")
    im.set_defaults(func=cmd_import_mixxx)

    pl = sub.add_parser("pclink", help="PC-Link server for SC2900/SC3900 players")
    plsub = pl.add_subparsers(dest="pcmd", required=True)
    sv = plsub.add_parser("serve", help="run the server (players link to this computer)")
    sv.add_argument("--root", action="append", required=True, help="music folder to share (repeatable)")
    sv.add_argument("--state-dir", help="writable folder for the shared hot list")
    sv.add_argument("--bind", default="0.0.0.0", help="address to listen on (default: all)")
    sv.add_argument("--allow", action="append", metavar="CIDR",
                    help="networks the players are on; packets from elsewhere are ignored "
                         "(repeatable; default 169.254.0.0/16, the link-local network the players use)")
    sv.add_argument("--mixxx-db", help="Mixxx database for track metadata")
    sv.add_argument("--ui-port", type=int, default=8477, help="web UI port on localhost (0 = off)")
    sv.add_argument("--ui-lan", action="store_true",
                    help="also share the now playing page (read-only) with other computers, e.g. one running OBS")
    sv.add_argument("-v", "--verbose", action="store_true")
    sv.set_defaults(func=cmd_pclink_serve)
    ld = plsub.add_parser("load", help="load a file on a linked player")
    ld.add_argument("file")
    ld.add_argument("--player", type=int, help="player number (default: all linked players)")
    ld.add_argument("--force", action="store_true", help="load even if the player is playing")
    ld.set_defaults(func=cmd_pclink_load)
    rl = plsub.add_parser("reload", help="reload library and browser code without stopping playback")
    rl.set_defaults(func=lambda a: (print(__import__("sclink.pclink.server", fromlist=["x"]).send_control(
        {"cmd": "reload"})), 0)[1])
    st = plsub.add_parser("status", help="show linked players")
    st.set_defaults(func=cmd_pclink_status)

    mm = sub.add_parser("memo", help="write the analysis files the players read (.DDJMEMO: beat grid, cue, "
                                     "waveform, cover) for tracks Engine never analysed, from Mixxx's analysis")
    mm.add_argument("--root", action="append", required=True, help="music folder (repeatable)")
    mm.add_argument("--mixxx-db", help="Mixxx database (default ~/.mixxx/mixxxdb.sqlite)")
    mm.add_argument("--dry-run", action="store_true", help="only count and list, write nothing")
    mm.add_argument("--match", help="only tracks whose path contains this text")
    mm.add_argument("--exclude", action="append", help="leave out paths containing this text (repeatable), "
                    "e.g. sample packs")
    mm.add_argument("--crate", metavar="NAME", help="put the tracks Mixxx still has to analyse in this Mixxx crate "
                    "(created or replaced; Mixxx must be closed) and write nothing else")
    mm.add_argument("--max-minutes", type=float, default=15, help="leave out longer tracks: mixes and live sets "
                    "drift in tempo, the player follows them better itself (default 15; 0 = no limit)")
    mm.add_argument("--limit", type=int, default=0, help="at most this many tracks")
    mm.add_argument("--redo", action="store_true", help="also rewrite the files sclink wrote before "
                    "(e.g. after changing cues in Mixxx); files written by Engine are never touched")
    mm.add_argument("--jobs", type=int, default=0, help="tracks analysed at once (default: half the CPU cores)")
    mm.set_defaults(func=cmd_memo)

    en = sub.add_parser("energy", help="analyse the energy (1-5) of every track, for the web UI and suggestions")
    en.add_argument("--root", action="append", required=True, help="music folder (repeatable)")
    en.add_argument("--exclude", action="append", help="leave out paths containing this text (repeatable)")
    en.add_argument("--limit", type=int, default=0, help="at most this many tracks")
    en.add_argument("--jobs", type=int, default=0, help="tracks analysed at once (default: 3/4 of the CPU cores)")
    en.set_defaults(func=cmd_energy)

    sy = sub.add_parser("styles", help="look up the Discogs styles of the tracks (needs a Discogs token), so "
                                        "suggestions keep to a style")
    sy.add_argument("--root", action="append", required=True, help="music folder shared with the players (repeatable)")
    sy.add_argument("--mixxx-db", help="Mixxx database (default ~/.mixxx/mixxxdb.sqlite)")
    sy.add_argument("--exclude", action="append", help="leave out paths containing this text (repeatable)")
    sy.add_argument("--all", action="store_true", help="every track, not only electronic music and tracks "
                    "without a genre")
    sy.add_argument("--limit", type=int, default=0, help="at most this many tracks")
    sy.set_defaults(func=cmd_styles)

    for name, help_ in (
        ("export-usb", "build an Engine Target on a USB drive from Mixxx (TODO)"),
    ):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(func=lambda a, n=name: (print(f"'{n}' not implemented yet", file=sys.stderr), 1)[1])

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
