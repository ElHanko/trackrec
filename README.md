# trackrec

Track-aware audio recorder for Linux using **PipeWire** and **MPRIS**.

`trackrec` records audio already being played locally, routes it through a dedicated PipeWire sink, and splits recordings per track using MPRIS playback events.

It provides a **single CLI entrypoint** (`trackrec`) with subcommands, while keeping the internal tools modular.

PipeWire • MPRIS • CLI-first • FLAC/MP3

---

# Features

- Dedicated recording sink (`rec`) – no desktop/system sounds in captures
- Optional loopback for monitoring (listen on/off)
- Per-track recording via MPRIS
- FLAC or MP3 output
- Automatic tagging from metadata
- Duplicate protection
- Clean setup/teardown
- CLI status (SSH-friendly)

---

# Architecture

```
Player → PipeWire → rec sink → ffmpeg → files
            ↑
        trackrec run
```

---

# Installation

The recording CLI needs Linux, Bash, GNU coreutils and findutils, system
Python 3.10+ with `dbus-python` and PyGObject (GLib), `pactl` with JSON
support, and FFmpeg and ffprobe. FFmpeg needs the Pulse input device and
the encoder for the selected format. MP3 uses `libmp3lame`.

```
git clone https://github.com/ElHanko/trackrec.git
cd trackrec
./install.sh
source ~/.profile
```

Installs:
- ~/.local/bin (commands)
- ~/.local/lib/trackrec (app files)

The installer checks core dependencies and reads the configuration before
installing commands. `--link` links the checkout files for development.
The TUI uses Textual from system Python or a usable checkout `.venv` in
link mode. Install Textual in the environment you use for the TUI.
The recording CLI can run without Textual.

Use `./install.sh --with-enrich` to install optional MusicBrainz enrichment.
It requires Mutagen for system Python. On a fresh install the provider is
unset and the TUI previews tag changes by default. Upgrades keep configured
provider and write settings. Reinstalling without the option removes the
MusicBrainz tools and launcher. Older Spotify entry points installed in the
supported layouts are replaced with offline retirement notices in either
mode. Existing `trackrec.conf` settings and any historical `.env` remain
available. `scripts/install-xfce-menu.sh` creates the optional XFCE entries for
the commands available in that installation.

---

# Usage

```
trackrec run spotify
```

Stop:
```
Ctrl+C
```

An external terminal can use `trackrec stop` for the same shutdown. TrackRec
uses one session per user runtime directory. Recording needs `pactl` with JSON
support, FFmpeg and ffprobe alongside Python, D-Bus and PyGObject.

`trackrec run <audio-pattern> --player <mpris-name>` selects the audio stream
and the MPRIS name separately. The configured `TRACKREC_PLAYER` or the audio
pattern is the default MPRIS name. A short name such as `spotify` denotes
`org.mpris.MediaPlayer2.spotify`. When the name is absent, the session waits
for it. The stream must match both the pattern and the D-Bus owner's process
ID reported by the audio server. Check both selections if a sandboxed player
or a separate playback process prevents that match. An ambiguous source or an
unrelated stream on `rec` prevents capture. `--no-follow` keeps the first
associated stream for the current player owner.

The session stops following audio streams before restoring their destinations
and channel volumes. A player can recreate its stream at a track change
while the audio server keeps the previous route to `rec`. TrackRec restores
the route of a replacement stream when its audio client, process and
stream-restore ID uniquely match the saved stream. It restores the saved
channel volumes when the channel map also matches.
A failed restoration remains in the session journal.
Run `trackrec stop` again to retry it. A new recording can start after recovery
has finished. Sinks and loopbacks created by the session are released, while
existing ones are reused. Stop requests are bounded and report an unconfirmed
shutdown or cleanup as a failure. TrackRec reads module IDs from
`pactl list short modules` for cleanup and status.
For standalone monitoring, `trackrec listen off` removes the modules tagged
by `trackrec listen on`. This also avoids treating a stale module ID from
an older installation as proof of ownership.

Active recordings use temporary `.part` names so post-processing sees only
published audio files. The next encoder starts after the previous one exits.
One worker checks the format, decodes the finished file and publishes it
without overwriting an existing file. Validation has a three-second budget.
Nonempty files that fail validation remain as `.part` files for inspection.
At most two ended captures can await finalization. At capacity, the Recorder
waits for a slot and then reads the current track. Short-lived tracks can be
missed during this wait. Stop waits for the encoder and pending results, with
a ten-second Recorder shutdown budget and supervisor escalation on failure.
`trackrec status --json` reports the encoder, `finalizing` count and last end reason.

