# sclink

**Keep your Denon DJ SC2900 / SC3900 media players alive on Linux.**

The SC2900 and SC3900 were built around *Engine 1.x*, Denon's library software for macOS and Windows. Engine 1.5.2
was the last release: it is a 32-bit application, so it no longer runs on current macOS, and nothing replaced it for
these players. sclink is an independent reimplementation of the parts the players need, so that a Linux computer
running [Mixxx](https://mixxx.org) can take Engine's place:

- **PC-Link server.** The players link to your Linux computer over Ethernet, exactly as they did to Engine: browse
  your Mixxx playlists, crates and folders with the knob, load and play tracks streamed from the computer.
- **Browse from the computer.** A small web UI shows your Mixxx library: pick a playlist or filter by genre, BPM or
  key, and the list appears on the player, where you scroll it with the knob. Drag a track onto a paused player to
  load it.
- **Now playing page.** Covers and track info of both decks, with OBS-friendly layouts for streaming.
- **Engine library import.** Read an Engine 1.x library (the `DENONDJ2` folder on a USB drive or on the old computer)
  and import its playlists, crates, BPM / beat grids, hot cues and play counts into Mixxx. Playlists from an iTunes
  `Library.xml` can be merged in too.

![The web UI: a Mixxx playlist sent to player 1, whose cursor is on the highlighted row](docs/images/webui.png)

Everything was worked out by observing the players and Engine 1.5.2 (network captures, file formats, the program
itself). The findings are written up in [`docs/`](docs) for anyone working on these players.

## Status

| Feature | State |
|---|---|
| PC-Link: link, browse (playlists, crates, folders), load, play | works with SC2900; SC3900 untested, expected to work |
| Web UI: lists on the player, cursor, drag & drop load, covers | works |
| Now playing / OBS overlay | works |
| Import Engine 1.x library → Mixxx (playlists, crates, BPM grids, cues, play counts) | works |
| iTunes playlists → Mixxx | works |
| Shared hot list | protocol documented, the player keeps it to itself |
| USB export (Engine library on a USB drive, written from Mixxx) | not yet: the database format is documented, the writer is not done |
| Analysis files (`.DDJMEMO`) for tracks never seen by Engine, from Mixxx's analysis | works |
| Suggestions: similar tracks, your playlists, style, energy, BPM, key | works |
| Energy level (1–5) per track | works |

Developed and tested on the SC2900. Reports from SC3900 owners are very welcome.

## Requirements

- Linux with Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/) (or pip).
- Mixxx, with your music folder in its library.
- A wired Ethernet port connected to the players (directly or through a switch).
- `ffmpeg`, only for `sclink memo` (analysis files for new tracks).

No root is needed: the server uses only unprivileged UDP ports.

## Install

```sh
uv tool install git+https://github.com/DrCocco/sclink
sclink --help
```

From a clone: `uv sync && uv run sclink --help`.

## Network setup

The players use IPv4 link-local addresses (169.254.0.0/16) and find the computer by broadcast. Give the Ethernet port
a link-local address, for example with NetworkManager (replace `eth0` with your interface):

```sh
nmcli connection add type ethernet ifname eth0 con-name sc-link ipv4.method link-local ipv6.method disabled ipv4.never-default yes
nmcli connection up sc-link
```

If a firewall is active, allow incoming **UDP 17484, 17485, 2049 and 42039** on that interface.

### What is exposed

The players have no authentication, so neither has PC-Link: any device that can reach those ports can browse and
stream the shared folders (read-only; the only writable files are the shared hot list in `~/.local/share/sclink`).
sclink therefore answers only hosts on the link-local network 169.254.0.0/16 the players use; `--allow CIDR` changes
that. Keep the players' Ethernet separate from untrusted networks. The web UI listens on localhost only and refuses
requests from other web sites.

## PC-Link

```sh
sclink pclink serve --root ~/Music
```

On the player, choose the computer as the source. The player shows the Mixxx playlists and crates and the folders
under `--root` (repeatable). The Mixxx database is read from `~/.mixxx/mixxxdb.sqlite`; changes you make in Mixxx
show up after `sclink pclink reload`, which also reloads the server code without interrupting playback.

`sclink pclink status` lists the linked players; `sclink pclink load --player 1 FILE` loads a file.

