"""Text-to-motion service client (docs/SELF_ANIMATION.md Round M2).

The hub's only window onto the `riko-motion` service on eve (MoMask →
VRMA, motion/ in this repo): GET /health (no auth) and POST /generate
(bearer `RIKO_MOTION_KEY`). Both env vars are required for the service
to count as *configured*; the generate_animation tool is offered only
while configured AND /health answers ok — re-checked at most once per
HEALTH_TTL_S (60 s), cached either way, so a chat turn never serialises
more than one health probe. The key never leaves this module: settings
expose configured/healthy only, and nothing returns the raw health
payload to a client.

Errors surface as MotionError with a model-actionable `message`; the
503 "gpu busy" refusal gets its own kind so the tool can say "try
again shortly" instead of a generic failure.
"""
from __future__ import annotations

import threading
import time

import requests

HEALTH_TTL_S = 60.0        # contract: health re-checked at most every 60 s
HEALTH_TIMEOUT_S = 3.0     # a dead host must not stall the chat turn
GENERATE_TIMEOUT_S = 180.0  # cold model load + sample; eve is ~0.5 s warm
VRMA_MAGIC = b"glTF"       # binary glTF (a .vrma file) header


class MotionError(Exception):
    """A motion-service failure the tool reports honestly.
    kind: 'not_configured' | 'unavailable' | 'gpu_busy' | 'bad_response'."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class MotionService:
    """One configured-or-not motion service, with the cached health gate.
    `url`/`key` come from RIKO_MOTION_URL / RIKO_MOTION_KEY; empty either
    one = not configured (healthy() is then always False, no requests)."""

    def __init__(self, url: str = "", key: str = "",
                 health_ttl_s: float = HEALTH_TTL_S):
        self.url = str(url or "").strip().rstrip("/")
        self.key = str(key or "").strip()
        self.health_ttl_s = float(health_ttl_s)
        self._lock = threading.Lock()
        self._checked_at = None      # monotonic stamp of the last probe
        self._ok = False             # cached verdict (ok AND payload)
        self._info: dict = {}        # {model, device, loaded, vram_mb}

    @property
    def configured(self) -> bool:
        return bool(self.url and self.key)

    def health(self, force: bool = False) -> bool:
        """Cached health verdict; probes at most once per health_ttl_s
        (and never when unconfigured). Any failure counts as unhealthy."""
        if not self.configured:
            return False
        now = time.monotonic()
        with self._lock:
            fresh = (self._checked_at is not None
                     and now - self._checked_at < self.health_ttl_s)
            if fresh and not force:
                return self._ok
        try:
            r = requests.get(self.url + "/health", timeout=HEALTH_TIMEOUT_S)
            data = r.json() if r.status_code == 200 else {}
            ok = bool(data.get("ok"))
            info = {k: data.get(k) for k in ("model", "device", "loaded",
                                             "vram_mb")
                    if isinstance(data, dict)} if ok else {}
        except Exception:
            ok, info = False, {}
        with self._lock:
            self._checked_at = now
            self._ok, self._info = ok, info
            return ok

    def status(self) -> dict:
        """The settings-card view: configured/healthy only (docs/API.md —
        the key is never returned, the URL is not echoed either)."""
        return {"configured": self.configured, "healthy": self.health()}

    def generate(self, text: str, seconds: float = 4.0,
                 loop: bool = False, seed: int | None = None) -> dict:
        """POST /generate. Returns the service payload
        {fps, frames, seconds, ms, vrma_b64}; raises MotionError.
        The caller (tool) decodes and stores the clip.

        ``seed`` picks MoMask's latent draw — the service is deterministic
        per seed (docs/SELF_ANIMATION.md round M3: turn moves pin a seed,
        because hips-yaw coverage varies wildly between seeds). None lets
        the service choose.
        """
        if not self.configured:
            raise MotionError("not_configured",
                              "the motion service is not configured")
        payload = {"text": text, "seconds": seconds, "loop": bool(loop)}
        if seed is not None:
            payload["seed"] = int(seed)
        try:
            r = requests.post(
                self.url + "/generate",
                json=payload,
                headers={"Authorization": f"Bearer {self.key}"},
                timeout=GENERATE_TIMEOUT_S)
        except requests.RequestException as e:
            raise MotionError(
                "unavailable",
                f"the motion service did not answer ({type(e).__name__}) — "
                "it may be restarting; try again shortly") from e
        if r.status_code == 503:
            detail = ""
            try:
                detail = str(r.json().get("error") or "")
            except Exception:
                pass
            raise MotionError(
                "gpu_busy",
                f"the motion GPU is busy right now ({detail or 'gpu busy'}) "
                "— try again shortly")
        if r.status_code >= 400:
            detail = ""
            try:
                detail = str(r.json().get("error") or "")
            except Exception:
                pass
            raise MotionError(
                "bad_response",
                f"the motion service rejected the request (HTTP "
                f"{r.status_code}{': ' + detail if detail else ''})")
        try:
            payload = r.json()
        except Exception as e:
            raise MotionError(
                "bad_response",
                "the motion service answered with something that is not "
                "JSON") from e
        if not isinstance(payload, dict) or not payload.get("vrma_b64"):
            raise MotionError("bad_response",
                              "the motion service returned no vrma_b64 clip")
        return payload
