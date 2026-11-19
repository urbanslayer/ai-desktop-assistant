"""Read-aloud helpers (docs/READ_ALOUD.md): bookmark validation, the
history note, and the pitch-preserving WAV time-stretch behind the
``speed`` field of POST /api/tts.

The hub never holds a book in memory: uploads are streamed to disk
chunk-by-chunk (server.py), the bookmark is the only reading state the
hub keeps, and the time-stretch works on one TTS chunk at a time. No
ffmpeg in the hub image, so the stretch is a WSOLA (Waveform Similarity
Overlap-Add) in numpy: frames are re-positioned, never resampled, so the
pitch (formants and fundamental) survives while the duration scales by
1/speed.
"""
from __future__ import annotations

import datetime
import io
import re

DOC_KEY_RE = re.compile(r"^[0-9a-f]{32}$")

# the format set of the contract ("txt md epub docx odt rtf html pdf doc");
# the upload extension map folds .htm into html and lower-cases.
FORMATS = ("txt", "md", "epub", "docx", "odt", "rtf", "html", "pdf", "doc")
EXTENSIONS = {**{f".{f}": f for f in FORMATS}, ".htm": "html", ".markdown": "md"}

SOURCE_KINDS = ("file", "obsidian", "kate", "upload")
STATUSES = ("reading", "paused", "stopped", "finished")

ANNOUNCE_OPS = ("start", "resume")

READING_SETTINGS_DEFAULTS = {"max_upload_mb": 512}

# Review R1 finding 1: a bare control verb ('Pause.', 'resume it',
# 'skip ahead') is ambiguous with music/other domains, so the server
# pre-acts it only over a LIVE reading session: the newest bookmark
# (last_read_at first) must be 'reading' for pause/stop/skip/next/back/
# where, or 'paused' for resume/continue/carry on, read within 12 hours.
CONTROL_GATE_WINDOW_SECONDS = 12 * 3600


