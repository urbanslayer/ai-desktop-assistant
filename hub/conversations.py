"""Web chat sessions, round WC1 (docs/WEBCHAT.md).

The hub-side pieces the conversation routes in server.py lean on, kept out
of server.py so its hooks stay narrow:

- ids: Main chat = ``main-<persona_id>`` (one per persona, what the desktop
  and the Show talk in), web chats = ``c_`` + 12 url-safe chars;
- the quick title (first user message, 48 chars);
- `TurnStream`: the token-streaming + cancel hook one web-chat turn carries
  through hub/brain.py and hub/toolloop.py. It turns raw model deltas into
  SSE events (`delta` / `tool` / `replace`), hides inline <think> blocks, and
  is the cancel flag a client disconnect sets;
- SSE framing (`sse_event`, `SSE_PING`);
- `ChangeNotifier`: the per-id debounced ``conversation_changed`` event.

Pure stdlib; no imports from server/store (store's main id helper is
re-implemented here on purpose so this module stays import-cycle free).
"""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from typing import Callable

MAIN_PREFIX = "main-"
CHAT_PREFIX = "c_"
QUICK_TITLE_CHARS = 48
PREVIEW_CHARS = 120
STOPPED_MARKER = " …(stopped)"
SSE_PING = ": ping\n\n"
HEARTBEAT_S = 15.0
SOURCE_WEBCHAT = "webchat"
_CHAT_ID = re.compile(r"^c_[A-Za-z0-9_-]{12}$")
# memory write tools a temporary chat never gets (docs/WEBCHAT.md decision 3)
MEMORY_WRITE_TOOLS = frozenset({"remember", "forget_fact"})


def main_id(persona_id: str) -> str:
    return f"{MAIN_PREFIX}{persona_id}"


def is_main(conv_or_id) -> bool:
    if isinstance(conv_or_id, dict):
        return conv_or_id.get("kind") == "main"
    return str(conv_or_id or "").startswith(MAIN_PREFIX)


def new_chat_id() -> str:
    """'c_' + 12 url-safe chars (token_urlsafe(9) is exactly 12)."""
    return CHAT_PREFIX + secrets.token_urlsafe(9)[:12]


def valid_chat_id(cid: str) -> bool:
    return bool(_CHAT_ID.match(str(cid or "")))


def quick_title(text: str) -> str:
    """The immediate title of a fresh chat: its first user message's first
    48 characters on one line (docs/WEBCHAT.md "Auto titles")."""
    one = " ".join(str(text or "").split())
    return one[:QUICK_TITLE_CHARS].rstrip()


def recall_label(episode_conv: dict | None, episode_conv_id: str,
                 current_conv_id: str) -> str:
    """The label a recalled episode from ANOTHER chat carries
    (docs/WEBCHAT.md "Memory"): '(main chat)' for a Main conversation,
    '(chat "<title>")' for a web chat; '' for the current chat itself."""
    if not episode_conv_id or episode_conv_id == current_conv_id:
        return ""
    if is_main(episode_conv or episode_conv_id):
        return "(main chat)"
    title = str((episode_conv or {}).get("title") or "").strip() or "untitled"
    title = title.replace('"', "'")
    return f'(chat "{title}")'


