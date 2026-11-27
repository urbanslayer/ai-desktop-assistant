#!/usr/bin/env bash
# Cross-system probe (docs/ANDROID.md gates): start a REAL scratch hub from
# this worktree, run the app's own HubClient tests against it, stop the hub.
# Skipped by the normal test run; this script opts in with -PcrossSystem=true.
set -euo pipefail

ANDROID_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MAIN_REPO="$(git -C "$ANDROID_DIR" rev-parse --path-format=absolute --git-common-dir)"
MAIN_REPO="${MAIN_REPO%/.git}"

PORT=18562
while ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$PORT\$"; do PORT=$((PORT+1)); done
PROBE_KEY="probe-$RANDOM"
DATA_DIR="$(mktemp -d)"

# The owner's machine has .env next to the main worktree (LLM keys etc.).
if [ -f "$MAIN_REPO/.env" ]; then
  set -a; . "$MAIN_REPO/.env"; set +a
fi
cleanup() {
  [ -n "${HUB_PID:-}" ] && kill "$HUB_PID" 2>/dev/null || true
  wait "${HUB_PID:-}" 2>/dev/null || true
  [ -n "${LLM_PID:-}" ] && kill "$LLM_PID" 2>/dev/null || true
  rm -rf "$DATA_DIR"
}
trap cleanup EXIT

if [ -n "${LLM_API_KEY:-}" ]; then
  echo "[probe] LLM key length: ${#LLM_API_KEY} (value never printed)"
else
  echo "[probe] no LLM_API_KEY in $MAIN_REPO/.env — the fake LLM will be used"
fi

# The hub app lives at the worktree root (the contract's exact launch shape:
# uvicorn hub.server:app fails because app is a factory; python -m hub.server
# serves it on RIKO_HUB_PORT).
cd "$(dirname "$ANDROID_DIR")"

# The hub itself is REAL; the LLM behind it is faked when nothing else is
# reachable, so the gate works on any dev box. Set RIKO_LLM_BASE_URL before
# calling this script to point at a real OpenAI-compatible server instead.
if [ -z "${RIKO_LLM_BASE_URL:-}" ]; then
  LLM_PORT=$((PORT+1))
  while ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$LLM_PORT\$"; do LLM_PORT=$((LLM_PORT+1)); done
  python3 "$ANDROID_DIR/scripts/fake_llm.py" "$LLM_PORT" >/dev/null 2>&1 &
  LLM_PID=$!
  export RIKO_LLM_BASE_URL="http://127.0.0.1:$LLM_PORT/v1"
  echo "[probe] fake OpenAI-compatible LLM on port $LLM_PORT"
fi

set -a
RIKO_HUB_PORT="$PORT" RIKO_HUB_KEY="$PROBE_KEY" RIKO_LLM_API_KEY="${RIKO_LLM_API_KEY:-${LLM_API_KEY:-probe}}" \
  RIKO_TTS_BASE_URL="" RIKO_HUB_DATA="$DATA_DIR" TZ="Europe/London" \
  uv run python -m hub.server >"$DATA_DIR/hub.log" 2>&1 &
HUB_PID=$!

echo "[probe] waiting for hub on port $PORT…"
for _ in $(seq 1 120); do
  if curl -fs "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then break; fi
  if ! kill -0 "$HUB_PID" 2>/dev/null; then
    echo "[probe] hub died:"; tail -20 "$DATA_DIR/hub.log" >&2; exit 1
  fi
  sleep 0.5
done
curl -fs "http://127.0.0.1:$PORT/api/health" || { echo "[probe] hub never came up"; tail -20 "$DATA_DIR/hub.log" >&2; exit 1; }
echo

"$ANDROID_DIR/gradlew" --no-daemon -p "$ANDROID_DIR" :app:testDebugUnitTest \
  --tests "dev.riko.companion.CrossSystemProbeTest" \
  -PcrossSystem=true \
  -PprobeUrl="http://127.0.0.1:$PORT" \
  -PprobeKey="$PROBE_KEY"

echo "[probe] cross-system probe passed"
