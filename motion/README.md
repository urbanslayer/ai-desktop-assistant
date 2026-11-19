# riko-motion — text-to-motion service (round M1)

MoMask (MIT, pinned `94a6636c9c463b7a9414c3401a6f1b67e6c51824`) generates
HumanML3D 22-joint motion from text; `retarget.py` turns that into VRM
humanoid bone tracks (pure numpy IK, unit-tested); `vrma.py` writes a binary
glTF `.vrma` (`VRMC_vrm_animation` 1.0) the page plays on any rig through
`createVRMAnimationClip`. Contract: `docs/SELF_ANIMATION.md`, Tier 2.

## Run (GPU box, e.g. eve)

```
mkdir -p ~/AI/Docker/riko-motion && cd ~/AI/Docker/riko-motion
# copy motion/** here (Dockerfile expects the .py files at this level)
cp .env.example .env   # then set RIKO_MOTION_KEY
docker compose build && docker compose up -d
```

First start downloads MoMask weights (authors' official Google Drive link,
via gdown) into the `motion-weights` volume; CLIP ViT-B/32 caches in
`motion-clip`. Nothing is in git; ports: **8003** (8001/8002 taken).

## API

- `GET /health` → `{ok, model, device, vram_mb, loaded}` (open)
- `POST /generate` (header `Authorization: Bearer $RIKO_MOTION_KEY`)
  `{text, seconds: 1..8 = 4, seed?, loop?}` →
  `{fps: 20, frames, seconds, ms, vrma_b64}` — 429 busy, 503 `gpu busy`
  when free VRAM < `RIKO_MOTION_MIN_FREE_MB` (default 1500), 401/400 otherwise.

```
curl -s localhost:8003/health
curl -s -X POST localhost:8003/generate -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d '{"text":"waves hello with the right hand","seconds":4}' | jq -r .vrma_b64 | base64 -d > wave.vrma
```

## Layout

| file | role |
|---|---|
| `retarget.py` | HumanML3D joints → VRM local bone quats (numpy only) |
| `vrma.py` | tracks → `.vrma` GLB writer (numpy only) |
| `model.py` | MoMask engine (torch; lazy; single lock) |
| `app.py` | FastAPI service |
| `get_models.sh` | official-weights downloader (gdown) |
| `Dockerfile` / `compose.yaml` | deploy (torch cu128 for Blackwell sm_120) |

Tests: root suite runs `tests/test_motion_retarget.py` (numpy-only gate:
3° round-trip, 40° frame-jump, glTF structure).
