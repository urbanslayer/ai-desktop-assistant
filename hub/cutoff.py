"""Voice cut-off detection + recovery planning (docs/VOICE_STREAM.md VS3, items 1-3 and 6).

Breeze TTS sometimes ends a clip early (early end-of-speech). This module is
the pure-logic half of the recovery:

- ``is_suspect`` — the shortness check on every Breeze clip end: expected
  seconds = spoken chars / ``voice_stream.SPOKEN_CHARS_PER_S``; a clip under
  ``CUTOFF_RATIO`` of that is a suspect. Clips under ``MIN_CHARS`` are exempt
  (the ratio is noisy there).
- ``align_remainder`` — fuzzy-align the ASR transcript of the produced clip
  to the spoken text (normalised word sequences, difflib) and return the
  unspoken remainder in the ORIGINAL text (punctuation/case preserved).
  Alignment works from the END of the transcript: it finds where the
  transcript stops in the text, tolerating 1-2 garbled words at the cut
  (ASR mishears tokens, drops punctuation, lowercases). ``None`` means
  "treat as complete" — the transcript reached the final ~3 words, or the
  alignment is too weak to trust (log-worthy).
  If the cut falls mid-sentence the remainder starts right after the last
  matched word; the contract allows a sentence restart too, we keep it simple.
- ``AsrClient`` — minimal client for the ASR server (``RIKO_ASR_URL``,
  optional ``RIKO_ASR_KEY`` bearer token). Never raises: any error -> None.
- ``check_and_plan`` — runs the suspect check, calls ASR only for suspects,
  and returns the outcome dict + logs the contract-item-6 lines.

Wired into hub/server.py (blocking synth + the streamed producer's `extend`
hook) and hub/voice_stream.py in round VS3-B; this module itself has no side
effects on import.
"""
from __future__ import annotations

import difflib
import os
import re

import numpy as np
import requests

try:  # package import (repo root: tests do `from hub import cutoff`)
    from .voice import encode_wav
    from .voice_stream import SPOKEN_CHARS_PER_S
except ImportError:  # standalone: modules sit next to this file (Docker: /app)
    from voice import encode_wav  # type: ignore[no-redef]
    from voice_stream import SPOKEN_CHARS_PER_S  # type: ignore[no-redef]

# Measured on reply 1123 (Jahoda, "slow, thoughtful, musing" hint): 381 chars
# expected ~22 s, came out 13.12 s (ratio 0.60). The slowest HEALTHY hint on
# that text measured ratio 0.81 (surprised 17.76 s of ~23.1 s expected), so
# 0.70 separates suspect from healthy with margin on both sides.
CUTOFF_RATIO = 0.70
MIN_CHARS = 40          # below this the s/char ratio is too noisy to trust
MAX_GARBLED_AT_CUT = 2  # trailing transcript words allowed to not match
COMPLETE_TAIL_WORDS = 3  # transcript reaching the final ~3 words = complete

_ASR_TIMEOUT = 10.0


def expected_seconds(spoken_text: str) -> float:
    """Expected spoken duration from the measured s/char ratio."""
    return round(max(0.0, len(spoken_text or "")) / SPOKEN_CHARS_PER_S, 2)


def is_suspect(spoken_text: str, seconds: float) -> bool:
    """True when the clip is short enough to suspect an early end."""
    text = spoken_text or ""
    if len(text) < MIN_CHARS:
        return False
    return float(seconds) < CUTOFF_RATIO * expected_seconds(text)


def _norm_words(text: str) -> list[tuple[str, int, int]]:
    """Normalised words of `text` as (word, start, end) into the ORIGINAL
    text. Lowercased, punctuation dropped, apostrophes kept, underscore/hyphen
    joined tokens split (not_home -> not, home)."""
    out: list[tuple[str, int, int]] = []
    for m in re.finditer(r"\S+", text):
        for word in re.sub(r"[^a-z0-9']+", " ", m.group(0).lower()).split():
            out.append((word, m.start(), m.end()))
    return out