def sse_event(event: str, data: dict) -> str:
    """One SSE frame: `event:` name + ONE JSON object on one `data:` line."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ── streaming hook ──────────────────────────────────────────────────────────

_THINK_DONE = re.compile(r"<think>.*?</think>", re.DOTALL)
# a reply's leading emotion/action tags ('[happy] [wave] Hi!'): the stored
# reply drops them (hub/emotion.py, hub/body.py), so the live bubble does too
_LEAD_TAGS = re.compile(r"^(?:\s*\[[A-Za-z][\w:\- ]{0,30}\])+\s*")
_OPEN_TAG = re.compile(r"^\s*\[[\w:\- ]{0,31}$")


def visible_text(raw: str) -> str:
    """What the owner may see of a model round's raw text so far: complete
    <think>…</think> blocks dropped, an unclosed <think> hides everything
    after it, an orphan </think> (server ate the opening tag) hides
    everything before it. Leading whitespace trimmed (models lead with
    blank lines after thinking)."""
    text = _THINK_DONE.sub("", raw or "")
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    if "<think>" in text:
        text = text.split("<think>", 1)[0]
    if _OPEN_TAG.match(text):
        return ""          # '[hap' — wait for the tag to close
    return _LEAD_TAGS.sub("", text).lstrip()


class TurnStream:
    """The per-turn streaming + cancellation hook (docs/WEBCHAT.md SSE).

    `emit(event_name, data_dict)` is called from the turn's worker threads
    (it must be thread-safe — server.py hands in loop.call_soon_threadsafe).
    hub/brain.py calls `attempt_start()` before every model attempt and
    `on_delta(text)` per streamed chunk, checking `cancelled` between
    chunks; hub/toolloop.py calls `round_start()` before every model step
    and `tool(...)` around tool calls. `cancel()` is what a client
    disconnect sets.

    Bubble model the page follows: bubble = concatenated `delta` texts; a
    `replace` sets the bubble to its text (a retry restarted a round, or
    the hub's guard chain re-ran the reply). The final stored reply rides
    `done` and is authoritative.
    """

    def __init__(self, emit: Callable[[str, dict], None] | None = None):
        self._emit = emit or (lambda _e, _d: None)
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self.shown = ""        # what the page's bubble shows right now
        self._snapshot = ""    # self.shown when the current model round began
        self._round_raw = ""   # raw text of the current round's attempt
        self.started = False

    # ── cancellation ────────────────────────────────────────────────────
    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # ── events ──────────────────────────────────────────────────────────
    def emit(self, event: str, data: dict) -> None:
        try:
            self._emit(event, data)
        except Exception:   # a dead page must never break the turn
            pass

    def start(self, **data) -> None:
        self.started = True
        self.emit("start", data)

    def round_start(self) -> None:
        """A new model step of the tool loop: earlier rounds' text stays in
        the bubble (the page keeps it as 'thinking aloud')."""
        with self._lock:
            self._snapshot = self.shown
            self._round_raw = ""

    def attempt_start(self) -> None:
        """A (re)try of the current model step: drop what the previous
        attempt of THIS step streamed (brain's token/cut-off retries)."""
        with self._lock:
            self._round_raw = ""
            if self.shown == self._snapshot:
                return
            self.shown = self._snapshot
            text = self.shown
        self.emit("replace", {"text": text})

    def on_delta(self, chunk: str) -> None:
        if not chunk:
            return
        with self._lock:
            self._round_raw += chunk
            vis = visible_text(self._round_raw)
            sep = "\n\n" if (self._snapshot and vis) else ""
            new = self._snapshot + sep + vis
            old = self.shown
            self.shown = new
        if new == old:
            return
        if new.startswith(old):
            self.emit("delta", {"text": new[len(old):]})
        else:
            self.emit("replace", {"text": new})

    def reset(self, text: str = "") -> None:
        """The hub's guard chain re-runs the whole reply: the page drops
        the bubble (replace) and the retry streams afresh."""
        with self._lock:
            self.shown = self._snapshot = text
            self._round_raw = ""
        self.emit("replace", {"text": text})

    def tool(self, name: str, label: str, status: str) -> None:
        self.emit("tool", {"name": name, "label": label, "status": status})

    def partial_text(self) -> str:
        with self._lock:
            return self.shown


# ── debounced conversation_changed ──────────────────────────────────────────

class ChangeNotifier:
    """Publishes ``conversation_changed {id, op}`` at most once per
    `interval_s` per conversation id: the first change goes out at once, a
    burst inside the window collapses into ONE trailing event (the page
    only needs "refresh this row"). `op` 'deleted' always goes out
    immediately. interval 0 = no debounce (tests)."""

    def __init__(self, publish: Callable[..., object], interval_s: float = 1.0):
        self.publish = publish
        self.interval_s = max(0.0, float(interval_s))
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._pending: dict[str, str] = {}

    def changed(self, cid: str, op: str = "updated") -> None:
        if not cid:
            return
        now = time.monotonic()
        with self._lock:
            if op == "deleted" or self.interval_s <= 0:
                self._last[cid] = now
                self._pending.pop(cid, None)
                fire = True
            else:
                last = self._last.get(cid, -1e18)
                if now - last >= self.interval_s and cid not in self._pending:
                    self._last[cid] = now
                    fire = True
                else:
                    fire = False
                    first = cid not in self._pending
                    self._pending[cid] = op
                    if first:
                        delay = max(0.0, self.interval_s - (now - last))
                        t = threading.Timer(delay, self._flush, args=(cid,))
                        t.daemon = True
                        t.start()
        if fire:
            self._send(cid, op)

    def _flush(self, cid: str) -> None:
        with self._lock:
            op = self._pending.pop(cid, None)
            if op is None:
                return
            self._last[cid] = time.monotonic()
        self._send(cid, op)

    def _send(self, cid: str, op: str) -> None:
        try:
            self.publish("conversation_changed", id=cid, op=op)
        except Exception:
            pass
