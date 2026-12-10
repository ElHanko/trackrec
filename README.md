# trackrec

Track-aware audio recorder for Linux using **PipeWire** and **MPRIS**.

`trackrec` records audio already being played locally, routes it through a dedicated PipeWire sink, and splits recordings per track using MPRIS playback events.

It provides a **single CLI entrypoint** (`trackrec`) with subcommands, while keeping the internal tools modular.

PipeWire • MPRIS • CLI-first • FLAC/MP3

---

# Features

- Dedicated recording sink (`rec`) – no desktop/system sounds in captures
- Optional loopback for monitoring (listen on/off)
- Track-accurate start/stop via MPRIS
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

```
git clone https://github.com/ElHanko/trackrec.git
cd trackrec
./install.sh
source ~/.profile
```

Installs:
- ~/.local/bin (commands)
- ~/.local/lib/trackrec (app files)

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
and channel volumes. A failed restoration remains in the session journal.
Run `trackrec stop` again to retry it. A new recording can start after recovery
has finished. Sinks and loopbacks created by the session are released, while
existing ones are reused. Stop requests are bounded and report an unconfirmed
shutdown or cleanup as a failure.

Active recordings use temporary `.part` names so post-processing sees only
published audio files. A readable recording interrupted by an encoder failure
is kept as a partial result and is excluded from duplicate tracking. The
Recorder checks that audio decodes and keeps any nonempty file that fails this
check or exceeds the three-second validation budget as a `.part` for inspection.
`trackrec status --json` reports the session phase and encoder state.

---

# Commands

| Command | Description |
|--------|------------|
| trackrec | TUI |
| trackrec run | record |
| trackrec stop | stop |
| trackrec status | status |
| trackrec normalize | normalize |
| trackrec stem | create stems |
| trackrec enrich | metadata |
| trackrec listen on/off | monitor |
| trackrec uninstall | remove |

---

# Config

```
~/.config/trackrec/trackrec.conf
```

---

# Enrich (optional)

```
trackrec enrich recordings/ --write
```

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

# Regression tests

Run the post-processing tests with Python 3, FFmpeg and ffprobe. The audio fixtures
use FLAC, MP3 and AAC. The tests use temporary directories under `/tmp` and a Docker
stub for the stem workflow. Session tests use simulated MPRIS and `pactl`, controlled
Linux processes and real FFmpeg with synthetic audio.

```sh
python3 -B -m unittest discover -s tests -v
```

## Manual recording qualification

Use a dedicated Linux desktop session with PipeWire and an MPRIS player.
Play locally generated test tones and write recordings into a directory made
with `mktemp -d /tmp/trackrec-qualification.XXXXXXXX`. Use the source checkout
and a test configuration. Capture the initial sink, loopback and per-channel
volume for the test stream with `pactl -f json list sink-inputs` and
`pactl -f json list modules`.

1. Start `trackrec run` with the test player's stream pattern and MPRIS name,
   the temporary output directory and `--min-seconds 0`. Verify that only
   the intended stream moves to `rec`, the status shows a live encoder, and
   the active file has the `.part` suffix. Try a second start and verify that
   it is rejected.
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
6. Play two synthetic tracks with distinct tones and a known transition.
   Record the time from the player event to the next encoder start and check
   the audio at both file boundaries. Encoder finalization and audio
   validation are bounded and synchronous in the Recorder event loop. They can
   delay the next capture, so record the observed gap and the test conditions.
   In an isolated GLib experiment, adding a 0.7-second probe delay made the
   first track-change callback take about 0.9 seconds. A second event scheduled
   during that callback was handled about 0.8 seconds late.

---

# License

MIT
