"""Model capabilities for the web chat, round WC3 (docs/WEBCHAT.md).

`GET /api/conversations/capabilities` answers `{images, model}`: `model` is
the RESOLVED chat model (an explicit hub model setting, else what 'auto'
would pick under docs/MODEL_AUTO.md's turn rules) and `images` is that
model's radiance `/v1/models` entry `capabilities.image`. Real entries
(eve, 2026-12-02): a resident model carries
`"capabilities": {"chat": true, "tools": true, "image": true, …}`; a cold
one (`"state": "cold"`) has NO capabilities key -> images false. Unknown
model / unreachable server -> false too. Answers are cached 60 s per
(base_url, api_key, model setting); a failure is cached 10 s.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Callable

CAPS_TTL_S = 60.0
FAIL_TTL_S = 10.0


def _fetch_models(base_url: str, api_key: str, timeout: float = 10.0) -> list:
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + (api_key or "not-needed"),
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310
        data = json.loads(r.read(4 * 1024 * 1024) or b"{}")
    rows = data.get("data") if isinstance(data, dict) else data
    return [e for e in (rows or []) if isinstance(e, dict)]


def entry_images(entry: dict | None) -> bool:
    caps = (entry or {}).get("capabilities")
    return bool(isinstance(caps, dict) and caps.get("image"))


class ModelCaps:
    def __init__(self, pick: Callable[[list, dict], str] | None = None,
                 fetch: Callable[[str, str], list] = _fetch_models,
                 ttl_s: float = CAPS_TTL_S,
                 clock: Callable[[], float] = time.monotonic):
        """`pick(entries, settings)` resolves 'auto' to an id (server.py
        hands in hub.brain's own rules + sticky last-used id)."""
        self.pick = pick
        self.fetch = fetch
        self.ttl_s = float(ttl_s)
        self.clock = clock
        self._cache: dict = {}
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()

    def get(self, settings: dict) -> dict:
        base_url = str(settings.get("base_url") or "")
        api_key = str(settings.get("api_key") or "")
        model = str(settings.get("model") or "auto")
        if not base_url:
            return {"images": False, "model": "" if model == "auto" else model}
        key = (base_url, api_key, model)
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[1] > now:
                return dict(hit[0])
        try:
            entries = self.fetch(base_url, api_key)
            resolved = model
            if model == "auto":
                resolved = (self.pick(entries, settings) if self.pick else
                            next((str(e.get("id")) for e in entries if e.get("id")), ""))
            entry = next((e for e in entries if str(e.get("id")) == resolved), None)
            out = {"images": entry_images(entry), "model": resolved or ""}
            ttl = self.ttl_s
        except Exception:
            out = {"images": False, "model": "" if model == "auto" else model}
            ttl = min(self.ttl_s, FAIL_TTL_S)
        with self._lock:
            self._cache[key] = (dict(out), now + ttl)
        return out
