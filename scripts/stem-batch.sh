#!/usr/bin/env bash
set -u
set -o pipefail

# ==========================
#  Basis / Pfade
# ==========================
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ==========================
#  CLI Args (optional)
# ==========================
INPUT_DIR=""
OUTPUT_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --input-dir)
      [[ $# -ge 2 ]] || { echo "--input-dir benötigt einen Wert" >&2; exit 2; }
      INPUT_DIR="$2"
      shift 2
      ;;
    --output-dir)
      [[ $# -ge 2 ]] || { echo "--output-dir benötigt einen Wert" >&2; exit 2; }
      OUTPUT_DIR="$2"
      shift 2
      ;;
    -h|--help)
      cat <<'HELP'
Nutzung:
  stem-batch.sh [--input-dir ORDNER] [--output-dir ORDNER]

GPU-Profile über Umgebungsvariablen:
  GPU_PROFILE=auto      GPU automatisch erkennen (Standard)
  GPU_PROFILE=pascal    Pascal-Image mit CUDA 11.8
  GPU_PROFILE=modern    Modernes Image mit CUDA 12.4

Kompatibler Alt-Schalter:
  USE_DEFAULT_IMAGE=1   entspricht GPU_PROFILE=modern
  USE_DEFAULT_IMAGE=0   entspricht GPU_PROFILE=pascal

Weitere Optionen:
  BUILD=1               gewähltes Image neu bauen
  KEEP_WORK=1           getrennte FLAC-Stems behalten
  KEEP_WAV=1            WAV-Eingaben nicht nach FLAC konvertieren/löschen
  MODEL=...             Audio-Separator-Modell, Standard: htdemucs.yaml
  STEM_CODEC=aac        Codec des erzeugten .stem.mp4
HELP
      exit 0
      ;;
    *)
      echo "Unbekanntes Argument: $1" >&2
      exit 2
      ;;
  esac
done

# Fallback auf altes Verhalten
INPUT="${INPUT_DIR:-$BASE/input}"
OUTPUT="${OUTPUT_DIR:-$BASE/output}"

mkdir -p -- "$INPUT" "$OUTPUT" || exit 1
INPUT="$(realpath -- "$INPUT")" || exit 1
OUTPUT="$(realpath -- "$OUTPUT")" || exit 1

if [[ -n "$INPUT_DIR" ]]; then
  WORK="$INPUT/.stem-work"
else
  WORK="$BASE/work"
fi

WORK="$(realpath -m -- "$WORK")" || exit 1
MODEL_CACHE="$(realpath -m -- "${MODEL_CACHE:-$BASE/models}")" || exit 1

# ==========================
#  Optionen (Env)
# ==========================
KEEP_WORK="${KEEP_WORK:-0}"
KEEP_WAV="${KEEP_WAV:-0}"
MODEL="${MODEL:-htdemucs.yaml}"
BUILD="${BUILD:-0}"
COPY_TAGS="${COPY_TAGS:-1}"
STEM_CODEC="${STEM_CODEC:-aac}"
ONLY_FLAC="${ONLY_FLAC:-0}"

# GPU_PROFILE ist der neue Schalter. USE_DEFAULT_IMAGE bleibt kompatibel.
GPU_PROFILE="${GPU_PROFILE:-${STEM_GPU_PROFILE:-}}"
if [[ -z "$GPU_PROFILE" ]]; then
  if [[ -n "${USE_DEFAULT_IMAGE+x}" ]]; then
    case "$USE_DEFAULT_IMAGE" in
      1) GPU_PROFILE="modern" ;;
      0) GPU_PROFILE="pascal" ;;
      *) echo "USE_DEFAULT_IMAGE muss 0 oder 1 sein" >&2; exit 2 ;;
    esac
  else
    GPU_PROFILE="auto"
  fi
fi

RUN_LOG="$BASE/run-$(date +%F_%H%M%S).log"

PASCAL_IMAGE="${PASCAL_IMAGE:-audio-separator:pascal-cu118}"
MODERN_IMAGE="${MODERN_IMAGE:-audio-separator:modern-cu124}"
PASCAL_AUDIO_SEPARATOR_VERSION="${PASCAL_AUDIO_SEPARATOR_VERSION:-0.44.1}"
MODERN_AUDIO_SEPARATOR_VERSION="${MODERN_AUDIO_SEPARATOR_VERSION:-0.44.2}"