def within_control_window(bookmark: "dict | None",
                          now: "datetime.datetime | None" = None) -> bool:
    """Age half of control_gate_ok: the bookmark's last_read_at is inside
    the live-session window. A reading-state question with no desktop to
    ask falls back to the hub's own bookmark — only while it is fresh."""
    if not isinstance(bookmark, dict):
        return False
    last = str(bookmark.get("last_read_at") or "")
    try:
        then = datetime.datetime.strptime(
            last, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    age = (now - then).total_seconds()
    return age <= CONTROL_GATE_WINDOW_SECONDS and age >= -60


def control_gate_ok(bookmark: "dict | None", action: str,
                    now: "datetime.datetime | None" = None) -> bool:
    if not isinstance(bookmark, dict):
        return False
    if not within_control_window(bookmark, now=now):
        return False
    need = ("paused",) if action == "resume" else ("reading",)
    return bookmark.get("status") in need


def validate_bookmark(raw: dict) -> tuple[dict, str]:
    """Validate a PUT /api/reading/{doc_key} body. Returns
    (clean_fields, error); error != "" means 422. Types and ranges are
    checked literally per the contract; timestamps are hub-owned and
    unknown keys are rejected so a client typo cannot hide a real field.
    """
    if not isinstance(raw, dict):
        return {}, "body must be a JSON object"
    allowed = {"title", "source", "format", "size_bytes", "chapters_total",
               "chapter_index", "chapter_title", "paragraph_index",
               "sentence_index", "progress", "status", "persona", "announce"}
    for key in raw:
        if key not in allowed:
            return {}, f"unknown bookmark field '{key}'"

    def need_int(name, lo):
        raw_v = raw.get(name, 0)
        if isinstance(raw_v, bool) or not isinstance(raw_v, int):
            return None, f"{name} must be an integer"
        if raw_v < lo:
            return None, f"{name} must be >= {lo}"
        return raw_v, ""

    out: dict = {}
    title = raw.get("title", "")
    if not isinstance(title, str):
        return {}, "title must be a string"
    out["title"] = title.strip()[:300]

    source = raw.get("source")
    if not isinstance(source, dict):
        return {}, "source must be an object"
    kind = source.get("kind")
    if kind not in SOURCE_KINDS:
        return {}, ("source.kind must be one of " + ", ".join(SOURCE_KINDS))
    clean_src: dict = {"kind": kind}
    if kind in ("file", "kate", "obsidian"):
        path = source.get("path")
        if not isinstance(path, str) or not path.strip():
            return {}, "source.path must be a non-empty string"
        clean_src["path"] = path.strip()[:2000]
    else:  # upload
        for part in ("upload_id", "filename"):
            value = source.get(part)
            if not isinstance(value, str) or not value.strip():
                return {}, f"source.{part} must be a non-empty string"
            clean_src[part] = value.strip()[:300]
    out["source"] = clean_src

    fmt = raw.get("format", "")
    if not isinstance(fmt, str) or fmt not in FORMATS:
        return {}, "format must be one of " + ", ".join(FORMATS)
    out["format"] = fmt

    for name, lo in (("size_bytes", 0), ("chapters_total", 0),
                     ("chapter_index", 0), ("paragraph_index", 0),
                     ("sentence_index", 0)):
        value, bad = need_int(name, lo)
        if bad:
            return {}, bad
        out[name] = value

    chapter_title = raw.get("chapter_title", "")
    if not isinstance(chapter_title, str):
        return {}, "chapter_title must be a string"
    out["chapter_title"] = chapter_title.strip()[:300]

    progress = raw.get("progress", 0.0)
    if isinstance(progress, bool) or not isinstance(progress, (int, float)):
        return {}, "progress must be a number"
    progress = float(progress)
    if not 0.0 <= progress <= 1.0:
        return {}, "progress must be between 0 and 1"
    out["progress"] = progress

    status = raw.get("status", "paused")
    if status not in STATUSES:
        return {}, "status must be one of " + ", ".join(STATUSES)
    out["status"] = status

    persona = raw.get("persona", "")
    if not isinstance(persona, str):
        return {}, "persona must be a string"
    out["persona"] = persona.strip()[:100]

    announce = raw.get("announce")
    if announce is not None and announce not in ANNOUNCE_OPS:
        return {}, "announce must be 'start' or 'resume'"
    out["announce"] = announce
    return out, ""


def note_text(op: str, title: str, chapter_index: int,
              chapter_title: str = "") -> str:
    """The grey one-line history note for an announced start/resume
    (role=system, source='reading') — the ONLY reading trace the transcript
    ever carries (docs/READ_ALOUD.md). Chapter numbers are 1-based here;
    the bookmark stores 0-based indexes."""
    n = int(chapter_index) + 1
    safe_title = str(title or "").strip() or "an untitled document"
    if op == "resume":
        return f"Carrying on with *{safe_title}*, chapter {n}."
    if str(chapter_title or "").strip():
        return (f"Reading *{safe_title}*, chapter {n} "
                f"({str(chapter_title).strip()}).")
    return f"Reading *{safe_title}*, chapter {n}."


# ── pitch-preserving time-stretch (POST /api/tts `speed`) ─────────────────

class StretchError(Exception):
    """The WAV cannot be stretched (unsupported encoding). The caller
    serves the original bytes rather than failing the synthesis."""


def time_stretch(wav: bytes, speed: float) -> bytes:
    """WSOLA time-stretch of a PCM WAV by factor 1/speed (speed > 1 is
    faster playback = shorter audio) with pitch preserved. Non-PCM or
    odd-bit files raise StretchError; speed == 1.0 returns the input
    bytes untouched. Pure numpy, no ffmpeg (the hub image has none)."""
    import numpy as np
    import wave

    if speed == 1.0:
        return wav
    if not 0.5 <= speed <= 2.0:
        raise StretchError("speed must be between 0.5 and 2.0")
    try:
        with wave.open(io.BytesIO(wav), "rb") as w:
            nch, sw, rate, nframes = (w.getnchannels(), w.getsampwidth(),
                                      w.getframerate(), w.getnframes())
            comptype, params_ok = w.getcomptype(), True
            raw = w.readframes(nframes)
    except Exception as e:  # not a readable WAV: nothing to stretch
        raise StretchError(f"not a PCM WAV I can stretch: {e}") from e
    if comptype != "NONE" or sw not in (1, 2, 4) or nframes == 0:
        raise StretchError("only uncompressed PCM WAVs can be stretched")

    dtype = {1: np.uint8, 2: np.int16, 4: np.int32}[sw]
    x = np.frombuffer(raw, dtype=dtype).astype(np.float64)
    x = x.reshape(-1, nch)
    if sw == 1:
        x -= 128.0  # 8-bit PCM is unsigned

    y = _wsola(x, rate, speed, np)

    if sw == 1:
        y = np.clip(np.rint(y) + 128.0, 0, 255).astype(np.uint8)
    elif sw == 2:
        y = np.clip(np.rint(y), -32768, 32767).astype(np.int16)
    else:
        y = np.clip(np.rint(y), -2147483648, 2147483647).astype(np.int32)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(sw)
        w.setframerate(rate)
        w.writeframes(y.astype(dtype).tobytes())
    return out.getvalue()


def _wsola(x, rate: int, speed: float, np) -> "np.ndarray":
    """Waveform Similarity Overlap-Add. Frames of n = 3*hop_a samples with
    Hann windows are read from the input at a hop near hop_a (a +-search
    window maximises the cross-correlation between the candidate HEAD and
    the overlap tail of the previous frame, so the splice realigns to the
    signal's own period); output frames are written Hs = hop_a/speed
    apart, so the output length is the input length / speed. Pitch is
    untouched: no resampling happens anywhere."""
    n_frames, nch = x.shape
    # ~20 ms analysis hop, 60 ms frames: with n = 3*hop_a the overlap
    # region prev_frame[hop_s : hop_s + hop_a] exists at every allowed
    # speed (hop_s <= 2*hop_a exactly when speed >= 0.5)
    hop_a = max(256, int(rate * 0.02))
    n = 3 * hop_a
    if n_frames <= n + 2:  # shorter than one frame: pass the audio through
        return x.copy()
    hop_s = max(1, int(round(hop_a / speed)))  # synthesis hop: output cadence
    search = hop_a // 2           # +/- search window around the nominal pos
    win = np.hanning(n + 2)[1:-1]

    pad = search + hop_a
    padded = np.concatenate([np.zeros((pad, nch)), x,
                             np.zeros((search + n, nch))], axis=0)
    # frame k is read from analysis position p_k (index into `padded`)
    out_len = int(n_frames / speed) + n + 2 * hop_s
    out = np.zeros((out_len, nch))
    norm = np.zeros(out_len)

    pos = pad  # first frame starts at the real sample 0
    out_pos = 0
    prev_tail = None
    while pos + n < len(padded) and out_pos + n < out_len:
        if prev_tail is not None:
            # the next frame's head must continue the previous frame's
            # overlap tail: search +-search around the ANALYSIS position
            # the output clock implies (input time = output time * speed,
            # so the search never drifts between frames)
            nominal = pad + int(round(out_pos * speed))
            lo = max(0, nominal - search)
            hi = min(len(padded) - n, nominal + search)
            if hi < lo:
                break  # the frame that would follow runs past the input
            cands = np.stack([padded[c:c + hop_a]
                              for c in range(lo, hi + 1)])  # (K, hop_a, nch)
            cands = cands - cands.mean(axis=1, keepdims=True)
            # match the candidate HEAD against the overlap tail of the
            # previous frame AT ITS OUTPUT OFFSET: the new frame head
            # lands over prev_frame[hop_s : hop_s + hop_a] in the blend
            tail = prev_tail[hop_s:hop_s + hop_a]
            ref = tail - tail.mean(axis=0)
            num = (cands * ref).sum(axis=(1, 2))
            # normalised per channel then summed: scale-invariant per
            # channel so a quiet stereo channel cannot dominate the match
            den = (np.sqrt((cands ** 2).sum(axis=2)).sum(axis=1)
                   * np.sqrt((ref ** 2).sum(axis=0)).sum()) + 1e-12
            pos = lo + int(np.argmax(num / den))
        frame = padded[pos:pos + n]
        out[out_pos:out_pos + n] += frame * win[:, None]
        norm[out_pos:out_pos + n] += win
        prev_tail = frame
        out_pos += hop_s
    norm = np.maximum(norm, 1e-9)
    out /= norm[:, None]
    # trim to the length the contract scales to (input duration / speed)
    target = max(1, int(round(n_frames / speed)))
    if out_pos < target:
        target = out_pos
    return out[:target]