## Track boundaries and duplicates

The Recorder reads metadata, playback state, position and rate together from the
selected MPRIS owner. It briefly groups related notifications. A status-only
notification that resumes playback allows up to 120 ms for a metadata update
before the next read. The track ID and URL distinguish real changes. Tags are
fixed when the encoder starts so the file retains its capture-time metadata
when the player updates the same track's tags.
The recorder writes the original MPRIS URL to `TRACKREC_SOURCE_URL`.
It also writes `SPOTIFY_URL` when that URL identifies a Spotify track.
The existing status keys `spotify_url` and `last_spotify_url` keep their
original meaning as raw MPRIS URLs for status readers.

Pause and seek close the active segment. Continuing the same track starts
another file. Separate segments preserve both sides of the interruption and
leave any join available for inspection. Keeping one encoder open would retain
pause silence and could combine material from opposite sides of a seek.
Joining segments can produce one file when the positions and audio establish
adjacent, ordered samples. TrackRec keeps the segments for this later decision.

A capture can count as complete after a track change or player stop if it
began within 250 ms of the start, ran continuously at normal speed and its
decoded duration matches the MPRIS length within 250 ms or 10 percent of the
length, whichever is smaller. Mid-track starts, pause and seek segments,
TrackRec stops and player losses are partial. Unknown position or length also
prevents a completeness decision. Track boundaries depend on the accuracy and
timing of the player's events. This check is intended for duplicate protection
and accepts small timing differences. Decoded duration includes silence, so
padding can hide missing audio. A file that decodes cleanly but is substantially
shorter than the MPRIS length is kept as partial if it meets the minimum duration.
Readable results from abnormal exits are kept as partial, even below that threshold.

Duplicate detection uses URL, length, artist and title and requires an unchanged
file previously validated as complete. TrackRec appends verification records
and compatible URL lines to `.spotify_index`. Older URL-only lines are retained
as history. TrackRec can record those tracks again to obtain verified results.
Autoskip schedules one request for the current duplicate and checks the owner,
playback and verified file again before calling MPRIS Next.
Tag edits change the file stamp. TrackRec keeps the index entry and treats
the edited file as unverified for duplicate protection, as it does for
other file edits.

---

# Commands

| Command | Description |
|--------|------------|
| trackrec | TUI |
| trackrec run | record |
| trackrec stop | stop |
| trackrec status | status |
| trackrec normalize | normalize |
| trackrec stem | experimental stem command, disabled by default |
| trackrec enrich | request metadata from a selected provider |
| trackrec listen on/off | monitor |
| trackrec uninstall | remove |

---

# Config

```
~/.config/trackrec/trackrec.conf
```

Use one `TRACKREC_KEY=value` assignment per line. Double or single quotes
allow spaces and literal special characters. Lines starting with `#` are
comments. A leading `~`, `$HOME` or `${HOME}` in a configured path expands
to the user's home directory. Other shell expressions are treated as data.
Configuration is kept in the user's private TrackRec directory. In the TUI
use `c` to open configuration, `e` to edit the selected text value, and `s`
to save. `q` during a live stem or enrichment job keeps the TUI open until
the job finishes. The TUI retains the ten most recent log messages.

---

# Enrich (optional)

```
trackrec enrich --provider musicbrainz recordings/ --dump
trackrec enrich --provider musicbrainz recordings/ --write
```

Install enrichment with `./install.sh --with-enrich`. MusicBrainz is the
available optional provider. Choose it for a single CLI invocation with
`--provider musicbrainz` or set `TRACKREC_ENRICH_PROVIDER=musicbrainz`
to select it for CLI and TUI jobs. In the TUI use `c` to open configuration,
edit the provider, save with `s`, then return to the main view and press `e`.
A missing selection stops the request locally. A historical selection of
`spotify` shows the retirement notice and ends the job. Enrichment runs on
request and has no provider fallback.

The CLI previews by default. A preview or `--dump` may issue MusicBrainz
requests for the selected files. Use `--write` to apply tag changes.
Existing nonempty tags are protected by default. `--force` permits replacing
requested values for an exact match when the source provides those values.
`--dump` requests metadata even when the file's tags are complete. Directory
scans process supported published audio and skip `.part` files and `.stem-work`.

## Spotify Web API retirement

