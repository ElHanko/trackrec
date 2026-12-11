# Changelog

## v2.0.0

TrackRec 2.0 makes recording sessions easier to stop and recover, validates
audio before publishing it, and protects existing files during post-processing.
Local recording uses PipeWire and MPRIS. MusicBrainz is available as an optional,
explicitly selected source of additional tags.

### Upgrade from v1.3.1

- Stop active sessions with the installed version before upgrading. Run
  `./install.sh` from the new checkout for a copy installation. Add
  `--with-enrich` for MusicBrainz or `--link` for a development installation
  that follows the checkout. The installer preserves existing user settings.
  Installation, CLI and TUI share a configuration parser. Quoted paths can
  contain spaces, and TrackRec reads the settings as values.
- Recording requires Linux, Bash, GNU coreutils and findutils, Python 3.10+
  with dbus-python and PyGObject, `pactl` with JSON support, and FFmpeg and
  ffprobe. Use an FFmpeg build with Pulse input and the encoder you select.
  MP3 recording uses libmp3lame. The terminal UI uses Textual and optional
  enrichment uses Mutagen. The optional XFCE menu exposes the installed tools.
- **Spotify Web API enrichment is retired in this major release.** Existing
  Spotify provider selections, credential flags and legacy backend commands
  show a local retirement message. The installer replaces the known callers in
  supported installation paths. Independently installed copies need separate
  attention. Local MPRIS playback information is still available from a
  compatible player.
- The upgrade preserves existing recordings, embedded tags and artwork,
  `.spotify_index` files and historical `.env` files. TrackRec no longer reads
  Spotify credentials. Review older API-derived data and credentials
  independently when retiring an old installation.

### Recording and routing

- CLI Stop, terminal Ctrl+C, and TUI Stop and Quit use the supervised session
  shutdown. The supervisor stops following streams, shuts down the recorder,
  restores routing and channel levels, and releases its audio modules.
  `trackrec stop` can retry pending cleanup after an interruption.
- The selected MPRIS player's process must match the PipeWire audio stream.
  Use `trackrec run <audio-pattern> --player <mpris-name>` to specify both.
  TrackRec waits for that player and for a unique source. A playback stream
  reopened by the same client can regain its saved output and levels at Stop
  when it is identified by the audio server's stream-restore ID. Level
  restoration also requires matching channel maps.
- FLAC and MP3 recordings use `.part` names until validation. The next
  encoder can start while the previous file is being checked. Pauses, seeks
  and manual stops can produce playable partials. Start position, continuous
  playback and decoded duration determine eligibility for duplicate protection.
- `trackrec status --json` exposes the live encoder, pending finalizations
  and the last result. Autoskip rechecks the current track and its verified
  file before sending MPRIS Next. Older URL-only index entries remain readable.
  TrackRec can record those tracks again to obtain a verified result. An edit
  to a verified file, including a tag edit, requires new verification.
- The original MPRIS URL is stored as `TRACKREC_SOURCE_URL`. TrackRec keeps
  compatibility with existing Spotify source tags and with the historical
  source-URL field names in JSON status.

### File safety and MusicBrainz

- Normalization previews by default. Write mode validates its result before
  replacing a source. Copy mode protects existing outputs. For a single
  audio stream, normalization preserves the sample rate.
- Enrichment separates track matching from tag writing. It supports FLAC,
  MP3 with ID3v2.3/v2.4, Ogg Vorbis, Ogg Opus and M4A with AAC or ALAC.
  Writes use a verified temporary copy. Existing nonempty tags and embedded
  covers are protected by default. A forced write still requires an exact
  match and a value for the requested field.
- Try `trackrec enrich --provider musicbrainz recordings/ --dump` to see the
  proposed match. Preview and dump can query MusicBrainz. Apply tags with
  `--write`. Select the provider explicitly in the TUI as well. A fresh
  installation starts with no provider selected and preview mode enabled.
  Album, release and track-position fields require their own catalogue
  evidence. The source URL, historical provider tags and artwork are preserved.

### Validation

The regression suite and isolated installation, upgrade and local PipeWire
and VLC checks covered recording, routing, duplicate handling, file safety
and metadata with synthetic data. MusicBrainz transport was simulated for
the release checks. Its earlier catalogue qualification informs the known
limits below.

### Known limits and optional stems

- In the isolated 48 kHz VLC/PipeWire qualification, the gap between adjacent
  decoded files was 136 to 309 ms across six transitions with the default
  Pulse buffer. The new files also began with 1,024 silent frames in that
  setup. Some audio can end up in the preceding file. Very short tracks and
  a full validation queue can result in missed or split tracks. The
  completeness check allows small timing differences and counts silence in
  the decoded duration.
