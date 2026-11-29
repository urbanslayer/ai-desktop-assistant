#!/usr/bin/env bash
# Full A7b training run on eve — run DETACHED (nohup ... &) and poll the log.
# Low priority + VRAM-capped; ASR/hub health is polled throughout and the run
# aborts if a live service stays broken while we train.
#
#   nohup nice -n 19 ionice -c3 bash tools/run_all.sh > logs/run_all.log 2>&1 &
set -uo pipefail
ROOT=${WWROOT:-$HOME/AI/wakeword-train}
cd "$ROOT"
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,max_split_size_mb:256
TRAIN=repos/openWakeWord/openwakeword/train.py
PY=$ROOT/venv/bin/python
# hub endpoint + key come from the environment (riko-hub .env on this box)
[ -f "$ROOT/hub.env" ] && { set -a; . "$ROOT/hub.env"; set +a; }   # RIKO_HUB_URL / RIKO_HUB_KEY
export RIKO_HUB_URL=${RIKO_HUB_URL:-http://127.0.0.1:8002}
# local TTS through the hub, always
HUB_TTS="$ROOT/tools/hub_tts.py"

log() { echo "[$(date -Is)] $*"; }

health_watch() {  # fail the run if a live service dies under us
  for svc in "http://127.0.0.1:8001/health" "http://127.0.0.1:8002/api/health"; do
    if ! curl -sf -m 10 -o /dev/null "$svc" && ! curl -sf -m 10 -o /dev/null "${svc%/*}/api/health"; then
      sleep 30
      curl -sf -m 10 -o /dev/null "$svc" || { log "FATAL: $svc not answering"; exit 1; }
    fi
  done
}
vram() { nvidia-smi --query-gpu=memory.used --format=csv,noheader; }

log "start; VRAM in use: $(vram)"
log "generating + training each persona in configs/*.yaml"

for cfg in configs/*.yaml; do
  pid=$(basename "$cfg" .yaml)
  mkdir -p "$ROOT/models/$pid"   # train.py uses os.mkdir, not makedirs
  log "==== persona $pid: piper clip generation ===="
  health_watch
  nice -n 19 $PY "$TRAIN" --training_config "$cfg" --generate_clips \
    || { log "WARN generate_clips failed for $pid (see above)"; continue; }
  log "VRAM after piper: $(vram)"

  log "==== persona $pid: hub-voice positives + adversarials ===="
  nice -n 19 $PY "$HUB_TTS" --config-dir configs --step positives --work-root "$ROOT" \
    || log "WARN hub positives failed for $pid"
  nice -n 19 $PY "$HUB_TTS" --config-dir configs --step adversarials --work-root "$ROOT" \
    || log "WARN hub adversarials failed for $pid"

  log "==== persona $pid: augment + feature extraction ===="
  health_watch
  nice -n 19 $PY "$TRAIN" --training_config "$cfg" --augment_clips --overwrite \
    || { log "WARN augment failed for $pid"; continue; }

  log "==== persona $pid: train head (steps from config) ===="
  health_watch
  model=$(grep '^model_name:' "$cfg" | tr -d '"' | awk '{print $2}')
  nice -n 19 $PY "$TRAIN" --training_config "$cfg" --train_model \
    && log "trained models/$pid/$model.onnx" \
    || log "WARN train_model exit nonzero for $pid (onnx may still be valid)"
  [ -f "models/$pid/$model.onnx" ] || log "MISSING models/$pid/$model.onnx"
  log "VRAM peak sample: $(vram)"
done

log "==== evaluation set synthesis (hub TTS) ===="
nice -n 19 $PY "$HUB_TTS" --config-dir configs --step evalset --work-root "$ROOT" \
  || log "WARN evalset incomplete"

log "==== scoring heads ===="
mkdir -p reports
for cfg in configs/*.yaml; do
  pid=$(basename "$cfg" .yaml)
  model=$(grep '^model_name:' "$cfg" | tr -d '"' | awk '{print $2}')
  head=models/$pid/$model.onnx
  [ -f "$head" ] || { log "skip eval $pid (no head)"; continue; }
  # recall on voices never used in training: my phrase in each other persona's
  # hub voice (breeze voices are disjoint from piper)
  otherargs=()
  for d in eval/other_voice/$pid/*/; do
    [ -d "$d" ] || continue
    otherargs+=(--recall-dir "other_voice_${d%/}=$d")
  done
  mdir=models/$pid/$model
  $PY "$ROOT/tools/score_heads.py" --head "$head" --persona "$pid" \
    --melspec frontend/melspectrogram.onnx --embedding frontend/embedding_model.onnx \
    --oww-repo repos/openWakeWord --bg-dir data/audioset_16k --rir-dir data/mit_rirs \
    --recall-dir "piper_heldout=$mdir/positive_test" \
    --recall-dir "own_voice_test=$mdir/positive_test_hubvoice" \
    "${otherargs[@]}" \
    --fp-dir "hub_tts_filler=eval/filler" \
    --adversarial-dir "adversarial_own=eval/adversarial/$pid" \
    --val-features data/validation_set_features.npy \
    --out "reports/$pid.json" || log "WARN scoring failed for $pid"
done
log "done. reports in reports/, heads in models/*/. VRAM now: $(vram)"
nvidia-smi --query-gpu=memory.used --format=csv,noheader >> logs/final_vram.txt
