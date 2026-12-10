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
stub for the stem workflow.

```sh
python3 -B -m unittest discover -s tests -v
```

---

# License

MIT