To start the server at login, use the systemd user unit in [`contrib/sclink-pclink.service`](contrib/sclink-pclink.service).

### Web UI

Open <http://localhost:8477> while the server runs (localhost only; `--ui-port 0` turns it off).

- The list you choose on the left (playlist, crate, folder) and the filters (search, genre, BPM range, key) go to
  every linked deck, with **one cursor**: turn the knob of any deck, or click a row, and the cursor moves on all of
  them. A deck that leaves the list for its own menu is independent until you click its card.
- Double-click a row to load the track on the free deck (the one not playing), or drag it onto a deck's card.
  A playing deck is never changed without asking.
- ◀ ▶ on the cards put the players in the order they stand on your desk.

The UI is in English, or Italian if your browser asks for it (`?lang=en` / `?lang=it` to force).

### Suggestions

**✦ Suggested** in the sidebar lists tracks from your library to play after a deck's track, each with the
reason: similar according to ListenBrainz (or Last.fm), next to it in one of your playlists (history included), same
label, BPM and harmonically compatible key (Camelot). They keep to the track's style (house with house, pop with pop)
and energy: **↓ = ↑** in the suggestions bar asks for a step calmer, the same, or a step up. At most two tracks per
artist. Tracks already loaded are left out. They are made on request: press **✦ Suggest** on a
deck's card and the list is made for the track on that deck, shown here and sent to the decks. It stays as it is
while you explore it, until you press ✦ again.

