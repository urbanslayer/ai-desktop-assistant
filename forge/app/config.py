"""Forge configuration: defaults, caps, secret masking, merge semantics.

Secrets are write-only on the API: blank/absent = unchanged, null = clear.
"""
from __future__ import annotations

import copy

DEFAULT_CAPS = {
    "open_proposals": 2,          # max proposals in state proposed/approved
    "builds_per_day": 3,          # UTC days, counted when a build enters planning
    "per_build_usd": 2.0,         # paid API backends only
    "month_usd": 20.0,            # calendar month, paid API backends only
    "build_timeout_min": 20,
    "max_tools": 20,
    "max_calls_unknown_price": 40,  # monthly cap counts calls while cost unknown
    "assessments_per_day": 10,      # TF9 feasibility assessments (UTC day)
}

DEFAULT_CONFIG = {
    "backend": "claude-code",       # "claude-code" | "openai"
    "claude_code": {"model": "sonnet", "token": ""},
    "openai": {"base_url": "", "model": "", "key": "",
               "price_in": 0.0, "price_out": 0.0},
    "caps": dict(DEFAULT_CAPS),
}

_SECRET_FIELDS = {("claude_code", "token"), ("openai", "key")}
_NUM_CAPS = {"per_build_usd": (0.0, 10000.0, float),
             "month_usd": (0.0, 100000.0, float),
             "build_timeout_min": (0.01, 240.0, float)}
_INT_CAPS = {"open_proposals": (1, 50), "builds_per_day": (1, 50),
             "max_tools": (1, 100), "max_calls_unknown_price": (1, 10000),
             "assessments_per_day": (1, 500)}   # TF9


class ConfigError(ValueError):
    pass


def merged_config(old: dict, patch: dict) -> dict:
    """Apply an admin PATCH; blank/absent secret = unchanged, null = clear."""
    out = copy.deepcopy(old)
    if not isinstance(patch, dict):
        raise ConfigError("config must be a JSON object")
    if "backend" in patch:
        if patch["backend"] not in ("claude-code", "openai"):
            raise ConfigError('backend must be "claude-code" or "openai"')
        out["backend"] = patch["backend"]
    for section in ("claude_code", "openai"):
        sec = patch.get(section)
        if sec is None:
            continue
        if not isinstance(sec, dict):
            raise ConfigError(f"{section} must be an object")
        for k, v in sec.items():
            if (section, k) in _SECRET_FIELDS:
                if v is None:
                    out[section][k] = ""
                elif isinstance(v, str) and v.strip():
                    out[section][k] = v.strip()
                # blank/absent: unchanged
                continue
            out[section][k] = v
    for k in ("base_url", "model"):
        v = out["openai"].get(k, "")
        if not isinstance(v, str) or len(v) > 300:
            raise ConfigError(f"openai.{k} must be a short string")
    for k in ("price_in", "price_out"):
        v = out["openai"].get(k, 0.0)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0 or v > 10000:
            raise ConfigError(f"openai.{k} must be a price per 1M tokens >= 0")
    caps = patch.get("caps")
    if caps is not None:
        if not isinstance(caps, dict):
            raise ConfigError("caps must be an object")
        nc = dict(out["caps"])
        for k, v in caps.items():
            if k in _NUM_CAPS:
                lo, hi, typ = _NUM_CAPS[k]
                if not isinstance(v, (int, float)) or isinstance(v, bool) \
                        or not lo <= float(v) <= hi:
                    raise ConfigError(f"caps.{k} out of range")
                nc[k] = typ(v)
            elif k in _INT_CAPS:
                lo, hi = _INT_CAPS[k]
                if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                    raise ConfigError(f"caps.{k} out of range")
                nc[k] = v
            else:
                raise ConfigError(f"unknown cap {k!r}")
        out["caps"] = nc
    return out


def mask_config(cfg: dict) -> dict:
    out = copy.deepcopy(cfg)
    for section, field in _SECRET_FIELDS:
        val = out.get(section, {}).get(field, "")
        out[section][field] = {"set": bool(val)}
    return out


def is_secret_set(cfg: dict, path: tuple[str, str]) -> bool:
    return bool(cfg.get(path[0], {}).get(path[1], ""))
