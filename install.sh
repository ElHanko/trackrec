#!/usr/bin/env bash
set -euo pipefail

WITH_ENRICH=0
LINK_MODE=0

for a in "$@"; do
  case "$a" in
    --with-enrich) WITH_ENRICH=1 ;;
    --link) LINK_MODE=1 ;;
    -h|--help)
      cat <<'USAGE'
Usage:
  ./install.sh [--with-enrich] [--link]

Installs trackrec into ~/.local/bin with real files stored under:
  ~/.local/lib/trackrec/

Options:
  --with-enrich   also install optional MusicBrainz enrichment
  --link          link files from the repository instead of copying them
                  (useful for development)
USAGE
      exit 0
      ;;
    *)
      echo "Unknown option: $a" >&2
      exit 2
      ;;
  esac
done

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_SRC="$PROJECT_DIR/bin"
BIN_DST="$HOME/.local/bin"
APP_DIR="$HOME/.local/lib/trackrec"
PROFILE="$HOME/.profile"

CFG_DIR="$HOME/.config/trackrec"
CFG_FILE="$CFG_DIR/trackrec.conf"
SCRIPT_DIR="$BIN_SRC"

for cmd in python3 pactl ffmpeg ffprobe timeout install mv ln readlink find sort stat mktemp; do
  command -v "$cmd" >/dev/null 2>&1 || { echo "Missing command: $cmd" >&2; exit 3; }
done
if ! python3 -B -c 'import sys; assert sys.version_info >= (3, 10); import dbus; from gi.repository import GLib' \
     >/dev/null 2>&1; then
  echo "TrackRec requires system Python 3.10+, dbus-python and PyGObject (GLib)." >&2
  exit 3
fi
if [[ "$WITH_ENRICH" -eq 1 ]] && ! python3 -B -c 'import mutagen' >/dev/null 2>&1; then
  echo "Optional enrichment requires Mutagen for system Python." >&2
  exit 3
fi

# shellcheck source=bin/trackrec-config.sh
source "$SCRIPT_DIR/trackrec-config.sh"
if [[ -L "$CFG_FILE" || ( -e "$CFG_FILE" && ! -f "$CFG_FILE" ) ]]; then
  echo "Expected a regular configuration file at $CFG_FILE" >&2
  exit 2
fi
load_trackrec_config "$CFG_FILE"

CORE_TOOLS=(
  trackrec
  trackrec-enrich-spot
  trackrec-enrich-spot.py
  trackrec-recorder.py
  trackrec-listen-off
  trackrec-listen-on
  trackrec-normalize
  trackrec-route
  trackrec-run
  trackrec-session.py
  trackrec_identity.py
  trackrec_runtime.py
  trackrec_config.py
  trackrec-config.sh
  trackrec-setup
  trackrec-status
  trackrec-stem
  trackrec-stop
  trackrec-tui
  trackrec-uninstall
)

WRAPPER_TOOLS=(
  trackrec
  trackrec-uninstall
)

ENRICH_TOOLS=(
  trackrec-enrich
  trackrec-enrich-musicbrainz.py
  trackrec_metadata.py
  trackrec_musicbrainz.py
  trackrec_tags.py
)

# Older installers placed these API clients directly in the command directory.
LEGACY_SPOTIFY_TOOLS=(
  "$BIN_DST/trackrec-enrich-spot"
  "$BIN_DST/trackrec-enrich-spot.py"
  "$BIN_DST/spotify_apply_tags.py"
  "$APP_DIR/spotify_apply_tags.py"
)

ALL_TOOLS=("${CORE_TOOLS[@]}")
if [[ "$WITH_ENRICH" -eq 1 ]]; then
  ALL_TOOLS+=("${ENRICH_TOOLS[@]}")
fi

detect_sample_rate() {
  local rate=""

  if command -v pw-metadata >/dev/null 2>&1; then
    rate="$(
      timeout 2 pw-metadata -n settings 0 2>/dev/null \
        | sed -n "s/.*key:'clock\.rate' value:'\([0-9][0-9]*\)'.*/\1/p" \
        | head -n1
    )"
  fi

  case "$rate" in
    44100|48000) printf '%s\n' "$rate"; return 0 ;;
    *) return 1 ;;
  esac
}