The Spotify Web API adapter was deprecated and disabled in Phase 7 on
11 December 2026 in the development branch. The current CLI and TUI reject
Spotify as an enrichment provider. The former direct backend commands are
offline notices. The installer retires the known copies in
`~/.local/lib/trackrec` and the old flat `~/.local/bin` layout, including
`spotify_apply_tags.py`. If a separate old checkout or installation is in use,
its operator needs to retire it separately. The unreleased historical
`~/.local/bin/trackrec/` application directory blocks the new command at
that path and needs to be moved out of the way before an upgrade.

Spotify's revised developer terms and policy apply to existing developers
from **7 January 2027**. The personal developer terms limit storage of API
content to the immediate needs of an application or applicable legal
requirements. The policy sets limits on applications and standalone
metadata use, with attribution and link-back requirements. The terms also
specify cessation of platform use and deletion of content obtained through
the platform upon termination or a notice of discontinuance. This made a
permanent local API-based tagger a poor fit for TrackRec.
[Spotify announcement](https://developer.spotify.com/blog/2026-12-08-updates-to-spotify-for-developers) ·
[Personal Developer Terms, sections IV and X](https://developer.spotify.com/personal/documentation/terms) ·
[Personal Developer Policy, sections II and III](https://developer.spotify.com/personal/documentation/policy)

The recorder uses the player's local MPRIS interface for playback state and
base tags. This is separate from the Spotify Web API. Independently obtained
metadata also has its own source and terms. Recording and reuse each require
a separate assessment of the applicable rights and terms.
Spotify's developer terms include restrictions on
facilitating permanent copies of Spotify content.
[Personal Developer Terms, section IV](https://developer.spotify.com/personal/documentation/terms)

`TRACKREC_SOURCE_URL`, historical `SPOTIFY_URL` variants, existing index files
and embedded metadata and covers remain readable. A source URL or a
`.spotify_index` line can come from MPRIS and establishes recording identity.
The other tags can have separate provenance. A Spotify field attribution in
`TRACKREC_METADATA` is stronger evidence of former adapter use. Tags such as
`SPOTIFY_TRACK_ID`, `SPOTIFY_LABEL` and `SPOTIFY_AF_*` can help identify likely
historical API data. Canonical title, artist, genre and other tags may have
been written by the recorder, an enrichment job or an external tagger. Older
files and covers often lack enough provenance to resolve that distinction.

Review obligations for already stored API data separately, including any
deletion required on termination. Determine which credentials belong to
retired TrackRec use before deciding how to revoke or remove them. The
installer and commands leave existing `.env` files in place without reading
them. The upgrade performs no cleanup of audio files, tags, covers or indexes.

## MusicBrainz

The MusicBrainz adapter uses public read requests without credentials.
It sends title, artist or identifiers needed for the lookup. CLI and TUI
instances sharing the same user runtime directory space requests at least
one second apart, including retries. Use `--sleep` to increase the interval.
A bounded in-memory cache reuses responses during the batch. Service
errors and network failures get bounded retries. [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API) ·
[Rate limiting and application identification](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting)

Use `--dump` to inspect the recording, release and track decision before
writing. TrackRec accepts an existing MusicBrainz recording, release or
release-track ID after checking the relevant links. An ISRC lookup must
identify one recording and agree with any available title and artist
hints. A text lookup needs an unambiguous title and artist match with
duration within one second. A search score is never used as proof, and
multiple plausible recordings leave the file untouched. A track's version
details, such as a Radio Edit or Extended Mix, are part of the title
comparison. [MusicBrainz recording search fields](https://musicbrainz.org/doc/MusicBrainz_API/Search#Recording)

An exact recording can supply recording tags while several editions
remain possible. TrackRec writes album, album artist, release date, label,
catalogue number and release MBIDs after verifying one release. Track
and disc number and the release-track MBID require one position on that
release. The original source tag, Spotify identifiers and embedded covers
are preserved. `--force` follows the same match rules as the preview.
The existing `--set-genre` flag opts into community genres. MusicBrainz
enrichment does not obtain BPM or keys. [MusicBrainz release model](https://musicbrainz.org/doc/Release) ·
[Picard tag mappings](https://picard-docs.musicbrainz.org/en/latest/appendices/tag_mapping.html)

In the 100-track DJ-library qualification, the adapter reported 24 exact
recordings. Catalogue checks supported 17 recordings and one release.
Default enrichment offered useful new fields for three files, including one
of 45 files with base tags. Extended mixes, remasters and edition matching
had limited coverage in this sample. Of 29 technical failures, 27 exhausted
retries on HTTP 503 and two encountered HTTP 301 for existing IDs. The 503
responses carried a retry delay. IP throttling and overall service load
both remain possible explanations. The adapter keeps redirected IDs
unresolved to preserve the direct identifier checks.
[MusicBrainz rate limiting](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting) ·
[MusicBrainz merged identifiers](https://musicbrainz.org/doc/MusicBrainz_Identifier)

The public MusicBrainz web service is free for non-commercial use.
MetaBrainz offers plans for commercial access. Core catalogue data is CC0.
Supplementary data, including the association of a genre with a recording,
uses CC BY-NC-SA 3.0. Cover Art Archive images have rights held by their
respective owners. TrackRec preserves embedded artwork. Cover downloads
are deferred. [API service terms](https://musicbrainz.org/doc/MusicBrainz_API) ·
[MusicBrainz data licence](https://musicbrainz.org/doc/About/Data_License) ·
[Data categories](https://musicbrainz.org/doc/MusicBrainz_Database#Supplementary_data) ·
[Cover Art Archive](https://coverartarchive.org/)

## Metadata fields and file formats

The common tag layer supports title, artist, album artist, album, release date,
track and disc number, genre, ISRC, label, catalogue number, BPM, initial key,
provider identifiers and JPEG or PNG covers. It stores free-form tags and
field provenance in each format's native tag system.

| Audio | Tag storage and limits |
|---|---|
| FLAC | Vorbis comments and FLAC picture blocks |
| MP3 | ID3v2.3 or v2.4 frames, including native TXXX and APIC. BPM is an integer. ID3v2.3 supports a year or full day for the date. Writing ID3v2.2 is refused. |
| Ogg Vorbis and Ogg Opus | Vorbis-style comments and embedded picture blocks. Other Ogg codecs are outside the supported set. |
| M4A | MP4 atoms and iTunes free-form tags. AAC and ALAC were tested. BPM is an integer. |

MP3 and M4A share the date slot between year and date. A later date request
can refine the year previously saved by enrichment. Existing covers are
preserved by default. An explicit cover replacement updates the front cover
or the first MP4 cover.
Tag changes are applied to a temporary copy in the same directory and
published after the stream opens successfully and the original's file stamp
is rechecked. Writes require a writable regular file with one hard link.

## Provider interface

`trackrec_metadata.py` defines `MetadataProvider.lookup(identifier, fields)`
and `search(query, fields)`. The query carries the source URL, known tags,
provider IDs and file duration. Providers return a `TrackMatch` with an
identifier, confidence and requested field values. Preserve version markers
such as Extended Mix, Radio Edit, remix and remaster when assessing the track
and release. Treat title and artist similarity or ISRC alone as insufficient
when the release or version is unclear. The writer accepts only an exact
match and checks the requested ID for direct lookups.

An omitted field is unknown. A returned `None` marks it unavailable for
that provider and ID. Both leave existing tags intact. `TRACKREC_METADATA`
records the source of each written field and explicitly unavailable fields
for an evaluated ID. MusicBrainz also attributes fields written from an exact
release or release track to that entity. Providers can distinguish
authentication failures, temporary failures and rate limits with the shared
exception types. MusicBrainz implements this contract for lookup and search.

---

# Uninstall

```
trackrec uninstall
```

---

# Post-processing

Normalization previews its plan by default. Write mode requires FFmpeg and ffprobe,
checks the output, and preserves the sample rate of a single audio stream. Copy
mode refuses existing targets. Replace mode preserves the input's permissions
and ownership and refuses symlink inputs.
Directory scans skip `.stem-work` and copies matching the selected suffix
when their corresponding source exists. An explicit file path selects the
file directly.

The stem batch keeps existing results if the probe fails and reports an error.
A result that fails a completed probe is replaced only after its replacement
passes validation. Inputs that share a stem target are reported as collisions.
With the default `KEEP_WAV=0`, a WAV is removed only after a published FLAC is
verified to have the same decoded samples, sample rate and channel count.
WAV files that would be quantized, such as many floating-point WAVs, are kept.
Set `KEEP_WAV=1` to keep all WAVs. If archiving fails, rerun the batch to retry
it without regenerating valid stems. An existing FLAC can complete the retry
if it passes the same audio comparison. A conflicting FLAC is kept alongside
the WAV and reported as an error.

## Stem profiles and remote jobs

The Modern and Pascal profiles are outside the qualified release scope.
The CLI and TUI block local and remote stem jobs by default, including jobs
configured before upgrading. Existing stem settings are kept. For separate
qualification only, set `TRACKREC_ALLOW_UNQUALIFIED_STEMS=1` in the
environment of the CLI or TUI process. The setting is read before
`trackrec.conf`. The standard installer does not install GPU dependencies
or download models.

Local separation needs Docker and compatible NVIDIA drivers and container
runtime. `GPU_PROFILE=modern` uses the CUDA 12.4 recipe and
`GPU_PROFILE=pascal` uses the legacy CUDA 11.8 recipe. `GPU_PROFILE=auto`
uses `nvidia-smi` to select a profile. The Dockerfiles under `scripts/.build/`
are the build recipes. `BUILD=0` uses local images and fails if a needed
image is missing. Fetch the Stemgen image explicitly and use `BUILD=1`
when you intend to build the selected separator image.

The Pascal recipe retains its legacy driver and wheel choices. Its
Audio Separator 0.44.1 package declares NumPy 2 and PyTorch 2.3 minimums
that the pinned stack does not meet. The Modern recipe pins ONNX Runtime
to the CUDA 12.x and cuDNN 9 line to match CUDA 12.4 and PyTorch 2.6.
The CUDA 12.6 wheels documented for PyTorch 2.12 are a candidate for older
GPUs with a compatible driver. A profile change requires a real separation
test on the intended GPUs. [Audio Separator 0.44.1 dependencies](https://pypi.org/pypi/audio-separator/0.44.1/json)
· [ONNX Runtime CUDA matrix](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#requirements)
· [PyTorch 2.12 CUDA support](https://pytorch.org/blog/pytorch-2-12-release-blog/)

Use trusted model files and a private model cache. The default `htdemucs.yaml`
selects the Demucs checkpoint `955717e8-8726e21a.th`. Its SHA-256 is
`8726e21a993978c7ba086d3872e7608d7d5bfca646ca4aca459ffda844faa8b4`.
The legacy Torch pin is affected by CVE-2025-32434. The Modern Torch pin
also predates a later checkpoint-loading fix. Audio Separator 0.44.1's
Demucs loader uses `weights_only=False`, so its checkpoint trust requirement
also applies after a Torch upgrade. [Demucs manifest](https://github.com/facebookresearch/demucs/blob/main/demucs/remote/files.txt)
· [Checkpoint digest](https://huggingface.co/iBoostAI/Demucs-v4/blob/main/955717e8-8726e21a.th)
· [Audio Separator Demucs loader](https://github.com/nomadkaraoke/python-audio-separator/blob/v0.44.1/audio_separator/separator/uvr_lib_v5/demucs/states.py)
· [PyTorch CVE-2025-32434 advisory](https://github.com/pytorch/pytorch/security/advisories/GHSA-53q9-r3pm-6pq6)
· [Later PyTorch checkpoint advisory](https://github.com/pytorch/pytorch/security/advisories/GHSA-63cw-57p8-fm3p)

Remote mode additionally needs SSH and rsync with protected arguments. Each
stem invocation uses `TRACKREC_STEM_MODE` (`off`, `local` or `remote`) and
the executable `TRACKREC_STEM_CMD`. Set `TRACKREC_STEM_REMOTE_HOST` and
`TRACKREC_STEM_REMOTE_BASE` for remote mode. Each remote
call creates a private, unique job on the configured host and uploads the
same top-level audio types as the local batch. Results are staged locally.
Identical existing results can be reused. A conflicting result, interrupted
transfer or processing failure leaves the remote job for inspection and
reports its path. A new invocation uses a fresh job. After a successful
publish, TrackRec removes only the remote directory bearing that job's
marker. Inspect a retained job before manually recovering or deleting it.

## Release recovery

Run the release script on the release branch from the repository root.
If execution stops after writing the generated changelog, committing it,
creating the local tag, or pushing the refs, rerun with the same tag.
It checks the notes and the release commit before resuming. Branch and tag
are pushed atomically. GitHub release creation uses the verified remote tag.

# Regression tests

Run the suite with Python 3, FFmpeg and ffprobe. To exercise installer,
desktop, TUI and remote checks, also provide the recording CLI dependencies,
Mutagen, `desktop-file-validate`, Textual and rsync. Tests use temporary
directories under `/tmp`, synthetic audio, a Docker stub for stems and a
local SSH substitute for rsync. Session tests use simulated MPRIS and
`pactl`, controlled Linux processes and real FFmpeg.

```sh
python3 -B -m unittest discover -s tests -v
```

## Manual recording qualification

Use a dedicated Linux desktop session with PipeWire and an MPRIS player.
Play locally generated test tones and write recordings into a directory made
with `mktemp -d /tmp/trackrec-qualification.XXXXXXXX`. Use the source checkout
and a test configuration. Capture the initial sink, loopback and per-channel
volume for the test stream with `pactl -f json list sink-inputs` and
`pactl list short modules`.

1. Start `trackrec run` with the test player's stream pattern and MPRIS name,
   the temporary output directory and `--min-seconds 0`. Verify that only
   the intended stream moves to `rec`, the status shows a live encoder, and
   the active file has the `.part` suffix. Try a second start and verify that
   it is rejected. With `--listen`, verify that `trackrec status --json`
   includes the numeric loopback ID as a string.
2. Stop from another terminal with `trackrec stop`. Check the exit code,
   decode the published FLAC with FFmpeg using `-xerror` and confirm that
   the saved stream routing and channel volumes were restored. Verify that
   preexisting modules are unchanged, that a repeated stop succeeds, and
   that a new session can start.
3. Repeat with terminal Ctrl+C, TUI Stop and TUI Quit. Compare their final
   process, routing and recording states with those from the CLI stop.
4. In the test session, interrupt the observed encoder with SIGINT after
   it has captured audio. Check for a readable partial recording and verify
   that the duplicate index gained no entry. Repeat with a deliberately
   unavailable test source and verify the encoder failure in JSON status.
5. Introduce a new test stream during a stop and verify that it stays on its
   original output. Also unplug a disposable test output and confirm that
   cleanup either restores to the default output or reports a pending
   journal that can be retried after reconnecting.
6. Play two synthetic tracks with distinct frequency sweeps and a known
   transition. For example, generate two 12-second FLACs in the qualification
   directory with `ffmpeg -f lavfi -i 'aevalsrc=0.25*sin(2*PI*(250*t+50*t*t)):s=44100:d=12' A.flac`
   and repeat with `1800*t+50*t*t` for `B.flac`. Disable crossfade and keep
   playback at normal speed. Alongside TrackRec, record a continuous reference
   from the same `rec.monitor` with `ffmpeg -f pulse -i rec.monitor reference.flac`.
7. Decode the reference and both TrackRec files to mono PCM at the same sample
   rate using, for example, `ffmpeg -i A.flac -map 0:a:0 -ac 1 -ar 44100 -f f32le A.pcm`.
   Align the last 250 ms of the first recording and the first 250 ms of
   the second recording to the reference by cross-correlation. Measure
   `1000 * (start_B - end_A) / sample_rate`, with `end_A` exclusive. A positive
   value gives the missing milliseconds and a negative value gives the overlap.
   Compare both aligned boundaries to the sweep transition in the reference to
   identify audio assigned to the adjacent track. Report the player, format,
   sample rate, event-to-encoder time and sample-based result. Repeat for a
   natural transition and a manual skip, then check pause, seek and a player
   restart for readable partials and correct index behavior.

In three isolated runs per version with real FFmpeg, simulated MPRIS and a
0.7-second probe delay, the median time from the track-change event to observing
the next encoder fell from 1.36 to 0.57 seconds. In the revised runs, the
previous validation was still pending when the next encoder started. Use the
reference comparison to quantify the PipeWire audio gap during desktop qualification.

### Observed recording limits

In isolated tests with VLC 3.0.24, PipeWire 1.6.12 and 48 kHz FLAC, six natural
and manual transitions in 12-second synthetic tracks had gaps of 136 to 309 ms
with the default Pulse capture buffer. Some of the next track's audio appeared
in the preceding file. The next recording also began with 1,024 zero samples
where the continuous reference contained signal. A 20 ms Pulse buffer reduced
the initial zero block to 512 samples. The gaps varied across transitions and
one manual skip was 109 ms longer. TrackRec uses the default capture buffer.

A separate six-second recording qualified for duplicate protection with 192 ms
of signal missing relative to the monitor reference. The decoded duration and
playback position met the completeness checks. In an earlier stress test with
420 ms tracks and a 2.2-second probe delay, the finalization queue reached its
limit and some titles lacked their own files. These measurements used virtual
sinks and synthetic local files. Player behavior and routing affect the result.

---

# License

MIT