STEMGEN_IMAGE="${STEMGEN_IMAGE:-aclmb/stemgen:v0.4.0-cuda}"

log()   { echo "[INFO] $*" >>"$RUN_LOG"; }
warn()  { echo "[WARN] $*" >>"$RUN_LOG"; }
error() { echo "[ERROR] $*" | tee -a "$RUN_LOG" >&2; }

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || {
    error "'$1' fehlt."
    exit 1
  }
}

docker_image_exists() {
  docker image inspect "$1" >/dev/null 2>&1
}

# ==========================
#  Ordner
# ==========================
mkdir -p -- "$WORK" "$MODEL_CACHE" || exit 1

echo "=== STEM TOOL CLEAN ===" | tee -a "$RUN_LOG"

# ==========================
#  Input sammeln (case-insensitive)
# ==========================
shopt -s nullglob nocaseglob

if [[ "$ONLY_FLAC" -eq 1 ]]; then
  files=("$INPUT"/*.flac)
else
  files=("$INPUT"/*.mp3 "$INPUT"/*.wav "$INPUT"/*.flac)
fi

if [[ ${#files[@]} -eq 0 ]]; then
  warn "Keine Input-Dateien gefunden."
  exit 0
fi

# ==========================
#  Docker Images bauen
# ==========================
build_pascal_image() {
  local build_dir="$BASE/.build/pascal"
  mkdir -p "$build_dir"

  cat > "$build_dir/Dockerfile" <<'DOCKERFILE'
FROM nvidia/cuda:11.8.0-base-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive
ENV PIP_NO_CACHE_DIR=1

ARG AUDIO_SEPARATOR_VERSION=0.44.1

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    ca-certificates \
    ffmpeg \
    git \
    python3 \
    python3-pip \
  && rm -rf /var/lib/apt/lists/*

RUN python3 -m pip install --upgrade pip setuptools wheel

# Bewusst konservativer Pascal-/CUDA-11.8-Stack.
RUN python3 -m pip install "numpy<2"

RUN python3 -m pip install \
    torch==2.2.2+cu118 \
    torchvision==0.17.2+cu118 \
    torchaudio==2.2.2+cu118 \
    --index-url https://download.pytorch.org/whl/cu118

RUN python3 -m pip install \
    coloredlogs \
    flatbuffers \
    packaging \
    protobuf \
    sympy

RUN python3 -m pip install \
    onnxruntime-gpu \
    --index-url https://aiinfra.pkgs.visualstudio.com/PublicPackages/_packaging/onnxruntime-cuda-11/pypi/simple/

RUN python3 -m pip install --no-deps \
    "audio-separator==${AUDIO_SEPARATOR_VERSION}"

RUN python3 -m pip install \
    "requests>=2" \
    "librosa>=0.10" \
    "samplerate==0.1.0" \
    "six>=1.16" \
    tqdm \
    "pydub>=0.25" \
    "julius>=0.2" \
    "diffq>=0.2" \
    "einops>=0.7" \
    pyyaml \
    ml_collections \
    "resampy>=0.4" \
    "beartype==0.18.5" \
    "rotary-embedding-torch==0.6.1" \
    "scipy>=1.13,<1.14" \
    "soundfile>=0.12" \
    "demucs==4.0.0"

# Beim Image-Build ist keine GPU verfügbar. Deshalb nur Imports/Versionen prüfen.
RUN python3 - <<'PY'
import torch
import audio_separator

print("PyTorch:", torch.__version__)
print("CUDA Runtime:", torch.version.cuda)
print("audio-separator import: OK")

assert torch.__version__.startswith("2.2.2")
assert torch.version.cuda == "11.8"
PY

ENTRYPOINT ["audio-separator"]
DOCKERFILE

  echo "[BUILD] Baue Pascal-Image: $PASCAL_IMAGE"
  docker build \
    --build-arg "AUDIO_SEPARATOR_VERSION=$PASCAL_AUDIO_SEPARATOR_VERSION" \
    -t "$PASCAL_IMAGE" \
    "$build_dir"
}

build_modern_image() {
  local build_dir="$BASE/.build/modern-cu124"
  mkdir -p "$build_dir"

  cat > "$build_dir/Dockerfile" <<'DOCKERFILE'
FROM nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive
ENV PIP_NO_CACHE_DIR=1

ARG AUDIO_SEPARATOR_VERSION=0.44.2

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    ca-certificates \
    ffmpeg \
    python3 \
    python3-pip \
  && rm -rf /var/lib/apt/lists/*

RUN python3 -m pip install --upgrade pip setuptools wheel

# Fest gepinnter moderner CUDA-12.4-Stack für aktuelle NVIDIA-GPUs.
RUN python3 -m pip install \
    torch==2.6.0 \
    torchvision==0.21.0 \
    torchaudio==2.6.0 \
    --index-url https://download.pytorch.org/whl/cu124

# Der bereits installierte Torch-Stack erfüllt torch>=2.3 und wird daher nicht ersetzt.
RUN python3 -m pip install \
    "audio-separator[gpu]==${AUDIO_SEPARATOR_VERSION}" \
    "demucs==4.0.0"

RUN python3 -m pip check

# Beim Image-Build ist keine GPU verfügbar. Deshalb nur Imports/Versionen prüfen.
RUN python3 - <<'PY'
import torch
import audio_separator

print("PyTorch:", torch.__version__)
print("CUDA Runtime:", torch.version.cuda)
print("audio-separator import: OK")

assert torch.__version__.startswith("2.6.0")
assert torch.version.cuda == "12.4"
PY

ENTRYPOINT ["audio-separator"]
DOCKERFILE

  echo "[BUILD] Baue modernes Image: $MODERN_IMAGE"
  docker build \
    --build-arg "AUDIO_SEPARATOR_VERSION=$MODERN_AUDIO_SEPARATOR_VERSION" \
    -t "$MODERN_IMAGE" \
    "$build_dir"
}

# ==========================
#  GPU-Profil wählen
# ==========================
detect_gpu_profile() {
  local compute_cap=""
  local compute_major=""
  local gpu_name=""

  need_cmd nvidia-smi

  compute_cap="$(
    nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null \
      | head -n1 \
      | tr -d '[:space:]'
  )"

  if [[ "$compute_cap" =~ ^([0-9]+)\.([0-9]+)$ ]]; then
    compute_major="${BASH_REMATCH[1]}"

    if (( compute_major <= 6 )); then
      printf '%s\n' "pascal"
    else
      printf '%s\n' "modern"
    fi
    return 0
  fi

  gpu_name="$(
    nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null \
      | head -n1
  )"

  case "$gpu_name" in
    *GTX\ 10*|*Quadro\ P*|*Tesla\ P*|*P100*|*P40*|*P4*)
      printf '%s\n' "pascal"
      ;;
    "")
      error "GPU konnte nicht erkannt werden. Setze GPU_PROFILE=pascal oder modern."
      exit 2
      ;;
    *)
      printf '%s\n' "modern"
      ;;
  esac
}

need_cmd docker

prepare_separator() {
  if [[ "$GPU_PROFILE" == "auto" ]]; then
    GPU_PROFILE="$(detect_gpu_profile)"
  fi

  case "$GPU_PROFILE" in
    pascal)
      SEPARATOR_IMAGE="$PASCAL_IMAGE"
      if [[ "$BUILD" -eq 1 ]] || ! docker_image_exists "$SEPARATOR_IMAGE"; then
        build_pascal_image || exit 1
      fi
      ;;
    modern)
      SEPARATOR_IMAGE="$MODERN_IMAGE"
      if [[ "$BUILD" -eq 1 ]] || ! docker_image_exists "$SEPARATOR_IMAGE"; then
        build_modern_image || exit 1
      fi
      ;;
    *)
      error "Ungültiges GPU_PROFILE: $GPU_PROFILE (erlaubt: auto, pascal, modern)"
      exit 2
      ;;
  esac

  echo "[INFO] GPU-Profil: $GPU_PROFILE" | tee -a "$RUN_LOG"
  echo "[INFO] Image     : $SEPARATOR_IMAGE" | tee -a "$RUN_LOG"

  # ==========================
  #  CUDA-Laufzeittest
  # ==========================
  docker run --rm \
    --gpus all \
    --entrypoint python3 \
    "$SEPARATOR_IMAGE" \
    -c '
import torch

print("PyTorch:", torch.__version__)
print("CUDA Runtime:", torch.version.cuda)
print("CUDA verfügbar:", torch.cuda.is_available())

if torch.cuda.is_available():
    print("GPU:", torch.cuda.get_device_name(0))

raise SystemExit(0 if torch.cuda.is_available() else 1)
' || {
    error "CUDA im gewählten Image nicht verfügbar"
    exit 1
  }
}

# ==========================
#  Stemgen vorbereiten
# ==========================
if ! docker_image_exists "$STEMGEN_IMAGE"; then
  echo "[PULL] Lade Stemgen-Image: $STEMGEN_IMAGE"

  docker pull "$STEMGEN_IMAGE" || {
    error "Stemgen-Image konnte nicht geladen werden: $STEMGEN_IMAGE"
    exit 1
  }
fi

case "$STEM_CODEC" in
  aac|alac|flac|opus)
    STEMGEN_CODEC_ARGS=(--codec "$STEM_CODEC")
    ;;
  *)
    error "Ungültiger STEM_CODEC: $STEM_CODEC (erlaubt: aac, alac, flac, opus)"
    exit 2
    ;;
esac

STEMGEN_TAG_ARGS=()
if [[ "$COPY_TAGS" -eq 1 ]]; then
  STEMGEN_TAG_ARGS=(--copy-id3tags-from-mastered)
fi

probe_audio_file() {
  local file="$1"
  shift
  docker run --rm -v "${file%/*}:/output:ro" --entrypoint ffprobe \
    "$STEMGEN_IMAGE" -v error "$@" "/output/${file##*/}"
}