choose_sample_rate() {
  local detected="$1"
  local choice=""

  echo >&2
  echo "Select trackrec sample rate:" >&2

  if [[ "$detected" == "44100" ]]; then
    echo "  1) use detected system rate: 44100 Hz (recommended)" >&2
    echo "  2) use 48000 Hz instead" >&2
    read -r -p "Choice [1-2] (default: 1): " choice
    case "${choice:-1}" in
      1) printf '%s\n' "44100" ;;
      2) printf '%s\n' "48000" ;;
      *) echo "Invalid choice, using detected rate: 44100 Hz" >&2; printf '%s\n' "44100" ;;
    esac
  elif [[ "$detected" == "48000" ]]; then
    echo "  1) use detected system rate: 48000 Hz (recommended)" >&2
    echo "  2) use 44100 Hz instead" >&2
    read -r -p "Choice [1-2] (default: 1): " choice
    case "${choice:-1}" in
      1) printf '%s\n' "48000" ;;
      2) printf '%s\n' "44100" ;;
      *) echo "Invalid choice, using detected rate: 48000 Hz" >&2; printf '%s\n' "48000" ;;
    esac
  else
    echo "Could not detect PipeWire sample rate automatically." >&2
    echo "  1) 44100 Hz" >&2
    echo "  2) 48000 Hz" >&2
    read -r -p "Choice [1-2] (default: 1): " choice
    case "${choice:-1}" in
      1) printf '%s\n' "44100" ;;
      2) printf '%s\n' "48000" ;;
      *) echo "Invalid choice, using 44100 Hz" >&2; printf '%s\n' "44100" ;;
    esac
  fi
}

# Preflight the source files and existing targets before changing the installation.
for name in "${ALL_TOOLS[@]}"; do
  [[ -f "$BIN_SRC/$name" ]] || { echo "Missing file: $BIN_SRC/$name" >&2; exit 1; }
  [[ ! -d "$APP_DIR/$name" ]] || { echo "Expected a file at $APP_DIR/$name" >&2; exit 1; }
done
for name in "${ENRICH_TOOLS[@]}"; do
  [[ ! -d "$APP_DIR/$name" ]] || { echo "Expected a file at $APP_DIR/$name" >&2; exit 1; }
done
for name in "${WRAPPER_TOOLS[@]}"; do
  [[ ! -d "$BIN_DST/$name" ]] || { echo "Expected a file at $BIN_DST/$name" >&2; exit 1; }
done
for target in "${LEGACY_SPOTIFY_TOOLS[@]}"; do
  [[ ! -d "$target" ]] || { echo "Expected a file at $target" >&2; exit 1; }
done

INITIAL_SAMPLE_RATE=44100
if [[ ! -v TRACKREC_SAMPLE_RATE ]]; then
  DETECTED_SAMPLE_RATE="$(detect_sample_rate || true)"
  if [[ -t 0 && -t 1 ]]; then
    INITIAL_SAMPLE_RATE="$(choose_sample_rate "$DETECTED_SAMPLE_RATE")"
  else
    INITIAL_SAMPLE_RATE="${DETECTED_SAMPLE_RATE:-44100}"
  fi
fi

defaults=(
  'TRACKREC_OUTDIR=$HOME/recordings' TRACKREC_MIN_SECONDS=30
  TRACKREC_FORMAT=flac TRACKREC_COMP=5 TRACKREC_MP3_BITRATE=320k
  "TRACKREC_SAMPLE_RATE=$INITIAL_SAMPLE_RATE" TRACKREC_AUTOSKIP=0 TRACKREC_AUTOSKIP_DELAY=5
  TRACKREC_LISTEN=0 TRACKREC_FOLLOW=1 TRACKREC_FOLLOW_INTERVAL=1
  TRACKREC_DEDUPE=1 TRACKREC_FORCE_VOLUME=1
  TRACKREC_STEM_MODE=off TRACKREC_STEM_CMD= TRACKREC_STEM_REMOTE_HOST= TRACKREC_STEM_REMOTE_BASE=
)
if [[ "$WITH_ENRICH" -eq 1 ]]; then
  defaults+=(TRACKREC_ENRICH_PROVIDER= TRACKREC_ENRICH_WRITE=0 TRACKREC_ENRICH_FORCE=0 TRACKREC_ENRICH_SET_YEAR=1
            TRACKREC_ENRICH_SET_DATE=0 TRACKREC_ENRICH_SET_GENRE=0)
