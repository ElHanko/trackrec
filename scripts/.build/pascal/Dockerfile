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

# This legacy CUDA 11.8 stack needs a Pascal GPU qualification before
# upgrading Torch, NumPy and the ONNX Runtime CUDA provider together.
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

# 0.44.1 declares torch>=2.3 and numpy>=2. This profile retains the
# existing legacy override until a compatible hardware run is possible.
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