# 1: ungültige Ausgabe. 2: ein Prüfwerkzeug hat kein Ergebnis geliefert.
validate_stem_file() {
  local file="$1" probe
  [[ -f "$file" && ! -L "$file" && -s "$file" ]] || return 1
  probe="$(probe_audio_file "$file" -select_streams a \
    -count_packets -show_entries stream=index,nb_read_packets:format=duration \
    -of default=noprint_wrappers=1)" || return 2
  awk -F= '
    $1 == "index" && $2 ~ /^[0-9]+$/ { ++tracks }
    $1 == "nb_read_packets" && $2 ~ /^[1-9][0-9]*$/ { ++tracks_with_audio }
    $1 == "duration" && $2 ~ /^[0-9]+([.][0-9]+)?$/ { duration = $2 }
    END { exit !(tracks == 5 && tracks_with_audio == tracks && duration + 0 > 1) }
  ' <<< "$probe"
}

audio_hash() {
  # Widen to Float64 or signed 64-bit PCM without reducing source precision.
  # FFmpeg's default hash encoding (s16) can hide quantization.
  ffmpeg -nostdin -v error -xerror -i "$1" -map 0:a:0 \
    -c:a "$2" -f hash -hash sha256 -
}

archive_wav() (
  local src="$1" dst="$2" archive="$2" staging=""
  local original current source_spec format probe source_hash archive_hash verified hash_codec
  if [[ -L "$src" || -L "$dst" ]] ||
     ! original="$(stat -c '%d:%i:%s:%y:%z' -- "$src")"; then
    error "WAV oder FLAC-Ziel nicht sicher prüfbar, WAV bleibt erhalten: $src"
    return 1
  fi
  if ! source_spec="$(probe_audio_file "$src" -select_streams a \
      -show_entries stream=sample_fmt,sample_rate,channels -of csv=p=0)" ||
     [[ ! "$source_spec" =~ ^(u8p?|s16p?|s32p?|s64p?|fltp?|dblp?),([1-9][0-9]*,[1-9][0-9]*)$ ]]; then
    error "WAV-Audioformat nicht eindeutig, WAV bleibt erhalten: $src"
    return 1
  fi
  hash_codec=pcm_f64le
  [[ "${BASH_REMATCH[1]}" != s64* ]] || hash_codec=pcm_s64le
  format="${BASH_REMATCH[2]}"

  if [[ ! -e "$dst" ]]; then
    trap 'if [[ -n "$staging" ]]; then rm -rf -- "$staging" || exit 1; fi' EXIT
    if ! staging="$(mktemp -d -- "$OUTPUT/.trackrec-stem.XXXXXXXX")"; then
      error "Temporäres FLAC-Ziel konnte nicht angelegt werden, WAV bleibt erhalten: $src"
      return 1
    fi
    archive="$staging/archive"
    if ! ffmpeg -nostdin -v error -xerror -i "$src" -map 0:a:0 -c:a flac -f flac "$archive"; then
      error "FLAC-Konvertierung fehlgeschlagen, WAV bleibt erhalten: $src"
      return 1
    fi
  fi

  if [[ ! -f "$archive" || ! -s "$archive" ]] ||
     ! verified="$(stat -c '%d:%i:%s:%y' -- "$archive")" ||
     ! probe="$(probe_audio_file "$archive" -select_streams a -count_packets \
       -show_entries stream=codec_name,sample_rate,channels,nb_read_packets -of csv=p=0)" ||
     [[ ! "$probe" =~ ^flac,${format},[1-9][0-9]*$ ]] ||
     ! source_hash="$(audio_hash "$src" "$hash_codec")" ||
     ! archive_hash="$(audio_hash "$archive" "$hash_codec")" ||
     [[ ! "$source_hash" =~ ^SHA256=[[:xdigit:]]{64}$ ]]; then
    error "FLAC-Prüfung fehlgeschlagen, WAV bleibt erhalten: $src"
    return 1
  fi
  if [[ "$source_hash" != "$archive_hash" ]]; then
    if [[ -z "$staging" ]]; then
      error "Vorhandene FLAC hat andere Audiosamples, WAV bleibt erhalten: $dst"
      return 1
    fi
    echo "[KEEP] Konvertierung ändert Audiosamples, WAV bleibt erhalten: $src"
    return 0
  fi
  if [[ -n "$staging" ]] && { ! mv -nT -- "$archive" "$dst" || [[ -e "$archive" ]]; }; then
    error "FLAC konnte nicht ohne Überschreiben abgelegt werden, WAV bleibt erhalten: $src"
    return 1
  fi
  if [[ -L "$src" || -L "$dst" ]] ||
     ! current="$(stat -c '%d:%i:%s:%y:%z' -- "$src")" || [[ "$current" != "$original" ]] ||
     ! current="$(stat -c '%d:%i:%s:%y' -- "$dst")" || [[ "$current" != "$verified" ]]; then
    error "WAV oder FLAC wurde während der Archivierung geändert, WAV bleibt erhalten: $src"
    return 1
  fi
  if ! rm -- "$src"; then
    error "WAV konnte nach der FLAC-Konvertierung nicht entfernt werden: $src"
    return 1
  fi
)

