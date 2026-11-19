"""`reading:` config — docs/READ_ALOUD.md.

Loaders accept YAML booleans AND strings (YAML 1.1 reads bare on/off/yes/no
as booleans, so every switch round normalises both spellings).
"""

from __future__ import annotations

DEFAULTS = {
    "enabled": True,          # contract default (docs/READ_ALOUD.md)
    "speed": 1.0,           # 0.5 - 2.0
    "prefetch": 1,          # chunks synthesised ahead (0-2)
    "max_chunk_chars": 900,
    "listen_gap_ms": 700,   # VAD-open window between chunks (barge-in)
    "resume_back_sentences": 2,
    "save_every_chunks": 3,
    "doc_converter": "auto",  # auto | antiword | catdoc | soffice | off
}

_BOOLS_ON = {"1", "true", "yes", "on"}
_BOOLS_OFF = {"0", "false", "no", "off"}
_CONVERTERS = {"auto", "antiword", "catdoc", "soffice", "off"}


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _BOOLS_ON:
            return True
        if v in _BOOLS_OFF:
            return False
    return default


def _as_num(value, default, lo, hi, cast):
    try:
        out = cast(float(value))
    except (TypeError, ValueError):
        return default
    return min(max(out, lo), hi)


def load(cfg: dict) -> dict:
    """Normalised reading settings from the raw config dict."""
    raw = (cfg or {}).get("reading") or {}
    if not isinstance(raw, dict):
        raw = {}
    return {
        "enabled": _as_bool(raw.get("enabled"), DEFAULTS["enabled"]),
        "speed": _as_num(raw.get("speed"), DEFAULTS["speed"], 0.5, 2.0, float),
        "prefetch": int(_as_num(raw.get("prefetch"), DEFAULTS["prefetch"], 0, 2, round)),
        "max_chunk_chars": int(_as_num(raw.get("max_chunk_chars"),
                                       DEFAULTS["max_chunk_chars"], 120, 4000, round)),
        "listen_gap_ms": int(_as_num(raw.get("listen_gap_ms"),
                                     DEFAULTS["listen_gap_ms"], 0, 5000,
                                     round)),
        "resume_back_sentences": int(_as_num(raw.get("resume_back_sentences"),
                                             DEFAULTS["resume_back_sentences"], 0, 20, round)),
        "save_every_chunks": int(_as_num(raw.get("save_every_chunks"),
                                         DEFAULTS["save_every_chunks"], 1, 50, round)),
        "doc_converter": (str(raw.get("doc_converter") or DEFAULTS["doc_converter"])
                          .strip().lower())
        if str(raw.get("doc_converter") or "").strip().lower() in _CONVERTERS
        else DEFAULTS["doc_converter"],
    }