def align_remainder(spoken_text: str, transcript: str) -> str | None:
    """The unspoken remainder of `spoken_text` after where `transcript`
    stops, in original punctuation/case (stripped); None = treat as complete
    (transcript reached the final ~3 words) or alignment too weak to trust."""
    if not spoken_text or not (transcript or "").strip():
        return None
    sw = _norm_words(spoken_text)
    tw = _norm_words(transcript)
    if not sw or not tw:
        return None
    sm = difflib.SequenceMatcher(None, [w for w, _, _ in tw],
                                 [w for w, _, _ in sw], autojunk=False)
    matched = [b for b in sm.get_matching_blocks() if b.size]
    if not matched:
        return None
    last = max(matched, key=lambda b: b.a + b.b)
    transcript_matched = last.a + last.size      # words of transcript covered
    spoken_matched = last.b + last.size          # words of spoken text covered
    trailing = len(tw) - transcript_matched
    if trailing > MAX_GARBLED_AT_CUT:
        return None  # too much unmatched tail: alignment too weak to trust
    cut = spoken_matched + trailing  # garbled cut words consume spoken words
    if cut >= len(sw) - COMPLETE_TAIL_WORDS:
        return None  # transcript reached the end: clip is complete
    offset = sw[min(cut, len(sw)) - 1][2]
    return spoken_text[offset:].strip() or None


class AsrClient:
    """Thin client for the ASR server (OpenAI-ish /v1/audio/transcriptions).

    Configured from RIKO_ASR_URL (base URL, blank = disabled) and optional
    RIKO_ASR_KEY (sent as Authorization: Bearer). `transcribe` never raises.
    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 timeout: float = _ASR_TIMEOUT):
        base = os.environ.get("RIKO_ASR_URL", "") if base_url is None else base_url
        key = os.environ.get("RIKO_ASR_KEY", "") if api_key is None else api_key
        self.base_url = str(base or "").rstrip("/")
        self._key = str(key or "")
        self.timeout = float(timeout)

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def transcribe(self, wav_bytes: bytes) -> str | None:
        """WAV bytes -> transcript text, or None on any failure (never raises)."""
        if not self.enabled or not wav_bytes:
            return None
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        try:
            response = requests.post(
                self.base_url + "/v1/audio/transcriptions",
                files={"file": ("a.wav", wav_bytes, "audio/wav")},
                data={"model": "whisper"}, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            text = response.json().get("text")
        except Exception:  # noqa: BLE001 — ASR failure must never break the clip
            return None
        return text.strip() if isinstance(text, str) and text.strip() else None


def pcm_to_wav(pcm: bytes, rate: int = 24000) -> bytes:
    """Mono s16le PCM bytes -> proper WAV bytes (for the ASR upload)."""
    data = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    return encode_wav(data, rate)


def check_and_plan(spoken_text: str, seconds: float, wav_bytes: bytes,
                   asr: AsrClient | None) -> dict:
    """Suspect check + ASR confirmation + remainder planning for one clip.

    Returns {"suspect", "outcome": "ok"|"complete_per_asr"|"asr_unavailable"
    |"remainder", "remainder", "expected_s", "got_s"} and logs the
    contract-item-6 lines. Non-suspects never call ASR.
    """
    expected = expected_seconds(spoken_text)
    got = round(float(seconds), 2)
    base = {"expected_s": expected, "got_s": got, "remainder": None}
    if not is_suspect(spoken_text, seconds):
        return {"suspect": False, "outcome": "ok", **base}
    print(f"[voice] cut-off suspect chars={len(spoken_text)} "
          f"expected={expected}s got={got}s", flush=True)
    if asr is None or not getattr(asr, "enabled", False):
        print("[voice] cut-off asr unavailable — treating clip as complete",
              flush=True)
        return {"suspect": True, "outcome": "asr_unavailable", **base}
    transcript = asr.transcribe(wav_bytes)
    if not transcript:
        print("[voice] cut-off asr failed — treating clip as complete", flush=True)
        return {"suspect": True, "outcome": "asr_unavailable", **base}
    remainder = align_remainder(spoken_text, transcript)
    if remainder is None:
        print("[voice] cut-off complete per ASR", flush=True)
        return {"suspect": True, "outcome": "complete_per_asr", **base}
    print(f"[voice] cut-off remainder +{len(remainder)} chars", flush=True)
    return {"suspect": True, "outcome": "remainder", **base, "remainder": remainder}