process_stem() (
  local file="$1" out="$2" previous="$3"
  local name="${file##*/}" stemdir="" staging="" staged_file role current

  # Installed as the EXIT trap for this file.
  # shellcheck disable=SC2329
  cleanup() {
    local failed=0
    if [[ -n "$staging" ]]; then
      rm -rf -- "$staging" || failed=1
    fi
    if [[ -n "$stemdir" ]]; then
      if [[ "$KEEP_WORK" -eq 0 ]]; then
        rm -rf -- "$stemdir" || failed=1
      else
        echo "[INFO] Getrennte Spuren: $stemdir"
      fi
    fi
    if [[ "$failed" -ne 0 ]]; then
      error "Temporäre Dateien konnten nicht entfernt werden: $name"
      exit 1
    fi
  }
  trap 'cleanup' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if ! stemdir="$(mktemp -d -- "$WORK/stems.XXXXXXXX")" ||
     ! staging="$(mktemp -d -- "$OUTPUT/.trackrec-stem.XXXXXXXX")"; then
    error "Arbeitsverzeichnis konnte nicht erstellt werden: $name"
    return 1
  fi
  staged_file="$staging/${out##*/}"

  if ! docker run --rm \
    --gpus all \
    -v "$INPUT:/input:ro" \
    -v "$stemdir:/output" \
    -v "$MODEL_CACHE:/models" \
    "$SEPARATOR_IMAGE" \
    "/input/$name" \
    --output_dir /output \
    --model_file_dir /models \
    --output_format flac \
    --custom_output_names '{"vocals":"vocals","drums":"drums","bass":"bass","other":"other"}' \
    -m "$MODEL"; then
    error "Separation fehlgeschlagen: $name"
    return 1
  fi

  for role in vocals drums bass other; do
    if [[ ! -f "$stemdir/$role.flac" || -L "$stemdir/$role.flac" || ! -s "$stemdir/$role.flac" ]]; then
      error "Stem fehlt oder ist leer ($role): $name"
      return 1
    fi
  done

  if ! docker run --rm \
    -v "$INPUT:/input:ro" \
    -v "$stemdir:/stems:ro" \
    -v "$staging:/output" \
    "$STEMGEN_IMAGE" create \
    --verbose \
    --force \
    "${STEMGEN_CODEC_ARGS[@]}" \
    "${STEMGEN_TAG_ARGS[@]}" \
    --mastered "/input/$name" \
    --drum /stems/drums.flac \
    --bass /stems/bass.flac \
    --other /stems/other.flac \
    --vocal /stems/vocals.flac \
    "/output/${out##*/}"; then
    error "Stemgen fehlgeschlagen: $name"
    return 1
  fi
  if ! validate_stem_file "$staged_file"; then
    error "Neue Stem-Datei konnte nicht mit 5 Audiospuren und plausibler Laufzeit bestätigt werden: $name"
    return 1
  fi

  if [[ -n "$previous" ]]; then
    if [[ -L "$out" ]] || ! current="$(stat -c '%d:%i:%s:%y:%z' -- "$out")" ||
       [[ "$current" != "$previous" ]]; then
      error "Stem-Ziel wurde während der Verarbeitung geändert: $out"
      return 1
    fi
    if ! mv -fT -- "$staged_file" "$out"; then
      error "Vorhandene Stem-Datei konnte nicht ersetzt werden: $out"
      return 1
    fi
  elif ! mv -nT -- "$staged_file" "$out" || [[ -e "$staged_file" ]]; then
    error "Stem-Datei konnte nicht ohne Überschreiben abgelegt werden: $out"
    return 1
  fi

)

