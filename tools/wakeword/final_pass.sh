#!/usr/bin/env bash
# Second pass after run_all.sh: any persona whose augment ran BEFORE the
# hub-voice adversarial clips landed must rebuild features (--overwrite) and
# retrain; then score every head. Idempotent: features/heads are only rebuilt
# when PERSONAS says so.  usage: bash tools/final_pass.sh [persona ...]
set -uo pipefail
ROOT=${WWROOT:-$HOME/AI/wakeword-train}
cd "$ROOT"
[ -f "$ROOT/hub.env" ] && { set -a; . "$ROOT/hub.env"; set +a; }
export RIKO_HUB_URL=${RIKO_HUB_URL:-http://127.0.0.1:8002}
PY=$ROOT/venv/bin/python
TRAIN=repos/openWakeWord/openwakeword/train.py
log() { echo "[$(date -Is)] $*"; }

REDO=${*:-}   # personas needing augment+train redo (empty = only rescore)

for pid in $REDO; do
  cfg=configs/$pid.yaml
  model=$(grep '^model_name:' "$cfg" | tr -d '"' | awk '{print $2}')
  log "==== $pid: re-augment (hub adversarials now present) ===="
  nice -n 19 $PY "$TRAIN" --training_config "$cfg" --augment_clips --overwrite || { log "WARN re-augment $pid"; continue; }
  log "==== $pid: retrain head ===="
  nice -n 19 $PY "$TRAIN" --training_config "$cfg" --train_model \
    && log "trained models/$pid/$model.onnx" || log "WARN train $pid"
done

log "==== scoring heads ===="
mkdir -p reports
for cfg in configs/*.yaml; do
  pid=$(basename "$cfg" .yaml)
  model=$(grep '^model_name:' "$cfg" | tr -d '"' | awk '{print $2}')
  head=models/$pid/$model.onnx
  [ -f "$head" ] || { log "skip eval $pid (no head)"; continue; }
  mdir=models/$pid/$model
  otherargs=()
  for d in eval/other_voice/$pid/*/; do
    [ -d "$d" ] || continue
    otherargs+=(--recall-dir "other_voice_$(basename "$d")=$d")
  done
  nice -n 5 $PY "$ROOT/tools/score_heads.py" --head "$head" --persona "$pid" \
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
log "final pass done; reports/ + sha256:"
sha256sum models/*/*.onnx 2>/dev/null | tee reports/heads.sha256
