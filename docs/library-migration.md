# Moving an Engine 1.x library to Linux: lessons

Tools: `tools/compare_listings.py` (Mac vs NAS listings, where Engine's tracks are) and `tools/audiohash.py`
(hash of the audio payload only, tags skipped; runs with the Python 2.7 of old macOS too).

- **Newest is not best.** Same path, different size: compare the audio payload, not the mtime. In our case
  mp3s differed only in tags, but 44 m4a on the NAS were newer *and* FairPlay-protected (codec `drms`,
  Apple Music downloads), while the Mac had the DRM-free iTunes Plus files that Engine actually used.
  `mutagen.mp4.MP4(path).info.codec == "drms"` spots them.
- **Unicode normalisation.** macOS writes names decomposed (NFD), Linux/Samba keep what they get. Copying from
  the Mac with rsync creates NFD names next to NFC ones (duplicate-looking folders). The Mac's rsync 2.6.9
  has no `--iconv`; normalise to NFC after copying and compare names NFC-normalised.
- **SMB-illegal characters.** `? " : * < > |` cannot be written over SMB; the NAS already held those tracks
  with `_` instead. Match `?`/`"`/`_` as equivalent when resolving Engine paths.
- **Never overwrite in place.** Move the replaced file to a dated folder with the same relative path first.