declare -A target_counts=()
for file in "${files[@]}"; do
  name="${file##*/}"
  target="${name%.*}.stem.mp4"
  target_counts["$target"]=$((${target_counts["$target"]:-0} + 1))
done

ok=0
skipped=0
fail=0
separator_ready=0
for file in "${files[@]}"; do
  name="${file##*/}"
  target="${name%.*}.stem.mp4"
  out="$OUTPUT/$target"
  previous=""

  if [[ "${target_counts["$target"]}" -gt 1 ]]; then
    error "Mehrere Eingabedateien haben dasselbe Stem-Ziel: $target ($name)"
    fail=$((fail + 1))
    continue
  fi
  if [[ -e "$out" || -L "$out" ]]; then
    if [[ -L "$out" || ! -f "$out" ]] || ! previous="$(stat -c '%d:%i:%s:%y:%z' -- "$out")"; then
      error "Stem-Ziel ist keine prüfbare reguläre Datei: $out"
      fail=$((fail + 1))
      continue
    fi
    if validate_stem_file "$out"; then
      echo "[SKIP] Gültige Stem-Datei existiert bereits: $out"
      if [[ "${file,,}" == *.wav && "$KEEP_WAV" -eq 0 ]] &&
         ! archive_wav "$file" "$OUTPUT/${name%.*}.flac"; then
        fail=$((fail + 1))
        continue
      fi
      skipped=$((skipped + 1))
      continue
    elif [[ "$?" -ne 1 ]]; then
      error "Vorhandene Stem-Datei konnte nicht geprüft werden und bleibt erhalten: $out"
      fail=$((fail + 1))
      continue
    fi
  fi

  if [[ "$separator_ready" -eq 0 ]]; then
    prepare_separator
    separator_ready=1
  fi
  if process_stem "$file" "$out" "$previous" &&
     { [[ "${file,,}" != *.wav || "$KEEP_WAV" -ne 0 ]] ||
       archive_wav "$file" "$OUTPUT/${name%.*}.flac"; }; then
    echo "[OK] $name"
    ok=$((ok + 1))
  else
    fail=$((fail + 1))
  fi
done

echo "[DONE] ok=$ok skipped=$skipped fail=$fail"
[[ "$fail" -eq 0 ]]