fi
updates=("TRACKREC_TUI_ENABLE_ENRICH=$WITH_ENRICH")
for assignment in "${defaults[@]}"; do
  if [[ ! -v ${assignment%%=*} ]]; then
    updates+=("$assignment")
  fi
done

mkdir -p -- "${TRACKREC_OUTDIR:-$HOME/recordings}"
mkdir -p -- "$CFG_DIR" "$BIN_DST" "$APP_DIR"
chmod 700 -- "$CFG_DIR"

staging="$(mktemp -d -- "$APP_DIR/.install.XXXXXXXX")"
trap 'rm -rf -- "$staging"' EXIT
install_tool() {
  local name="$1" target="$2"
  if [[ "$LINK_MODE" -eq 1 ]]; then
    ln -sfnT -- "$BIN_SRC/$name" "$target"
  else
    install -m 755 -- "$BIN_SRC/$name" "$staging/$name"
    mv -fT -- "$staging/$name" "$target"
  fi
}

for name in "${ALL_TOOLS[@]}"; do
  install_tool "$name" "$APP_DIR/$name"
done
for target in "${LEGACY_SPOTIFY_TOOLS[@]}"; do
  [[ -e "$target" || -L "$target" ]] || continue
  case "${target##*/}" in
    trackrec-enrich-spot) install_tool trackrec-enrich-spot "$target" ;;
    *) install_tool trackrec-enrich-spot.py "$target" ;;
  esac
done

if [[ "$WITH_ENRICH" -eq 0 ]]; then
  for name in "${ENRICH_TOOLS[@]}"; do
    rm -f -- "$APP_DIR/$name"
  done
  rm -f -- "$HOME/.local/share/applications/trackrec-enrich-recordings.desktop" \
    "$HOME/.local/bin/trackrec-launcher/enrich-recordings.sh"
fi

LEGACY_WRAPPERS=(
  trackrec-run trackrec-status trackrec-stop trackrec-setup trackrec-route
  trackrec-listen-on trackrec-listen-off trackrec-normalize trackrec-stem trackrec-tui trackrec-enrich
)
for name in "${LEGACY_WRAPPERS[@]}"; do
  rm -f -- "$BIN_DST/$name"
done

for name in "${WRAPPER_TOOLS[@]}"; do
  cat > "$staging/wrapper" <<EOF
#!/usr/bin/env bash
set -euo pipefail
exec "\$HOME/.local/lib/trackrec/$name" "\$@"
EOF
  chmod 755 -- "$staging/wrapper"
  mv -fT -- "$staging/wrapper" "$BIN_DST/$name"
done

python3 -B "$SCRIPT_DIR/trackrec_config.py" write "$CFG_FILE" "${updates[@]}"

if ! grep -q 'HOME/.local/bin' "$PROFILE" 2>/dev/null; then
  echo "Updating $PROFILE to include ~/.local/bin in PATH ..."
  cat >> "$PROFILE" <<'EOP'

# add user-local binaries
if [ -d "$HOME/.local/bin" ]; then
  case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) PATH="$HOME/.local/bin:$PATH" ;;
  esac
fi
EOP
else
  echo "$PROFILE already mentions ~/.local/bin"
fi


if ! python3 -B -c 'from textual.app import App' >/dev/null 2>&1 &&
   { [[ "$LINK_MODE" -ne 1 || ! -x "$PROJECT_DIR/.venv/bin/python" ]] ||
     ! "$PROJECT_DIR/.venv/bin/python" -B -c 'from textual.app import App' >/dev/null 2>&1; }; then
  echo "Optional TUI requires Textual. The recording CLI is installed." >&2
fi

printf 'Installed TrackRec in %s\nConfiguration in %s\n' "$APP_DIR" "$CFG_FILE"
printf 'Use trackrec help for commands and trackrec uninstall to remove the installation.\n'
