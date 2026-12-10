"""Runaway reply guard (round RG1, docs/RUNAWAY_GUARD.md).

Pure detectors for a degenerate model reply: the hub feeds every streamed
delta through a `RunawayGuard` and stops the attempt when one trips. No
I/O, no settings reads — the thresholds go into the constructor (the
server/brain merge them from `llm.runaway_guard`).

Trips (each with a reason id, also the value of `meta.runaway.reason`):

1. ``loop``           — judged once >= 600 chars are in the rolling window
   (last ``LOOP_WINDOW_CHARS`` = 8000 chars), when ANY of:

   (a) back-to-back tail repeat — a substring of 8..200 chars repeated
       ``loop_repeats`` (default 6) times back to back at the tail
       (runs on every feed; cheap);
   (b) tail recurrence — the last ``LOOP_PROBE_CHARS`` = 100 chars of the
       window occur (overlapping count, including the tail itself)
       ``loop_repeats`` times within the window. This is the primary test:
       it catches long-period loops (cycles up to ~1300 chars) that the
       ratio and the back-to-back repeat miss, while structured replies
       (tables, hourly forecast lists, docs, code) score 1-3 on it;
   (c) zlib ratio backstop — the last ``RATIO_WINDOW_CHARS`` = 4000 chars
       compress to a ratio >= ``loop_ratio`` (default 16.0). Only a
       backstop: structured replies measure up to ~9.5 on it, true loops
       23-28.

   The recurrence and ratio scans are not O(1) per feed, so they run at
   most once per ``LOOP_CHECK_STRIDE`` = 200 newly fed content chars
   (``loop_scan_runs`` counts them); the tail-repeat check runs every
   feed. A finished reply checked via ``inspect_text`` always runs the
   scans (single feed).
2. ``content_ceiling`` — visible content exceeds ``max_reply_chars``.
   Streamed tool-call argument deltas count toward this ceiling too (a
   model streaming endless gibberish into tool arguments is stopped before
   wall time); the loop detector never runs on them — JSON is legitimately
   repetitive.
3. ``reasoning_ceiling`` — hidden reasoning exceeds ``max_reasoning_chars``.
4. ``wall_time``      — one attempt streams longer than
   ``max_attempt_seconds`` after its first chunk.

Normal prose, markdown lists, tables (even 400-row ones), hourly forecast
lists and fenced code must NOT trip the loop detector (tests pin that with
realistic long replies and repo files). A tail of identical complete
sentences is NOT exempt: N copies of one sentence ("I'm doing great this
morning, thanks!" forever) IS the runaway loop shape and trips with reason
``loop``. Short repeats ("OK. OK. …") trip by tail repeat as well.
"""
from __future__ import annotations

import time
import zlib

# Reason ids (meta.runaway.reason / the log line's <reason>).
REASON_LOOP = "loop"
REASON_CONTENT = "content_ceiling"
REASON_REASONING = "reasoning_ceiling"
REASON_WALL = "wall_time"

# R3: the plain, persona-neutral notice the owner sees when the guard
# trips — a hub constant, never the model's text.
RUNAWAY_NOTICE = ("Sorry, my reply went off the rails, so I stopped it. "
                  "Could you ask me again?")

# Loop-window geometry (contract R1.1, reviewer fix round).
LOOP_WINDOW_CHARS = 8000   # rolling window size
LOOP_MIN_WINDOW = 600      # only judge once this much is in the window
LOOP_PROBE_CHARS = 100     # tail-recurrence probe length
RATIO_WINDOW_CHARS = 4000  # zlib-ratio backstop window
LOOP_CHECK_STRIDE = 200    # scans at most once per this many new content chars
SUB_MIN = 8                # tail-repeat substring: shortest
SUB_MAX = 200              # tail-repeat substring: longest

# R4 defaults (llm.runaway_guard). loop_ratio is a backstop now: raised
# from 4.0 to 16.0 because structured replies measure up to ~9.5 on the
# zlib ratio while true loops measure 23-28.
GUARD_DEFAULTS = {
    "enabled": True,
    "loop_ratio": 16.0,
    "loop_repeats": 6,
    "max_reply_chars": 24000,
    "max_reasoning_chars": 60000,
    "max_attempt_seconds": 240,
}


def guard_from_settings(settings: dict | None) -> RunawayGuard | None:
    """A guard from a merged llm settings dict, or None when the guard is
    off (`llm.runaway_guard.enabled` false). Unknown/missing keys fall
    back to GUARD_DEFAULTS."""
    cfg = (settings or {}).get("runaway_guard")
    if not isinstance(cfg, dict):
        cfg = {}
    if cfg.get("enabled") is False:
        return None
    return RunawayGuard(
        loop_ratio=float(cfg.get("loop_ratio", GUARD_DEFAULTS["loop_ratio"])),
        loop_repeats=int(cfg.get("loop_repeats", GUARD_DEFAULTS["loop_repeats"])),
        max_reply_chars=int(cfg.get("max_reply_chars",
                                    GUARD_DEFAULTS["max_reply_chars"])),
        max_reasoning_chars=int(cfg.get("max_reasoning_chars",
                                        GUARD_DEFAULTS["max_reasoning_chars"])),
        max_attempt_seconds=float(cfg.get("max_attempt_seconds",
                                          GUARD_DEFAULTS["max_attempt_seconds"])),
    )


def inspect_text(text: str, settings: dict | None = None) -> str | None:
    """The non-stream check (contract R2): run the loop + content-ceiling
    detectors over a finished reply text. Returns the reason or None.
    Wall time never applies to a text that already arrived. The whole text
    is one feed, so the recurrence/ratio scans always run here."""
    guard = guard_from_settings(settings)
    if guard is None:
        return None
    return guard.feed(text or "")


