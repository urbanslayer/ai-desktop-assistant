#!/usr/bin/env bash
# One-time environment setup for the A7b wake word training job on eve.
# Everything lives under $ROOT (default ~/AI/wakeword-train); nothing outside
# it is touched, no system packages, no containers. Safe to re-run.
#
#   ssh eve 'bash ~/AI/wakeword-train/tools/setup_env.sh'   (or run via ssh stdin)
set -uo pipefail
ROOT=${WWROOT:-$HOME/AI/wakeword-train}
mkdir -p "$ROOT"/{data,models,configs,repos,logs,frontend,tools}
cd "$ROOT"

# --- openWakeWord pins (must match tools/wakeword/make_configs.py) ---------
OWW_TAG=v0.6.0
PIPER_COMMIT=f1988a4d54eddb23d99e86f0adfef6226a85acc7
FRONTEND_TAG=v0.5.1
PIPER_MODEL=en_US-libritts_r-medium.pt
PIPER_MODEL_URL=https://github.com/rhasspy/piper-sample-generator/releases/download/v2.0.0/$PIPER_MODEL

log() { echo "[$(date -Is)] $*"; }

# --- uv + Python 3.10 venv (system python here is too new for the stack) ---
if ! command -v uv >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/uv" ]; then
  log "installing uv (user-local, ~/.local/bin)"
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
if [ ! -x "$ROOT/venv/bin/python" ]; then
  log "creating python 3.10 venv"
  uv venv --python 3.10 "$ROOT/venv"
fi
export VIRTUAL_ENV="$ROOT/venv"
PIP="uv pip install --python $ROOT/venv/bin/python"

# --- repos (pinned) ---------------------------------------------------------
if [ ! -d repos/openWakeWord ]; then
  git clone --depth 1 --branch "$OWW_TAG" https://github.com/dscripka/openWakeWord repos/openWakeWord
fi
if [ ! -d repos/piper-sample-generator ]; then
  git clone https://github.com/dscripka/piper-sample-generator repos/piper-sample-generator
  git -C repos/piper-sample-generator checkout "$PIPER_COMMIT"
  mkdir -p repos/piper-sample-generator/models
  [ -f "repos/piper-sample-generator/models/$PIPER_MODEL" ] || \
    wget -c -O "repos/piper-sample-generator/models/$PIPER_MODEL" "$PIPER_MODEL_URL"
  # the model's config JSON (phoneme maps) ships in the rhasspy repo, not the fork
  [ -f "repos/piper-sample-generator/models/$PIPER_MODEL.json" ] || \
    wget -c -O "repos/piper-sample-generator/models/$PIPER_MODEL.json" \
      https://raw.githubusercontent.com/rhasspy/piper-sample-generator/master/models/$PIPER_MODEL.json
  # train.py calls generate_samples() without --model; its default name is
  # 'models/en-us-libritts-high.pt' — point that at our pinned checkpoint
  ln -sf "$PIPER_MODEL" "repos/piper-sample-generator/models/en-us-libritts-high.pt"
  ln -sf "$PIPER_MODEL.json" "repos/piper-sample-generator/models/en-us-libritts-high.pt.json"
  # pinned 2023 fork predates torch>=2.6's weights_only default; the
  # checkpoint holds the piper_train classes, so opt out of safe loading
  sed -i 's/model = torch.load(model_path)/model = torch.load(model_path, weights_only=False)/' \
    repos/piper-sample-generator/generate_samples.py
fi

# --- python stack (Blackwell: torch 2.7 cu128 wheels) ----------------------
log "installing torch 2.7.1+cu128 + training stack"
$PIP --index-url https://download.pytorch.org/whl/cu128 torch==2.7.1 torchaudio==2.7.1 || exit 1
$PIP -e ./repos/openWakeWord
$PIP numpy tqdm pyyaml scipy soundfile mutagen==1.47.0 torchinfo==1.8.0 \
  torchmetrics==1.2.0 speechbrain==0.5.14 audiomentations==0.33.0 \
  torch-audiomentations==0.11.0 acoustics==0.2.6 pronouncing==0.2.0 \
  onnx==1.15.0 onnxruntime webrtcvad piper-phonemize espeak-phonemizer \
  deep-phonemizer "protobuf==4.25.9" "pyarrow==14.0.2" datasets==2.14.6 || exit 1
# torch>=2.6 defaults torch.load to weights_only=True; these pinned 2023
# packages (deep-phonemizer) load whole-model checkpoints the new way can't
# unpickle. Trusted sources -> opt out (same reason as the piper sed above).
sed -i 's/checkpoint = torch.load(checkpoint_path, map_location=device)/checkpoint = torch.load(checkpoint_path, map_location=device, weights_only=False)/' \
  venv/lib/python3.10/site-packages/dp/model/model.py
