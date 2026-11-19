"""riko-motion: text-to-motion HTTP service (MoMask -> VRM humanoid .vrma).

POST /generate {text, seconds 1..8, seed?, loop?} -> {fps, frames, seconds,
ms, vrma_b64}. Bearer key = env RIKO_MOTION_KEY. GET /health is open.
One generation at a time; refuses 503 when free VRAM < MIN_FREE_MB so the
neighbouring TTS/ASR containers never get OOM-ed.
"""
from __future__ import annotations

import base64
import os
import re
import sys
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from motion import retarget
from motion import vrma as vrma_mod
from motion.model import FPS, MAX_SECONDS, MIN_SECONDS, MoMaskEngine

KEY = os.environ.get("RIKO_MOTION_KEY", "")
MIN_FREE_MB = int(os.environ.get("RIKO_MOTION_MIN_FREE_MB", "1500"))
PREFER = os.environ.get("RIKO_MOTION_DEVICE", "cuda")
KEEP_JNPY = os.environ.get("RIKO_MOTION_JNPY_DIR", "")  # optional debug dumps

app = FastAPI(title="riko-motion", version="1.0")
engine = MoMaskEngine()
_lock = threading.Lock()


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:48] or "motion")


@app.get("/health")
def health():
    used = engine.used_vram_mb()
    return {"ok": True, "model": "momask",
            "device": engine.device.type if engine.device else PREFER,
            "vram_mb": used, "loaded": engine.loaded}


@app.post("/generate")
async def generate(req: Request):
    if not KEY:
        return JSONResponse({"error": "service has no RIKO_MOTION_KEY set"},
                            status_code=500)
    auth = req.headers.get("authorization", "")
    if auth != f"Bearer {KEY}":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    text = str(body.get("text", "")).strip()
    if not (3 <= len(text) <= 200):
        return JSONResponse({"error": "text must be 3..200 chars"},
                            status_code=400)
    try:
        seconds = float(body.get("seconds", 4))
    except (TypeError, ValueError):
        return JSONResponse({"error": "seconds must be a number"},
                            status_code=400)
    if not (MIN_SECONDS <= seconds <= MAX_SECONDS):
        return JSONResponse({"error": f"seconds must be {MIN_SECONDS}.."
                                       f"{MAX_SECONDS}"}, status_code=400)
    seed = body.get("seed")
    if seed is not None:
        try:
            seed = int(seed)
        except (TypeError, ValueError):
            return JSONResponse({"error": "seed must be an int"},
                                status_code=400)
    loop = bool(body.get("loop", False))

    if not _lock.acquire(blocking=False):
        return JSONResponse({"error": "busy"}, status_code=429)
    t0 = time.monotonic()
    try:
        free = engine.free_vram_mb()
        if free is not None and free < MIN_FREE_MB and not engine.loaded:
            return JSONResponse({"error": "gpu busy"}, status_code=503)
        try:
            engine.load(PREFER)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": f"model load failed: {exc}"},
                                status_code=500)
        free = engine.free_vram_mb()
        if free is not None and free < MIN_FREE_MB:
            return JSONResponse({"error": "gpu busy"}, status_code=503)

        joints = engine.generate(text, seconds, seed=seed, loop=loop)
        tracks = retarget.joints_to_tracks(joints, fps=FPS)
        data = vrma_mod.write_vrma(tracks, name=_slug(text), loop=loop)
        if KEEP_JNPY:
            os.makedirs(KEEP_JNPY, exist_ok=True)
            import numpy as np
            np.save(os.path.join(
                KEEP_JNPY, f"{int(t0)}-{_slug(text)}.npy"), joints)
    finally:
        torch_mod = sys.modules.get("torch")
        if torch_mod is not None and torch_mod.cuda.is_available():
            torch_mod.cuda.empty_cache()
        _lock.release()
    frames = len(tracks["times"])
    out = {"fps": FPS, "frames": frames,
           "seconds": round(frames / FPS, 3),
           "ms": int((time.monotonic() - t0) * 1000),
           "vrma_b64": base64.b64encode(data).decode()}
    if KEEP_JNPY:
        out["joints_url"] = f"/joints/{int(t0)}-{_slug(text)}.npy"
    return out
