# mod-export-no-reencode

[![CI](https://github.com/vitaly-zdanevich/mod-export-no-reencode/actions/workflows/ci.yml/badge.svg)](https://github.com/vitaly-zdanevich/mod-export-no-reencode/actions/workflows/ci.yml)
[![Production code](docs/badges/production-code.svg)](mod_export_no_reencode)
[![Test code](docs/badges/test-code.svg)](tests)

Standalone, zero-dependency Python CLI **and native Audacity 3 C++ module (`mod-export-no-reencode.so`)** that read cuts and splits from Audacity (`.aup3`/`.aup4`/`.aup`, exported label `.txt`, live `mod-script-pipe`, or directly inside Audacity 3's **File** menu) and apply them to the original compressed media file using `ffmpeg -c copy` — **without re-encoding**.

![File > Export Without Re-encoding submenu in Audacity 3](docs/screenshot.webp)

## Why

Audacity decodes every imported file (MP3, M4A/AAC, Opus, Ogg Vorbis, etc.) into uncompressed PCM blocks and always re-encodes on export, causing generational quality loss even for simple trims or cuts. This tool lets you use Audacity's waveform UI to decide what to keep or cut, then executes the actual slicing and concatenation on the original file with FFmpeg stream copy (`-c copy`) without re-encoding.

## Requirements & platform support

- **Native Audacity 3 C++ module (`mod-export-no-reencode.so`):** **Linux only** (Audacity 3.7.x with wxGTK 3.2; not supported on Windows or macOS).
- **Standalone Python CLI (`mod-export-no-reencode`):** Cross-platform Python 3.10+ (standard library only, no third-party Python dependencies; tested on Linux).
- `ffmpeg` and `ffprobe` on `PATH`

## How to use

Run directly from the repository — **no original media path required** in most cases (the original file is auto-detected from Audacity's `RecentFiles`, config directories, or running process):

```sh
# 1. Live running Audacity 3 (via mod-script-pipe) — zero paths needed!
./mod-export-no-reencode --live

# 2. Saved (or open --autosave) .aup3/.aup project — auto-finds the original audio file
./mod-export-no-reencode project.aup3

# 3. Explicit original media path (optional override)
./mod-export-no-reencode project.aup3 original.mp3
```

Or install into your environment:

```sh
pip install -e .
mod-export-no-reencode --live
```

### Common examples

```sh
# Live Audacity 3: silence sections with Split Delete (Ctrl+Alt+K) — gaps preserved as silence
./mod-export-no-reencode --live

# Live Audacity 3: remove sections with Split Delete and join clips back-to-back without silence
./mod-export-no-reencode --live --collapse-gaps

# Live Audacity 3: mark sections to remove with region labels (Ctrl+B), then cut them out
./mod-export-no-reencode --live --mode labels --invert

# Saved project: inspect tracks, clips, labels, tags, and auto-detected source media
./mod-export-no-reencode project.aup3 --inspect

# Saved project: export non-destructive split/trimmed/reordered clips without re-encoding
./mod-export-no-reencode project.aup3 -o trimmed.mp3

# Mark sections to REMOVE with region labels (Ctrl+B), then cut them out
./mod-export-no-reencode project.aup3 --mode labels --invert -o clean.m4a

# Split an album or recording into separate files from a Label Track (or labels.txt)
./mod-export-no-reencode project.aup3 --mode labels --split -o tracks/
./mod-export-no-reencode labels.txt recording.mp3 --split -o tracks/

# Preview the planned cut list and exact FFmpeg commands without writing files
./mod-export-no-reencode project.aup3 --dry-run

# Read unsaved edits while Audacity still has the project open
./mod-export-no-reencode project.aup3 --autosave

# Apply metadata tags edited in Audacity on top of the original file's tags
./mod-export-no-reencode project.aup3 --apply-project-tags -o tagged.mp3

# Abort if any non-copyable edit or destructive sequence mismatch is detected
./mod-export-no-reencode project.aup3 --strict
```

### Recommended Audacity workflows

Audacity's `.aup3`/`.aup` XML does not store the imported file path, but Audacity 3 immediately flushes every opened/imported file's full path to `RecentFiles` in `audacity.cfg` (and names the track after the file stem). This tool matches the track/clip stem against `RecentFiles`, last-used Open/Import directories, `/proc/<pid>/cmdline` (Linux), and `ffprobe` duration — so you rarely need to pass the original file path manually.

1. **Live Audacity 3 workflow (`--live`, zero files to save or pass):**
   - Enable `mod-script-pipe` once in Audacity 3 (*Preferences > Modules > mod-script-pipe = Enabled*, then restart Audacity).
   - Open your audio file in Audacity and either:
     - Use **Edit > Remove Special > Delete and leave gap (`Ctrl+Alt+K`)** (Split Delete) to cut out unwanted sections without moving remaining clips (keeping timeline `[start, end]` aligned with the original file), or
     - Mark regions with a **Label Track (`Ctrl+B`)**.
   - Run `./mod-export-no-reencode --live` (or `--live --mode labels --invert`).
2. **Label Track workflow (most reliable for `.aup3` / `.txt`):**
   - Import the original audio file in Audacity and leave the audio track untouched.
   - Add a Label Track (`Ctrl+B`) to mark:
     - **Regions to keep** -> `--mode labels` (concatenated) or `--mode labels --split` (separate files),
     - **Regions to remove** (ads, mistakes, dead air) -> `--mode labels --invert`, or
     - **Split points** (point labels) -> `--mode labels --split`.
   - Save the `.aup3` project (or export *File > Export > Export Labels...* to `.txt`).
3. **Non-destructive Clip workflow (`.aup3` / `.aup` with full move/reorder/trim support):**
   - Import a single audio file into Audacity.
   - Use only **Split** (`Ctrl+I`), **Edit > Remove Special > Delete and leave gap (`Ctrl+Alt+K`)**, **edge trimming** (dragging clip edges), **Delete Clip**, and **reordering**.
   - Avoid ordinary destructive Delete/Cut (`Backspace` / `Delete` / `Ctrl+K`) inside a clip — Audacity splices the internal PCM sequence directly and drops the mapping to the original file's timestamps. Both the CLI and the Audacity 3 GUI module detect this by comparing the clip sequence length against `ffprobe`'s duration and warn (with **No/Cancel** as the default button in the GUI).

### CLI options

| Option | Description |
| --- | --- |
| `project` | Audacity `.aup3`, `.aup4`, `.aup` project, or exported labels `.txt` (omit with `--live`) |
| `media` / `-i`, `--media` | Original compressed audio/video file (optional — auto-detected when omitted) |
| `--live` | Read tracks, clips, labels, and `RecentFiles` directly from running Audacity 3 via `mod-script-pipe` |
| `--audacity-cfg <path>` | Override path to Audacity's `audacity.cfg` for original-file auto-detection |
| `-o`, `--output` | Output file path (concat mode) or output directory (`--split` mode) |
| `--mode auto\|clips\|labels` | Source of intervals (default: `auto`) |
| `--track <idx\|name>` | Select a specific wave track in `clips` mode |
| `--label-track <idx\|name>` | Select a specific label track in `labels` mode |
| `--invert` | Treat clips/labels as regions to remove and keep everything else |
| `--split` | Export each segment as its own file instead of concatenating |
| `--collapse-gaps` | Join clips back-to-back instead of preserving timeline gaps as silence |
| `--autosave` | Read the `.aup3`/`.aup4` `autosave` table instead of `project` |
| `--apply-project-tags` | Overlay Audacity `<tags>` onto output metadata |
| `--chapters` | Embed labels from a Label Track (or `labels.txt`) as native chapters (MP3/M4A/Opus/Ogg/FLAC) |
| `--gain-db <dB>` | Additional lossless gain in dB (Opus `output_gain`, MP3 1.5 dB `global_gain`, or ReplayGain tag) |
| `--no-gain` | Ignore Audacity track volume and clip envelopes during export |
| `--audio-only` / `--all-streams` | Control FFmpeg `-map` stream selection |
| `--inspect` | Print parsed tracks, clips, labels, tags, and auto-detected media and exit |
| `--dry-run` | Print cut plan and FFmpeg commands without running FFmpeg |
| `--strict` | Exit with code 2 if any warning is emitted |
| `-y`, `--overwrite` | Allow overwriting existing output file(s) |
| `-v`, `--verbose` | Print FFmpeg commands as they run |

### Native Audacity 3 GUI module (`File > Export Without Re-encoding`, Linux only)

`audacity3-module/` builds a **Linux-only** native C++ module (`mod-export-no-reencode.so`) that adds a real **File > Export Without Re-encoding** submenu directly below **File > Export Audio...** inside Audacity 3:

- **Export Without Re-encoding (FFmpeg -c copy)...** — reads live in-memory `WaveClip` trims/splits/reordering (or `LabelTrack`s) with **no `.aup3` save and no labels required**, automatically detects the original imported file from Audacity's in-memory `UndoManager` (`Imported '<path>'`), `RecentFiles`, and `GetInitialImportPath()`, opens Audacity's native **Edit Metadata Tags** dialog, preserves timeline gaps as silence, applies lossless volume (Opus `output_gain`, MP3 `global_gain` + clip envelopes, or ReplayGain tags), and runs `ffmpeg -c copy`.
- **Export Without Re-encoding — Remove Labeled Regions...** — cuts out labeled regions without re-encoding.
- **Export Without Re-encoding — Split to Files...** — exports each clip/label segment to a separate stream-copied file.
- **Export Without Re-encoding — Embed Labels as Chapters...** — exports audio clips without re-encoding and embeds your Label Track as native chapter markers (MP4/M4A/M4B chapters, ID3v2 `CHAP` for MP3, Vorbis Comment `CHAPTER###` for Ogg/FLAC, Opus chapters), automatically remapping chapter timestamps when clips were cut or collapsed.

On Gentoo Linux, you can install both the CLI and the Audacity 3 module from [`vitaly-zdanevich-overlay`](https://github.com/vitaly-zdanevich/gentoo-overlay):

```sh
eselect repository enable vitaly-zdanevich-overlay
emaint sync -r vitaly-zdanevich-overlay
emerge --ask media-sound/mod-export-no-reencode
```

Or build and install manually into your user Audacity modules directory (`~/.audacity-data/modules/` or `~/.local/share/audacity/modules/`):

```sh
./audacity3-module/build.sh --audacity-src ~/p/audacity --install
```

Then in Audacity 3: open **Edit > Preferences > Modules**, set **`mod-export-no-reencode`** to **Enabled**, and restart Audacity.

*(Requirements for building the C++ module on Linux: `cmake`, C++17 compiler, `wx-config` for wxGTK 3.2, installed Audacity 3 `lib-*.so`, and an Audacity git clone/source tree matching your installed Audacity version. Note that Audacity 3 modules must match your installed Audacity major.minor ABI and be rebuilt when Audacity is upgraded.)*

## How it works

1. **Parsing Audacity projects or live sessions (`mod_export_no_reencode/aup.py`, `pipe.py`):**
   - **`.aup3` / `.aup4`:** Opened read-only with Python's built-in `sqlite3`. The `dict` and `doc` blobs from the `project` (or `autosave`) table are decoded with a pure-Python implementation of Audacity's binary XML serializer (`ProjectSerializer::Decode`), supporting UTF-8/UTF-16/UTF-32 character widths, dictionary `FT_Push`/`FT_Pop` scopes, all typed attributes, and stereo `<wavetrack linked="1">` pair deduplication.
   - **`.aup`:** Parsed via `xml.etree.ElementTree` into the same internal tree.
   - **`.txt`:** Parses Audacity's tab-separated `start`, `end`, `[title]` label exports (skipping optional spectral `\` continuation lines).
   - **`--live` (`mod-script-pipe`):** Connects directly to a running Audacity 3 instance over its named pipes (`/tmp/audacity_script_pipe.{to,from}.<uid>` on Linux/macOS, `\\.\pipe\{To,From}SrvPipe` on Windows) and queries `GetInfo: Type=Tracks|Clips|Labels Format=JSON` plus `GetPreference: Name="RecentFiles/file01..24"`.
2. **Automatic original-file discovery (`mod_export_no_reencode/discover.py`):**
   - When the original media path is omitted, collects expected stems from the wave track/clip names (which Audacity sets to the imported filename stem) and searches, in priority order: running Audacity command-line arguments (`/proc/<pid>/cmdline` on Linux), Audacity `RecentFiles` (newest first, from `mod-script-pipe` or `audacity.cfg`), and last-used Import/Open/project directories.
   - Cross-checks candidates against `ffprobe` duration when clip `sequence_duration` is known, disambiguating identically named files and even recovering renamed tracks.
3. **Planning & validation (`mod_export_no_reencode/planner.py`):**
   - In **clips mode**, audible wave tracks are selected using Audacity's solo/mute rules. Clips are ordered by timeline playback position (`offset + trimLeft`), and each clip's source-file range is computed as `[trimLeft, numsamples / rate - trimRight]`.
   - In **labels mode**, region labels map directly to `[t, t1]` (or their complement when `--invert` is set), and point labels act as split boundaries.
   - Non-copyable edits — active master/track realtime effects, track gain != 1.0 or pan != 0.0, pitch/speed stretching, non-unity clip envelopes, clip overlaps, and sequence-vs-media duration mismatches from destructive cuts — produce explicit warnings (and fail under `--strict`). Timeline gaps between clips are automatically filled with matching silent frames.
4. **Stream-copy execution (`mod_export_no_reencode/ffmpeg.py`):**
   - Probes the source media with `ffprobe` for duration, codecs, and stream dispositions. When the only video stream is embedded album cover art (`attached_pic`), audio-only mapping (`-map 0:a`) is chosen by default so single-frame cover streams do not break FFmpeg's concat muxer (override with `--all-streams`).
   - **Single segment:** runs a single `ffmpeg -ss ... -to ... -i input -c copy -avoid_negative_ts make_zero output` (or output-side `-i input -ss ... -t ...` for Ogg audio to achieve packet-level precision instead of snapping to coarse Ogg pages).
   - **Multiple segments (concat):** extracts each kept clip via stream copy (`-c copy`) into a temporary directory, generates matching silent frames for any timeline gaps between clips (pure MPEG Layer III silent frames for MP3, `ffmpeg anullsrc` for AAC/Opus/WAV/etc. — original clips are never re-encoded), writes an escaped `ffconcat` list, and runs `ffmpeg -f concat -safe 0 -i concat.txt -i input -map 0 -map_metadata 1 -c copy output` to preserve original metadata.
   - **Split mode (`--split`):** writes one stream-copied file per segment named from its index and sanitized label/clip title, tagging `title` and `track`.

### Lossless volume & chapters (zero re-encoding)

- **Opus (`.opus` / Ogg Opus):** Track volume (or `--gain-db`) is patched directly into the `OpusHead` header's `output_gain` field (`1/256 dB` precision) with recomputed Ogg CRC-32 — applied unconditionally by **every** Opus player including web browsers.
- **MP3 (`.mp3`):** Track volume (or `--gain-db`) **and Audacity clip volume envelopes / fades** are applied per 26 ms frame via MPEG Layer III `global_gain` in **1.5 dB steps** (updating CRC-16 on protected frames and skipping Xing/Info headers) — works in every MP3 player without re-encoding.
- **Other formats (M4A/AAC, ALAC, Ogg Vorbis, FLAC, etc.):** Track volume (or `--gain-db`) is written additively to `REPLAYGAIN_TRACK_GAIN` metadata (note: ReplayGain tags are optional and ignored by players/browsers unless ReplayGain playback is enabled).
- **Chapters from Label Tracks:** Point or region labels are embedded without re-encoding into MP3 (ID3v2 `CHAP`), M4A/MP4/M4B, Ogg Opus, Ogg Vorbis (`CHAPTER###`), and FLAC (`CHAPTER###`), remapping timestamps automatically when clips were trimmed or collapsed.

### Limitations

- **No general DSP:** Effects, pan, resampling, pitch/speed stretching, multi-track mixing, and non-MP3 volume envelopes cannot be performed without re-encoding.
- **Codec frame granularity:** Lossy codecs cut on packet boundaries (~10-26 ms for Vorbis/Opus/AAC/MP3), so output timestamps may shift slightly from sample-accurate Audacity positions.
- **Timeline gap silence:** Gaps between clips are preserved as generated silence matching the source codec, sample rate, and channels (original clips stay `-c copy` untouched). Pass `--collapse-gaps` in the CLI — or drag clips together in Audacity — to join clips back-to-back without silence. For Ogg Vorbis, timeline gaps are automatically collapsed (joined back-to-back) because generated Vorbis silence has incompatible encoder codebook headers.

## Development & automatic LOC badges

Run tests, linters, and strict type checks:

```sh
pytest -v
ruff check .
ruff format --check .
mypy
```

Install the local Git `pre-commit` hook so `docs/badges/production-code.svg` and `docs/badges/test-code.svg` are automatically regenerated from the exact staged Git index on every commit:

```sh
python3 tools/install_git_hooks.py
```

CI (`.github/workflows/ci.yml`) runs the badge counter tests and verifies `python3 tools/code_badges.py --check`, `ruff`, `mypy`, and `pytest` (including real E2E tests against `tests/fixtures/audio.mp3` + `edit.aup` / `edit.aup3` / `labels.txt` that verify packet-level MD5 hashes to guarantee zero re-encoding).

## Related projects and discussions

### Audacity issues & discussions
- [audacity/audacity#7792](https://github.com/audacity/audacity/issues/7792) — *Lossless MP3 editing* (closed with maintainer notes on PCM vs. bitstream editing)
- [audacity/audacity#10798](https://github.com/audacity/audacity/discussions/10798) — *Tool to cut section(s), copy file without repeated decoding encoding...* (GitHub Discussion for an FFmpeg `-c copy` workflow driven by Audacity's waveform UI)
- [Audacity Forum thread](https://forum.audacityteam.org/t/audacity-suffers-from-a-drawback-every-cycle-of-file-open-edit-save-bloats-up-a-file-unlike-the-same-with-ffmpeg/152184/21) — community discussion comparing Audacity's decode/re-encode cycle against FFmpeg `-c copy`
- [audacity/audacity#5405](https://github.com/audacity/audacity/issues/5405) — *Custom "Snap" length* (frame-length snapping for cutting lossy streams)
- [audacity/audacity#4877](https://github.com/audacity/audacity/issues/4877) — *Store audio clips in compressed formats in `.aup3` files*
- [audacity/audacity#762](https://github.com/audacity/audacity/issues/762) — *"Overwrite to {importedfile}" export menu item* (tracking original imported file provenance)

### Related tools
- [LosslessCut](https://github.com/mifi/lossless-cut) — cross-platform GUI built on FFmpeg for visual trimming, cutting, and stream-copying without re-encoding
- [mp3DirectCut](https://mpesch3.de/) — dedicated frame-level MP3 editor without re-encoding
- [mp3splt](https://mp3splt.sourceforge.net/) — CLI splitter for MP3/Ogg/FLAC without re-encoding, with native Audacity label support (`mp3splt -A labels.txt`)
- [TiagoBras/audio-clip-extractor](https://github.com/TiagoBras/audio-clip-extractor) — Python utility splitting audio files via FFmpeg `-c copy` from Audacity label `.txt` exports
- [mildsunrise/py-aup3](https://github.com/mildsunrise/py-aup3) — pure-Python parser for Audacity `.aup3` project files
- [vitaliebumbu/audacity-aup3-batch-wav-exporter](https://github.com/vitaliebumbu/audacity-aup3-batch-wav-exporter) — batch `.aup3` PCM/WAV exporter
- [obskyr/audacity_chapters_to_ffmpeg_metadata.py](https://gist.github.com/obskyr/36696b57596a19d37c244eb44d654b0e) — converts Audacity label tracks to FFmpeg chapter metadata for `-c copy`

## License

MIT — see [LICENSE](LICENSE).