class RunawayGuard:
    """Feed every streamed delta; `feed` returns the reason when the
    attempt must stop, else None. The rolling window is capped at
    LOOP_WINDOW_CHARS; the tail-repeat check runs every feed, the
    recurrence/ratio scans at most once per LOOP_CHECK_STRIDE newly fed
    content chars, so a 24k-char reply does a bounded amount of work."""

    def __init__(self, loop_ratio: float = GUARD_DEFAULTS["loop_ratio"],
                 loop_repeats: int = GUARD_DEFAULTS["loop_repeats"],
                 max_reply_chars: int = GUARD_DEFAULTS["max_reply_chars"],
                 max_reasoning_chars: int = GUARD_DEFAULTS["max_reasoning_chars"],
                 max_attempt_seconds: float = GUARD_DEFAULTS["max_attempt_seconds"],
                 clock=time.monotonic):
        self.loop_ratio = float(loop_ratio)
        self.loop_repeats = max(2, int(loop_repeats))
        self.max_reply_chars = int(max_reply_chars)
        self.max_reasoning_chars = int(max_reasoning_chars)
        self.max_attempt_seconds = float(max_attempt_seconds)
        self._clock = clock
        self._t0: float | None = None      # first chunk's clock value
        self._window = ""                  # rolling last LOOP_WINDOW_CHARS
        self._scan_at: int | None = None   # chars at the last recurrence/ratio scan
        self.chars = 0                     # visible content chars fed
        self.reasoning_chars = 0           # hidden reasoning chars fed
        self.loop_scan_runs = 0            # recurrence/ratio scans run (tests)
        self.tripped: str | None = None    # first reason seen

    # ── feeding ────────────────────────────────────────────────────────
    def feed(self, text: str, reasoning: bool = False) -> str | None:
        """One streamed delta. Content deltas feed the loop/ceiling
        detectors; `reasoning=True` deltas only count toward the
        reasoning ceiling. Returns the reason on trip, else None."""
        if not text:
            return self.check()
        if self._t0 is None:
            self._t0 = self._clock()
        if reasoning:
            self.reasoning_chars += len(text)
            if self.reasoning_chars > self.max_reasoning_chars:
                return self._trip(REASON_REASONING)
            return self.check()
        self.chars += len(text)
        self._window = (self._window + text)[-LOOP_WINDOW_CHARS:]
        if self.chars > self.max_reply_chars:
            return self._trip(REASON_CONTENT)
        reason = self.check()
        if reason:
            return reason
        return self._loop()

    def feed_tool_arguments(self, text: str) -> str | None:
        """One streamed tool-call argument delta
        (`delta.tool_calls[*].function.arguments`). Argument text counts
        toward the content ceiling only — JSON is legitimately repetitive,
        so the loop detector never runs on it (RG1 round 2: a model
        streaming endless gibberish into tool arguments is stopped before
        wall time). Starts the wall clock like any other delta."""
        if not text:
            return self.check()
        if self.tripped:
            return self.tripped
        if self._t0 is None:
            self._t0 = self._clock()
        self.chars += len(text)
        if self.chars > self.max_reply_chars:
            return self._trip(REASON_CONTENT)
        return None

    def check(self) -> str | None:
        """Wall-time check (contract R1.4): callable between chunks even
        when a chunk carried no text."""
        if self.tripped:
            return self.tripped
        if self._t0 is not None and \
                self._clock() - self._t0 > self.max_attempt_seconds:
            return self._trip(REASON_WALL)
        return None

    def seconds(self) -> float:
        return 0.0 if self._t0 is None else self._clock() - self._t0

    # ── detectors ──────────────────────────────────────────────────────
    def _loop(self) -> str | None:
        """The loop detector. (a) runs on every feed (cheap tail check);
        (b)+(c) are the expensive scans and are throttled to at most once
        per LOOP_CHECK_STRIDE newly fed content chars."""
        w = self._window
        if len(w) < LOOP_MIN_WINDOW:
            return None
        # (a) a short substring repeated back to back at the tail
        top = min(SUB_MAX, len(w) // self.loop_repeats)
        for size in range(SUB_MIN, top + 1):
            tail = w[-size:]
            if w.endswith(tail * self.loop_repeats):
                return self._trip(REASON_LOOP)
        # (b)+(c): throttled scans
        if self._scan_at is not None and \
                self.chars - self._scan_at < LOOP_CHECK_STRIDE:
            return None
        self._scan_at = self.chars
        self.loop_scan_runs += 1
        # (b) tail recurrence: the last LOOP_PROBE_CHARS chars occur
        # (overlapping, including the tail itself) loop_repeats times in
        # the window — catches long-period loops up to ~1300-char cycles
        probe = w[-LOOP_PROBE_CHARS:]
        count = 0
        start = 0
        while True:
            i = w.find(probe, start)
            if i < 0:
                break
            count += 1
            start = i + 1
        if count >= self.loop_repeats:
            return self._trip(REASON_LOOP)
        # (c) zlib ratio backstop over the last RATIO_WINDOW_CHARS
        seg = w[-RATIO_WINDOW_CHARS:]
        raw = zlib.compress(seg.encode("utf-8"))
        if raw and len(seg) / len(raw) >= self.loop_ratio:
            return self._trip(REASON_LOOP)
        return None

    def _trip(self, reason: str) -> str:
        self.tripped = reason
        return reason