- MusicBrainz had limited coverage in the 100-track DJ sample, particularly
  for electronic mixes and specific releases. Catalog ambiguity and service errors
  such as repeated HTTP 503 or unresolved identifier redirects can leave files
  unchanged.
  Cover downloads and automatic provider fallback are unavailable.
- The optional stem scripts verify outputs before replacing existing
  results. WAV archiving checks decoded audio before deleting the WAV.
  Remote jobs use separate workspaces and retain failed jobs for inspection.
  The included Modern and Pascal recipes are outside the qualified release
  scope. TrackRec blocks stem jobs from both CLI and TUI by default, even with
  existing local or remote settings. The installer adds no GPU dependencies
  or model files. Pascal retains a dependency mismatch, and both recipes use
  PyTorch versions with known checkpoint-loading risks. Keep these profiles
  disabled for supported use. [Pascal advisory](https://github.com/pytorch/pytorch/security/advisories/GHSA-53q9-r3pm-6pq6) ·
  [Later PyTorch advisory](https://github.com/pytorch/pytorch/security/advisories/GHSA-63cw-57p8-fm3p)

## v1.3.1

### Fixed
- restore TUI launch and internal tool resolution

## v1.3.0

### Added
- add automated release script and remove legacy changelog-based script
- add trackrec-tui launcher to xfce menu
- add minimal trackrec terminal interface
- skip duplicate tracks via delayed MPRIS Next
- add configurable recorder sample rate
- remove launcher scripts and desktop menu entries
- add trackrec-normalize DJ preset launcher
- add loudnorm presets for post-processing
- add configurable stream volume reset to 100 percent
- add optional XFCE menu installer
- add --dj option for bpm and initial key tags

### Changed
- add trackrec dispatcher and move install layout
- remove redundant inline keybinding footer
- resolve internal backend via script directory
- resolve internal helpers via script directory
- introduce internal Spotify backend behind trackrec-enrich
- add early skip for already enriched files
- add separate --set-year and --set-date options
- only expose user-facing commands via wrappers
- execute tagger wrapper directly
- add compact live view for --watch mode
- use recorder rename and improve status output
- use ~/.local/bin/trackrec with command wrappers

### Fixed
- initialize sample_rate in Recorder to avoid AttributeError
- correct PipeWire sample rate detection and interactive prompt output
- improve cleanup of menu files and add cache hint
- update help and uninstall entries for Spotify backend rename
- only request Spotify audio features when needed
- avoid duplicate XFCE menu entries by removing AudioVideo category
- improve Spotify backend warnings and DJ tag handling
- initialize mp3 mode before early skip check
- resolve internal backend path
- resolve internal recorder path
- reduce flicker in --watch mode by avoiding terminal reset

## v1.2.1

### Changed

- Installer now copies binaries into `~/.local/bin` by default instead of creating symlinks
- Added `--link` option to install using symlinks (useful for development)
- Renamed uninstall script to `trackrec-uninstall` and install it automatically
- Updated README with improved installation instructions, Quick Start, command overview and examples

## v1.2.0

### Features
- Add MP3 recording support (`--format mp3`)
- Add configurable MP3 bitrate (`--mp3-bitrate`)
- Rename recorder from `mpris_flac_recorder.py` to `trackrec-recorder.py`

### Improvements
- Extend config defaults (`TRACKREC_FORMAT`, `TRACKREC_MP3_BITRATE`)
- Installer respects configured output directory
- `trackrec-enrich` defaults to `TRACKREC_OUTDIR` if no path is given

### Spotify API handling
- Retry/backoff for rate limiting (HTTP 429)
- Token refresh and retry on expired token (HTTP 401)

## v1.1.5
- Installer: respect `TRACKREC_OUTDIR` when creating output directory
- `trackrec-enrich`: default to `TRACKREC_OUTDIR` if no path is given
- `trackrec-enrich`: fail fast if no default recording directory exists
- Spotify enrichment: handle API rate limits (HTTP 429) with retry/backoff
- Spotify enrichment: refresh access token and retry once on HTTP 401
- Add project changelog

## v1.1.4
- Fix `trackrec-run` stream matching (robust property extraction)
- Fix initial routing check to avoid false “no matching audio stream” aborts

## v1.1.3
- Installer: make metadata enrichment optional (`./install.sh --with-enrich`)
- Update uninstall behavior accordingly

## v1.1.2
- Installer: create `~/.config/trackrec` defaults and `.env` template

## v1.1.1
- `trackrec-run`: support config-driven defaults (`~/.config/trackrec/trackrec.conf`)

## v1.0.0
- Initial public release