Similar tracks and artists come from [ListenBrainz](https://listenbrainz.org) (free, no account): artist and title
of the tracks you load are sent to it. Coverage is good for well-known music and thinner for underground releases,
where similar *artists* still help. With a Last.fm API key that works (new keys need Last.fm Pro), save it in
`~/.config/sclink/lastfm.key` and Last.fm is used instead.

Answers are cached for 90 days in `~/.cache/sclink`, so at a gig without internet the cache is used, and without any
answer suggestions come from your playlists, BPM and key. To fill the cache for the artists of your whole library at
home (about 2 s an artist; stop and resume at will):

```sh
sclink suggest-cache --root ~/Music
```

### Energy

`sclink energy --root ~/Music` gives every track an energy level from 1 (calm) to 5 (peak time), relative to your
library (about a fifth of the tracks per level), from the audio: loudness, weight and punch of kick and bass, how
regular the beat is, and BPM. It decodes every file once (about 2 hours for 18,000 tracks on 6 cores; stop and resume
at will; later runs only do new or changed files). The web UI shows it as the ⚡ column, with a filter. Needs `ffmpeg`.

### Styles, labels and years from Discogs (optional)

Genre tags are often coarse ("Dance", "Electronic") or missing. With a free [Discogs](https://www.discogs.com) account,
make a personal access token (Settings → Developers), save it in `~/.config/sclink/discogs.token`, and run
`sclink styles --root ~/Music`: it looks up the electronic tracks and those without a genre (`--all` for every track)
and keeps their styles (Deep House, Italo-Disco…), label, original year, cover address and popularity. Artist and title
are sent to Discogs; 60 lookups a minute, so a few hours for a large library, resumable. Suggestions then use the
styles and the label, and the **Year** column shows the original year (the earliest of Discogs' and the tag's).

### Analysis files for new tracks

Before playing a track the player reads its analysis file (`.DDJMEMO/<track>.mac` next to the audio: beat grid, cue,
waveform, cover), which Engine used to write. Without one, the player analyses the track itself every time it is loaded.
`sclink memo` writes them for tracks that have none, from Mixxx's analysis:

1. `sclink memo --root ~/Music --crate "To analyse"` (with Mixxx closed) puts the tracks that need it in a Mixxx crate.
   In Mixxx open the crate, select all, right click → *Analyze*. Keep *Assume constant tempo* on in
   Preferences → Beat Detection. Only grids made by Mixxx's analyser are used, not BPM tags.
   `--exclude TEXT` leaves out paths containing TEXT (sample packs, for example).
2. `sclink memo --root ~/Music --dry-run` counts what can be done; then run it without `--dry-run`.

Beat grid, hot cues and the first saved loop come from Mixxx; waveform and colours are computed from the audio as Engine
did; the cue goes on the beat where the music starts, skipping the silence before it. Files written by Engine are never
changed; `--redo` rewrites the ones sclink wrote (after changing cues in Mixxx). Needs `ffmpeg`.

### Now playing and OBS

<http://localhost:8477/nowplaying> shows both decks: cover, title, artist, album, BPM, key, and which one is on air.

![Now playing page with both decks](docs/images/nowplaying-duo.png)

The easy way to set it up: open <http://localhost:8477/nowplaying?setup=1> (or **⚙ OBS** in the web UI), choose
layout, background, decks, size and language with a live preview, and copy the address. By hand, add a *Browser*
source (1920×1080) to OBS with, for example:

```
http://localhost:8477/nowplaying?layout=live&bg=transparent&players=1,2
```

| Parameter | Meaning |
|---|---|
| `layout=duo` | both decks side by side (default) |
| `layout=live` | lower third with the track on air only (the deck that started playing last) |
| `layout=strip` | compact bar with both decks |
| `bg=transparent` | transparent background |
| `players=1,2` | which players, in this order |
| `scale=1.3` | zoom |
| `meta=0`, `time=0` | hide BPM / key / genre, hide the play time |

If OBS runs on another computer, start the server with `--ui-lan`: other computers on your network can then open
`http://<this computer's IP>:8477/nowplaying` (the address is printed at startup). Only the now playing page is
shared, read-only; choosing lists and loading tracks stay on this computer. Allow TCP port 8477 in the firewall,
e.g. `sudo ufw allow from 192.168.1.0/24 to any port 8477 proto tcp` with your network's range.

![The live layout as an OBS overlay](docs/images/nowplaying-obs.png)

<sub>Screenshots use a made-up demo library: artists, tracks and artwork are fictional.</sub>

## Moving an Engine library to Mixxx

1. Copy your music to the Linux computer and let Mixxx scan it.
2. Copy Engine's library folder: `DENONDJ2` from the USB drive, or `/Users/Shared/DENONDJ2` from the Mac Engine ran on.
3. Close Mixxx, then preview and run the import:

```sh
sclink dump /path/to/DENONDJ2                    # what is in the Engine library
sclink import-mixxx /path/to/DENONDJ2 --map /Users/me/Music=/home/me/Music --dry-run
sclink import-mixxx /path/to/DENONDJ2 --map /Users/me/Music=/home/me/Music
```

`--map` rewrites the old path prefix; tracks that moved are still found by file name and size. A backup of the Mixxx
database is made before writing. Add `--itunes "iTunes Music Library.xml"` to import iTunes playlists as well:
playlists identical to an Engine one are skipped, same-name ones get an " (iTunes)" suffix, smart playlists and
On-The-Go / Purchased lists are skipped. More names to skip go in `~/.config/sclink/itunes-skip.txt`
([example](examples/itunes-skip.txt)).

Engine's BPM and beat positions become Mixxx beat grids; tracks Mixxx has already analysed, or whose BPM you locked,
are left alone. See [`docs/library-migration.md`](docs/library-migration.md) for pitfalls when moving a library off
an old Mac (DRM files, Unicode file names, SMB).

## Documentation

- [`docs/playerlink.md`](docs/playerlink.md): PC-Link network protocol (FilSiNE portmap / mountd / NFSv2, UFCB commands, browsing, loading, hot list)
- [`docs/egi-format.md`](docs/egi-format.md): Engine 1.x database (EGI)
- [`docs/ddjmemo-format.md`](docs/ddjmemo-format.md): `.DDJMEMO` analysis sidecar files (cues, beat grid, artwork)
- [`docs/findings.md`](docs/findings.md): notes on the Engine 1.5.2 program
- [`docs/engine-installers.md`](docs/engine-installers.md): checksums of the Engine 1.5.2 installers that were studied

## Development

```sh
uv sync
uv run pytest
```

Tests that need real Engine libraries or captures look in `samples/` (git-ignored, never published) and are skipped
when it is missing. Contributions, captures from other players and firmware versions, and bug reports are welcome.

## Legal

sclink is an independent project, not affiliated with or endorsed by Denon DJ, inMusic Brands or D&M Holdings.
"Denon DJ", "Engine" and the product names are trademarks of their owners. No Denon software is included or
redistributed; the formats and protocols were documented for interoperability with hardware the author owns.

Licensed under the [GNU General Public License v3.0](LICENSE).
