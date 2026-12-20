"""Compare two music folder listings and locate an Engine library's tracks in them.

Usage: compare_listings.py DIR MAC_MUSIC_PREFIX
  DIR holds mac.tsv and server.tsv (lines: size \t mtime \t ./relative/path, from `find | stat` or os.walk)
  and dump.json (`denon-linux dump --format json`). MAC_MUSIC_PREFIX is the folder the listings start from
  as Engine saw it, e.g. /Users/<name>/Music/. Names are compared NFC-normalised (macOS writes NFD).
Writes one file per category into DIR."""
import collections
import json
import sys
import unicodedata
from pathlib import Path

D = Path(sys.argv[1])
AUDIO = {".mp3", ".m4a", ".mp4", ".aac", ".wav", ".aif", ".aiff", ".flac", ".ogg", ".alac"}
MAC_MUSIC = sys.argv[2].rstrip("/") + "/"


def norm(p: str) -> str:
    return unicodedata.normalize("NFC", p)


def load(name):
    out = {}
    for line in (D / name).read_text(errors="surrogateescape").splitlines():
        try:
            size, mtime, path = line.split("\t", 2)
        except ValueError:
            continue
        out[norm(path[2:])] = (int(size), int(mtime))
    return out


mac, srv = load("mac.tsv"), load("server.tsv")
is_audio = lambda p: Path(p).suffix.lower() in AUDIO
top = lambda p: p.split("/", 1)[0] if "/" in p else "(radice)"
GB = 1e9

def by_name(d):
    m = collections.defaultdict(list)
    for p, (s, _) in d.items():
        m[(Path(p).name.lower(), s)].append(p)
    return m

srv_by_name, mac_by_name = by_name(srv), by_name(mac)

rows = collections.defaultdict(lambda: collections.Counter())
lists = collections.defaultdict(list)
for p in set(mac) | set(srv):
    if not is_audio(p):
        continue
    t = top(p)
    if p in mac and p in srv:
        k = "uguali" if mac[p][0] == srv[p][0] else "dimensione diversa"
        size = mac[p][0]
    elif p in mac:
        moved = srv_by_name.get((Path(p).name.lower(), mac[p][0]))
        k = "solo Mac (ma sul server altrove)" if moved else "solo Mac"
        size = mac[p][0]
    else:
        moved = mac_by_name.get((Path(p).name.lower(), srv[p][0]))
        k = "solo server (ma sul Mac altrove)" if moved else "solo server"
        size = srv[p][0]
    rows[t][k] += 1
    rows[t][k + " GB"] += size
    lists[k].append(p)

kinds = ["uguali", "dimensione diversa", "solo Mac", "solo Mac (ma sul server altrove)", "solo server",
         "solo server (ma sul Mac altrove)"]
tot = collections.Counter()
print(f"{'cartella':34s}" + "".join(f"{k[:22]:>24s}" for k in kinds))
for t in sorted(rows, key=lambda t: -sum(rows[t][k] for k in kinds)):
    print(f"{t[:34]:34s}" + "".join(f"{rows[t][k]:>11d} {rows[t][k + ' GB'] / GB:8.1f} GB " for k in kinds))
    tot.update(rows[t])
print(f"{'TOTALE':34s}" + "".join(f"{tot[k]:>11d} {tot[k + ' GB'] / GB:8.1f} GB " for k in kinds))

# Engine tracks
eng = json.load(open(D / "dump.json"))["tracks"]
ec = collections.Counter()
missing = []
for t in eng:
    path = norm(t["path"])
    if not path.startswith(MAC_MUSIC):
        rel = None
    else:
        rel = path[len(MAC_MUSIC):]
    on_mac = rel in mac if rel else False
    on_srv = rel in srv if rel else False
    if on_mac and on_srv:
        k = "Mac e server, stesso percorso" + ("" if mac[rel][0] == srv[rel][0] else " (dimensione diversa)")
    elif on_mac:
        k = "solo Mac" + (" (sul server altrove)" if srv_by_name.get((Path(rel).name.lower(), mac[rel][0])) else "")
    elif on_srv:
        k = "solo server (sparito dal Mac)"
    else:
        k = "non trovato" if rel else "fuori da ~/Music"
        missing.append(t["path"])
    ec[k] += 1
print("\nTracce di Engine (%d):" % len(eng))
for k, n in ec.most_common():
    print(f"  {n:6d}  {k}")
(D / "engine_missing.txt").write_text("\n".join(missing))
for k in kinds:
    (D / (k.replace(" ", "_").replace("(", "").replace(")", "") + ".txt")).write_text("\n".join(sorted(lists[k])))