# openWakeWord's generate_adversarial_texts downloads the DeepPhonemizer
# checkpoint from an S3 bucket that is now AllAccessDisabled; pre-seed it
# from a HF mirror and verify the upstream-published sha256.
DP_RES=repos/openWakeWord/openwakeword/resources
DP_PT=$DP_RES/en_us_cmudict_forward.pt
DP_SHA=c2e1fb223d7e027bf7b33052540c6f71d19db6d7fd87ab8671152b8b114501c2
if [ ! -s "$DP_PT" ] || [ "$(sha256sum "$DP_PT" | cut -d' ' -f1)" != "$DP_SHA" ]; then
  wget -q -O "$DP_PT" \
    "https://huggingface.co/TaterTotterson/DeepPhonemizer/resolve/main/en_us_cmudict_forward.pt" \
    && echo "$DP_SHA  $DP_PT" | sha256sum -c - || { rm -f "$DP_PT"; log "WARN dp checkpoint"; }
fi
# tflite export only (openWakeWord's convert_onnx_to_tflite); best-effort —
# we only ship the ONNX head, so failures here are logged, not fatal
$PIP "tensorflow-cpu==2.16.2" || log "WARN tensorflow-cpu failed (tflite export unavailable; ONNX still fine)"

# --- frontend models (Apache-2.0) -------------------------------------------
for m in melspectrogram embedding_model; do
  for ext in onnx tflite; do
    f=frontend/$m.$ext
    [ -f "$f" ] || wget -c -O "$f" \
      "https://github.com/dscripka/openWakeWord/releases/download/$FRONTEND_TAG/$m.$ext"
  done
  mkdir -p repos/openWakeWord/openwakeword/resources/models
  cp -n frontend/$m.onnx repos/openWakeWord/openwakeword/resources/models/ 2>/dev/null || true
done

# --- training data -----------------------------------------------------------
# negative features (ACAV100M 2000 h precomputed, ~17.3 GB) + validation set
# (~11 h, 185 MB) from https://huggingface.co/datasets/davidscripka/openwakeword_features
# (CC BY-NC-SA 4.0 — trained heads stay CC BY-NC-SA, never committed)
HF=https://huggingface.co/datasets/davidscripka/openwakeword_features/resolve/main
wget -c -O data/openwakeword_features_ACAV100M_2000_hrs_16bit.npy \
  $HF/openwakeword_features_ACAV100M_2000_hrs_16bit.npy
wget -c -O data/validation_set_features.npy $HF/validation_set_features.npy

# room impulse responses (MIT survey; repo stores 16 kHz IR wavs under 16khz/)
if [ ! -d data/mit_rirs ] || [ -z "$(ls -A data/mit_rirs 2>/dev/null)" ]; then
  venv/bin/huggingface-cli download \
    davidscripka/MIT_environmental_impulse_responses --repo-type dataset \
    --local-dir data/mit_rirs_hf
  mkdir -p data/mit_rirs
  mv data/mit_rirs_hf/16khz/*.wav data/mit_rirs/
  rm -rf data/mit_rirs_hf
fi

# background noise: 2 balanced AudioSet parquet shards (~1.4 GB) -> 16 kHz wavs
if [ ! -d data/audioset_16k ] || [ -z "$(ls -A data/audioset_16k 2>/dev/null)" ]; then
  mkdir -p data/audioset_raw data/audioset_16k
  for s in 00 01; do
    [ -f "data/audioset_raw/bal_train$s.parquet" ] || \
      wget -c -O "data/audioset_raw/bal_train$s.parquet" \
        "https://huggingface.co/datasets/agkphysics/AudioSet/resolve/main/data/bal_train/$s.parquet"
  done
  $ROOT/venv/bin/python - <<'PY' || log "WARN audioset step failed"
import io, pathlib
import numpy as np, pyarrow.parquet as pq, soundfile as sf
from scipy.signal import resample_poly
out = pathlib.Path("data/audioset_16k")
n = 0
for shard in sorted(pathlib.Path("data/audioset_raw").glob("*.parquet")):
    tbl = pq.read_table(shard, columns=["video_id", "audio"])
    for vid, audio in zip(tbl["video_id"].to_pylist(), tbl["audio"].to_pylist()):
        try:
            x, sr = sf.read(io.BytesIO(audio["bytes"]), dtype="float32")
        except Exception:
            continue
        if x.ndim > 1:
            x = x.mean(axis=1)
        x = resample_poly(x, 16000, int(sr)).astype("float32")
        sf.write(out / f"{vid}.wav", x, 16000, subtype="PCM_16")
        n += 1
print("audioset clips ->", n)
PY
fi

log "setup complete. disk:"; du -sh "$ROOT"/* 2>/dev/null
$ROOT/venv/bin/python -c "import torch; print('torch', torch.__version__, 'cuda ok:', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')"
