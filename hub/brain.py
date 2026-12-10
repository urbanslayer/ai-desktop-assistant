"""Her brain: talk to any OpenAI-compatible server (/v1/chat/completions).

A port of riko/llm.py for the hub: same thinking-block stripping, same
streaming-first request with a non-streaming fallback, same reasoning-model
retry (empty reply + finish_reason 'length' -> one retry at double the token
budget, capped at 16384), and model 'auto' = first id from /v1/models.

Unlike the old module this is stateless per call: it takes a settings dict
(already merged with defaults by the server) and a ready-made message list,
and it does not touch history files — the hub store owns those.
"""
import hashlib
import json
import re
import threading
import time

from openai import OpenAI

try:  # package import (repo root: `from hub.brain import ...`)
    from . import runaway as _rg
except ImportError:  # standalone: modules sit next to this file (Docker: /app)
    import runaway as _rg  # type: ignore[no-redef]

# Reasoning models sometimes leave their thinking inline instead of in a separate field.
_THINK = re.compile(r"<think.*?</think>", re.DOTALL | re.IGNORECASE)
_BLANK_RUN = re.compile(r"\n{3,}")

_MAX_TOKENS_RETRY_CAP = 16384  # the one doubling retry stops here

# Cut-off reply guard (docs/API.md "Cut-off reply guard"): some template
# builds (live: qwen4exp on vLLM with chat_template_kwargs.enable_thinking
# = false) end the stream after a couple of words with finish_reason
# 'stop'. A reply this short without terminal punctuation is the cut-off,
# not the answer.
_CUT_OFF_WORDS = 4
_CUT_OFF_CHARS = 25
_TERMINAL = ".!?…"
_CLOSERS = "\"'“”’«»)]}"
_VARIATION = "\ufe0f\u200d\u20e3"
# leading [happy]-style tags (emotion + action) are not part of the words
# we count; a bracket token right before '(' / '[' is a markdown link, keep it
_LEAD_TAG = re.compile(r"\s*[\[({<][A-Za-z][A-Za-z _-]{0,23}[\])}>](?![\(\[])")

LLM_DEFAULTS = {
    "base_url": "",
    "api_key": "",
    "model": "auto",
    "temperature": 0.8,
    "max_tokens": 4096,       # reasoning models burn this on hidden thinking
    "max_history": 40,
    "reasoning_effort": "",    # omitted from the request when empty
    "extra_body": {},          # vendor-specific passthrough fields
    "debug_prompt_hash": False,  # HA1: log prefix hashes per LLM call
    # RG1 (docs/RUNAWAY_GUARD.md): the hub-side runaway reply guard
    "runaway_guard": dict(_rg.GUARD_DEFAULTS),
}

DEFAULT_SWITCH_PHRASES = ["switch to", "change to", "become", "persona", "talk to",
                          "i want to talk to"]

EMPTY_REPLY = "...sorry senpai, I lost my train of thought."


def _sha12(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:12]


def log_prompt_hashes(kind: str, settings: dict, messages: list,
                      tools: list | None) -> None:
    """HA1 opt-in prefix diagnostics (`llm.debug_prompt_hash`): one stdout
    line per LLM call with the sha256 (first 12 hex) of the leading system
    message content and of the tools array JSON, plus counts — never any
    prompt content. When a prewarm and the next real turn print DIFFERENT
    msg0/tools hashes, the divergence is proven from live logs alone and
    which half (system text vs tools array) diverged says where to look
    (docs/API.md "Chat prewarm")."""
    if not settings.get("debug_prompt_hash"):
        return
    try:
        m0 = _sha12(messages[0].get("content")) if messages else "-"
        th = _sha12(json.dumps(tools or [], ensure_ascii=False))
        print(f"[llm-prompt] {kind} msg0_sha={m0} tools_sha={th} "
              f"tools={len(tools or [])} msgs={len(messages)}", flush=True)
    except Exception:  # never let a debug line break a turn
        pass


class ToolsRejected(Exception):
    """The server 400'd the `tools` parameter itself (not the prompt): the
    model/server build cannot do function calling. The caller retries the
    turn without tools and marks it in /api/tools/status."""


def _looks_like_tools_rejection(e: Exception) -> bool:
    if getattr(e, "status_code", None) != 400:
        return False
    text = str(e).lower()
    return "tool" in text or "function" in text


def clean(text):
    """Strip inline think-blocks and whitespace from a model reply."""
    text = _THINK.sub("", text or "")
    if "</think>" in text:  # an opening tag the server already ate
        text = text.split("</think>", 1)[1]
    text = _BLANK_RUN.sub("\n\n", text.strip())  # reasoning models love trailing blank lines
    return text.strip()


def _finalize_calls(calls: dict) -> list[dict]:
    """Collected streaming deltas -> [{id, name, arguments}] in index order."""
    out = []
    for i, idx in enumerate(sorted(calls)):
        slot = calls[idx]
        out.append({"id": slot["id"] or f"call_{i}", "name": slot["name"],
                    "arguments": slot["arguments"] or ""})
    return out


def _strip_lead_tags(text: str) -> str:
    """Drop leading [happy]/[wave]-style tags before judging a reply: the
    server strips them later anyway, so '[happy]' alone IS an empty reply."""
    while True:
        m = _LEAD_TAG.match(text)
        if not m:
            return text.strip()
        text = text[m.end():]


def _ends_emoji(text: str) -> bool:
    t = text.rstrip(_VARIATION)
    if not t:
        return False
    cp = ord(t[-1])
    return cp >= 0x1F000 or 0x2600 <= cp <= 0x27BF or 0x2B00 <= cp <= 0x2BFF


def _ends_complete(text: str) -> bool:
    """Does the reply end like a finished thought: terminal punctuation
    (. ! ? …), optionally followed by closing quotes/brackets ('Done!'
    '"Done!"' '(done!)'), or a closing emoji?"""
    t = (text or "").rstrip()
    if not t:
        return False
    if _ends_emoji(t):
        return True
    core = t.rstrip(_CLOSERS) or t
    return bool(core) and core[-1] in _TERMINAL


def _looks_cut_off(text: str, finish: str | None) -> bool:
    """Is this final, tool-call-free reply a stream that died mid-sentence?
    `text` must already be clean()."""
    probe = _strip_lead_tags(text)
    if not probe:
        # empty / whitespace-only, or the reply was nothing but tags; an
        # empty 'length' reply is the token-doubling retry's territory above
        return finish != "length"
    if finish not in ("stop", "length"):
        return False
    if _ends_complete(probe):
        return False
    if finish == "length":
        return True  # the token budget died mid-sentence, whatever its size
    return len(probe.split()) < _CUT_OFF_WORDS or len(probe) < _CUT_OFF_CHARS


def _retry_kwargs(kwargs: dict) -> tuple[dict, bool]:
    """Same kwargs, minus an explicit thinking-off switch: a cut-off stream
    with enable_thinking=false usually means the template cut into the
    answer, so the retry lets the model think again. reasoning_effort and
    every other passthrough key stay. Returns (kwargs, dropped_thinking)."""
    eb = kwargs.get("extra_body")
    if not isinstance(eb, dict):
        return kwargs, False
    ctk = eb.get("chat_template_kwargs")
    if not (isinstance(ctk, dict) and ctk.get("enable_thinking") is False):
        return kwargs, False
    eb2 = dict(eb)
    ctk2 = {k: v for k, v in ctk.items() if k != "enable_thinking"}
    if ctk2:
        eb2["chat_template_kwargs"] = ctk2
    else:
        eb2.pop("chat_template_kwargs", None)
    kw2 = dict(kwargs)
    kw2["extra_body"] = eb2
    return kw2, True


class TurnCancelled(RuntimeError):
    """The web chat's client went away (Stop button / closed tab) mid-turn
    (docs/WEBCHAT.md SSE). Raised between stream chunks by the optional
    `stream` hook; a RuntimeError so _attempt's plain-retry fallback never
    swallows it. The partial text lives on the hook (TurnStream)."""


class RunawayReply(RuntimeError):
    """RG1 (docs/RUNAWAY_GUARD.md): the runaway guard stopped this attempt
    — the reply had gone off the rails (loop / ceiling / wall time). A
    RuntimeError like TurnCancelled so _attempt's plain-retry fallback
    never swallows it, and _run never retries it. The caller (server.py)
    stores the plain RUNAWAY_NOTICE instead of the model's text."""

    def __init__(self, reason: str, chars: int = 0, seconds: float = 0.0,
                 model: str = ""):
        super().__init__(reason)
        self.reason = str(reason)
        self.chars = int(chars)
        self.seconds = float(seconds)
        self.model = str(model)


def _attempt(client, model, messages, temperature, budget, kwargs, want_tools,
             stream=None, runaway=None):
    """One completion attempt: streaming when the server supports it.

    Returns (text, finish_reason, thought, tool_calls). reasoning models keep
    the connection quiet while they think, and stream chunks do not expire
    the read timeout the way one long non-stream body does; tool_calls
    arrive as per-index deltas and are stitched here.

    `stream` (web chat only, docs/WEBCHAT.md; None for every other caller):
    a hub.conversations.TurnStream-like hook. attempt_start() runs before
    the request, on_delta(text) per content chunk, and its `cancelled` flag
    is checked between chunks -> TurnCancelled.

    `runaway` (RG1, docs/RUNAWAY_GUARD.md): the merged llm settings dict.
    A hub.runaway.RunawayGuard is built per attempt from it and fed every
    content/reasoning delta beside the cancel check; on trip the stream is
    closed, the trip is logged and RunawayReply(reason) is raised."""
    if stream is not None:
        if stream.cancelled:
            raise TurnCancelled("cancelled before the model call")
        stream.attempt_start()
    guard = _rg.guard_from_settings(runaway)
    try:
        stream_resp = client.chat.completions.create(
            model=model, messages=messages, temperature=temperature,
            max_tokens=budget, stream=True, **kwargs,
        )
        parts = []
        calls: dict = {}
        finish = None
        thought = False
        for chunk in stream_resp:
            if stream is not None and stream.cancelled:
                close = getattr(stream_resp, "close", None)
                if callable(close):
                    try:
                        close()   # stop the server generating for nobody
                    except Exception:
                        pass
                raise TurnCancelled("client went away mid-reply")
            if chunk.choices and chunk.choices[0].delta:
                delta = chunk.choices[0].delta
                if delta.content:
                    parts.append(delta.content)
                    if stream is not None:
                        stream.on_delta(delta.content)
                # vLLM/llama.cpp/Ollama put hidden thinking here, not in content
                if getattr(delta, "reasoning_content", None):
                    thought = True
                for tc in (getattr(delta, "tool_calls", None) or []):
                    slot = calls.setdefault(tc.index or 0,
                                            {"id": "", "name": "", "arguments": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if fn.name:
                            slot["name"] += fn.name
                        if fn.arguments:
                            slot["arguments"] += fn.arguments
            # RG1: feed the guard beside the cancel check; trip -> stop now
            if guard is not None:
                reason = None
                if chunk.choices and chunk.choices[0].delta:
                    delta = chunk.choices[0].delta
                    if delta.content:
                        reason = guard.feed(delta.content)
                    if reason is None and getattr(delta, "reasoning_content", None):
                        reason = guard.feed(delta.reasoning_content, reasoning=True)
                    if reason is None:
                        # RG1 round 2: streamed tool-call argument text
                        # counts toward the content ceiling (never the
                        # loop detector — JSON is legitimately repetitive)
                        for tc in (getattr(delta, "tool_calls", None) or []):
                            fn = getattr(tc, "function", None)
                            if fn is not None and fn.arguments:
                                reason = guard.feed_tool_arguments(fn.arguments)
                                if reason:
                                    break
                reason = reason or guard.check()
                if reason:
                    close = getattr(stream_resp, "close", None)
                    if callable(close):
                        try:
                            close()   # stop the server generating for nobody
                        except Exception:
                            pass
                    print(f"[hub-brain] runaway guard tripped: {reason} "
                          f"after {guard.chars} chars / {guard.seconds():.0f} s "
                          f"(model={model})", flush=True)
                    raise RunawayReply(reason, chars=guard.chars,
                                       seconds=guard.seconds(), model=model)
            if chunk.choices:
                finish = chunk.choices[0].finish_reason or finish
        if finish is None:  # the stream died mid-reply; do not save half a sentence
            raise RuntimeError("the LLM closed the stream before finishing its reply")
        return "".join(parts), finish, thought, _finalize_calls(calls)
    except RuntimeError:
        raise
    except Exception as e:  # server without streaming support (or a transport hiccup): try once, plain
        print(f"[hub-brain] streaming failed ({type(e).__name__}: {e}); retrying without stream")
        try:
            response = client.chat.completions.create(
                model=model, messages=messages, temperature=temperature,
                max_tokens=budget, **kwargs,
            )
        except Exception as e2:
            if want_tools and (_looks_like_tools_rejection(e2)
                               or _looks_like_tools_rejection(e)):
                raise ToolsRejected(f"{type(e2).__name__}: {e2}") from e2
            raise
        message = response.choices[0].message
        text = message.content or ""
        thought = bool(getattr(message, "reasoning_content", None))
        # RG1: the non-stream fallback has no deltas to feed — check the
        # finished text with the same detectors (loop + content ceiling)
        if guard is not None:
            reason = guard.feed(text)
            if reason:
                print(f"[hub-brain] runaway guard tripped: {reason} "
                      f"after {guard.chars} chars / {guard.seconds():.0f} s "
                      f"(model={model})", flush=True)
                raise RunawayReply(reason, chars=guard.chars,
                                   seconds=guard.seconds(), model=model)
        if stream is not None and text:
            stream.on_delta(text)   # non-streaming server: one big delta
        tool_calls = [{"id": tc.id or f"call_{i}", "name": tc.function.name or "",
                       "arguments": tc.function.arguments or ""}
                      for i, tc in enumerate(message.tool_calls or [])]
        return text, response.choices[0].finish_reason, thought, tool_calls


def _run(client, model, messages, temperature, max_tokens,
         reasoning_effort=None, extra_body=None, tools=None, stream=None,
         cut_off_retry=True, runaway=None):
    """A completion with the reasoning-model token retry: empty reply +
    finish_reason 'length' -> one retry at double the budget, capped; plus
    the cut-off reply guard: a final answer (no tool calls) that looks like
    a stream that died mid-sentence gets ONE retry on the same messages.
    The two share one retry budget: at most one second attempt per call.

    RG1 (docs/RUNAWAY_GUARD.md): `runaway` is the merged llm settings dict
    for the guard; a RunawayReply from _attempt propagates with NO retry,
    and a finish=length reply whose text already loops (degenerate, not
    starved) skips both retries."""
    kwargs = {}
    if reasoning_effort:
        kwargs["reasoning_effort"] = reasoning_effort
    if extra_body:
        kwargs["extra_body"] = dict(extra_body)
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"

    text, finish, thought, tool_calls = _attempt(
        client, model, messages, temperature, max_tokens, kwargs, bool(tools),
        stream=stream, runaway=runaway)
    # RG1: text that already loops is degenerate — the retry machinery
    # would only burn another budget on it (the streaming guard normally
    # raises RunawayReply first; this covers disabled guards and the
    # non-stream fallback shape)
    degenerate = bool(text.strip()) and _rg.inspect_text(text, runaway) is not None
    retried = False
    if not text.strip() and not tool_calls and finish == "length" and not degenerate:
        retry = min(max_tokens * 2, _MAX_TOKENS_RETRY_CAP)
        if retry > max_tokens:
            retried = True
            print(f"[hub-brain] ran out of tokens while thinking; retrying with {retry}")
            text, finish, thought, tool_calls = _attempt(
                client, model, messages, temperature, retry, kwargs, bool(tools),
                stream=stream, runaway=runaway)
        if not text.strip():
            print(f"[hub-brain] the reply stayed empty after every token went to "
                  f"{'hidden thinking' if thought else 'generation'}: raise llm.max_tokens "
                  "in the hub settings, set llm.reasoning_effort, or disable thinking, "
                  "e.g. llm.extra_body: {chat_template_kwargs: {enable_thinking: false}} "
                  "for Qwen on vLLM/llama.cpp")
    if not tool_calls and not retried and cut_off_retry and not degenerate:
        probe = clean(text)
        if _looks_cut_off(probe, finish):
            print(f"[hub-brain] reply looked cut off ({len(probe)} chars, "
                  f"finish={finish}); retrying once")
            retry_kwargs, dropped = _retry_kwargs(kwargs)
            if dropped:
                print("[hub-brain] cut-off retry: dropped enable_thinking=false, "
                      "this attempt may think")
            r_text, r_finish, r_thought, r_calls = _attempt(
                client, model, messages, temperature, max_tokens,
                retry_kwargs, bool(tools), stream=stream, runaway=runaway)
            if r_calls:  # the retry found a tool to call: always the better turn
                return r_text, r_calls
            r_probe = clean(r_text)
            # take the retry when it reads complete or says more than the
            # fragment did; otherwise keep the longer of the two (the
            # fragment — an empty retry can never be the longer one)
            if r_probe and (_ends_complete(_strip_lead_tags(r_probe))
                            or len(r_probe) > len(probe)):
                text = r_text
    # both attempts cut off with nothing to show -> '' (the caller's
    # EMPTY_REPLY placeholder takes over)
    return text, tool_calls


def _complete(client, model, messages, temperature, max_tokens,
              reasoning_effort=None, extra_body=None, stream=None,
              cut_off_retry=True, runaway=None):
    """Ask the model one plain question; returns the raw text (thinking
    blocks may still be inline — clean() strips them later)."""
    text, _calls = _run(client, model, messages, temperature, max_tokens,
                        reasoning_effort=reasoning_effort, extra_body=extra_body,
                        stream=stream, cut_off_retry=cut_off_retry,
                        runaway=runaway)
    return text


# docs/MODEL_AUTO.md: how long a resolved 'auto' answer stays fresh. Short
# enough that a deliberate model switch on the fleet is followed within
# seconds, long enough that a conversation does not hit /v1/models per turn.
AUTO_MODELS_TTL_S = 5.0


class NoResidentModel(RuntimeError):
    """`model: "auto"` found no resident model on the fleet (everything
    parked/cold). Prewarm and background work MUST NOT ask the fleet to
    load one — the load evicts whatever the owner loaded on purpose
    (docs/MODEL_AUTO.md); they wait instead."""


def _entry_field(entry, name):
    """Read `name` from a /v1/models entry of ANY shape: a plain dict (raw
    JSON in tests), or an OpenAI-SDK Model whose extra fields (`state`,
    `capabilities`) land in `model_extra` / `__pydantic_extra__` because
    the class allows extras. Plain servers simply lack the fields -> None."""
    if isinstance(entry, dict):
        return entry.get(name)
    for attr in ("model_extra", "__pydantic_extra__"):
        try:
            extra = getattr(entry, attr, None)
        except Exception:
            extra = None
        if isinstance(extra, dict) and extra.get(name) is not None:
            return extra[name]
    dump = getattr(entry, "model_dump", None)
    if callable(dump):
        try:
            data = dump()
        except Exception:
            data = None
        if isinstance(data, dict) and data.get(name) is not None:
            return data[name]
    val = getattr(entry, name, None)
    return None if callable(val) else val


def _entry_view(entry) -> dict:
    """Normalise one /v1/models entry to {id, chat, state} (docs/MODEL_AUTO.md
    step 2): no `capabilities` at all means a plain OpenAI-compatible server
    — assume chat, exactly as before."""
    caps = _entry_field(entry, "capabilities")
    if caps is None:
        chat = True
    elif isinstance(caps, dict):
        chat = bool(caps.get("chat"))
    else:
        chat = bool(getattr(caps, "chat", False))
    state = _entry_field(entry, "state")
    return {"id": _entry_field(entry, "id"), "chat": chat,
            "state": str(state) if state else None}


def _pick_chat_model(entries: list[dict], last_used: str | None,
                     purpose: str, base_url: str) -> str:
    """The 'auto' resolution rules of docs/MODEL_AUTO.md over normalised
    chat-capable entries. `purpose` is "turn" (chat / chat_tools / test — a
    turn needs an answer, so it MAY load a parked model) or anything else
    (prewarm / background — never loads: raises NoResidentModel when the
    fleet lists no resident model)."""
    ids = [str(e["id"]) for e in entries if e.get("id")]
    if any(e["state"] for e in entries):  # radiance-style fleet: state-aware
        residents = [str(e["id"]) for e in entries
                     if e["state"] == "resident" and e.get("id")]
        if residents:
            # sticky: keep what we last used while it is still resident
            return last_used if last_used in residents else residents[0]
        if purpose != "turn":
            raise NoResidentModel(
                f"{base_url} has no resident model (all parked/cold); "
                "'auto' waits instead of loading one for background work")
        # a real turn needs an answer: last-used while still listed, else
        # the first parked (cheapest load), else simply the first listed
        if last_used in ids:
            return last_used
        parked = [str(e["id"]) for e in entries
                  if e["state"] == "parked" and e.get("id")]
        return parked[0] if parked else ids[0]
    # plain server (vLLM, llama.cpp, OpenRouter...): unchanged first-id
    # behaviour, sticky to the last used id while it is still listed
    return last_used if last_used in ids else ids[0]


class Brain:
    """One Brain per hub app. Resolves model 'auto' against the server's
    /v1/models per docs/MODEL_AUTO.md — it follows the model that is already
    loaded on the fleet and never causes a model switch itself; prewarm and
    background work raise NoResidentModel while nothing is resident. The
    resolution is cached for AUTO_MODELS_TTL_S (constructor-overridable) and
    the last-used id is remembered per (base_url, api_key) for stickiness;
    settings PUT calls invalidate() and clears both. Everything else is a
    per-call OpenAI client."""

    def __init__(self, models_ttl_s: float = AUTO_MODELS_TTL_S):
        self._ttl = max(0.0, float(models_ttl_s))
        self._cache = {}  # (base_url, api_key) -> (resolved id, monotonic deadline)
        self._last = {}   # (base_url, api_key) -> last id that was resolved for a request
        self._lock = threading.Lock()

    def invalidate(self):
        """LLM settings changed: drop the TTL cache AND the sticky last-used
        id so the next call re-resolves against the (possibly new) server."""
        with self._lock:
            self._cache.clear()
            self._last.clear()

    def cached_model(self, settings: dict) -> str | None:
        """What we believe the model is right now, without touching the network:
        the resolved 'auto' id if we have one, the explicit model, else None."""
        model = settings.get("model") or "auto"
        if model != "auto":
            return model
        with self._lock:
            return self._last.get((settings.get("base_url", ""), settings.get("api_key", "")))

    def _resolve_model(self, client: OpenAI, settings: dict,
                       purpose: str = "turn") -> str:
        """Purpose is "turn" (chat/chat_tools/test) or "prewarm"/"background";
        only turns may load a parked model (docs/MODEL_AUTO.md)."""
        model = settings.get("model") or "auto"
        if model != "auto":
            return model
        base_url = settings.get("base_url", "")
        key = (base_url, settings.get("api_key", ""))
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[1] > now:
                return hit[0]
            last_used = self._last.get(key)
        entries = [_entry_view(m) for m in client.models.list()]
        if not entries:
            raise RuntimeError(f"{base_url} lists no models; set the model in the hub settings")
        chat_entries = [e for e in entries if e["chat"] and e["id"]]
        if not chat_entries:
            raise RuntimeError(f"{base_url} lists no chat-capable models; "
                               "set the model in the hub settings")
        chosen = _pick_chat_model(chat_entries, last_used, purpose, base_url)
        with self._lock:
            self._cache[key] = (chosen, time.monotonic() + self._ttl)
            self._last[key] = chosen
        return chosen

    def test(self, settings: dict) -> str:
        """Cheap reachability/auth check for POST /api/settings/test: always
        hits /v1/models over the network (bad base_url/key surface there),
        resolves 'auto' with the TURN rules of docs/MODEL_AUTO.md (resident
        first; last-used/parked/first-listed when nothing is resident — a
        test, like a turn, may load a model) and refreshes the cache.
        Returns the model that would be used; raises on any transport/auth
        failure."""
        base_url = settings.get("base_url") or ""
        if not base_url:
            raise RuntimeError("LLM not configured")
        client = OpenAI(base_url=base_url, api_key=_api_key_arg(settings), timeout=30)
        entries = [_entry_view(m) for m in client.models.list()]
        model = settings.get("model") or "auto"
        if model == "auto":
            if not entries:
                raise RuntimeError(f"{base_url} lists no models; set the model in the hub settings")
            chat_entries = [e for e in entries if e["chat"] and e["id"]]
            if not chat_entries:
                raise RuntimeError(f"{base_url} lists no chat-capable models; "
                                   "set the model in the hub settings")
            key = (base_url, settings.get("api_key", ""))
            with self._lock:
                last_used = self._last.get(key)
            model = _pick_chat_model(chat_entries, last_used, "turn", base_url)
            with self._lock:
                self._cache[key] = (model, time.monotonic() + self._ttl)
                self._last[key] = model
        return model

    def plain(self, settings: dict, messages: list[dict]) -> str:
        """Background helper call (memory worker, round M2): same plumbing
        as chat() but returns the cleaned text verbatim — possibly empty,
        never the EMPTY_REPLY placeholder (an empty summary must look
        empty to the caller). Background purpose: under 'auto' it raises
        NoResidentModel instead of loading a parked model (docs/MODEL_AUTO.md)."""
        base_url = settings.get("base_url") or ""
        if not base_url:
            raise RuntimeError("LLM not configured")
        client = OpenAI(base_url=base_url, api_key=_api_key_arg(settings), timeout=120)
        model = self._resolve_model(client, settings, purpose="background")
        log_prompt_hashes("plain", settings, messages, None)
        raw = _complete(
            client, model, messages,
            float(settings.get("temperature", 0.8)),
            int(settings.get("max_tokens", 4096) or 4096),
            reasoning_effort=settings.get("reasoning_effort") or None,
            extra_body=settings.get("extra_body") or None,
            # a short answer without final punctuation (a chat title, WC3)
            # is not a cut-off stream: callers opt out of that retry
            cut_off_retry=settings.get("cut_off_retry", True) is not False,
            runaway=settings,
        )
        return clean(raw)

    def chat(self, settings: dict, messages: list[dict], stream=None) -> str:
        """One model turn. `settings` is the merged llm settings object; `messages`
        is the full list including the leading system prompt. Raises on any
        transport/model failure; returns the cleaned reply (never empty).
        `stream`: optional web-chat delta/cancel hook (see _attempt)."""
        base_url = settings.get("base_url") or ""
        if not base_url:
            raise RuntimeError("LLM not configured")
        client = OpenAI(base_url=base_url, api_key=_api_key_arg(settings), timeout=120)
        model = self._resolve_model(client, settings)
        log_prompt_hashes("chat", settings, messages, None)
        raw = _complete(
            client, model, messages,
            float(settings.get("temperature", 0.8)),
            int(settings.get("max_tokens", 4096) or 4096),
            reasoning_effort=settings.get("reasoning_effort") or None,
            extra_body=settings.get("extra_body") or None,
            stream=stream,
            runaway=settings,
        )
        answer = clean(raw)
        return answer or EMPTY_REPLY

    def chat_tools(self, settings: dict, messages: list[dict],
                   tools: list[dict], stream=None) -> dict:
        """One model step WITH function calling. Returns
        {text: <cleaned, may be empty>, tool_calls: [{id,name,arguments}]}.
        Raises ToolsRejected when the server 400s the `tools` parameter
        itself; any other transport/model failure raises as usual."""
        base_url = settings.get("base_url") or ""
        if not base_url:
            raise RuntimeError("LLM not configured")
        client = OpenAI(base_url=base_url, api_key=_api_key_arg(settings), timeout=120)
        model = self._resolve_model(client, settings)
        log_prompt_hashes("chat_tools", settings, messages, tools)
        raw, tool_calls = _run(
            client, model, messages,
            float(settings.get("temperature", 0.8)),
            int(settings.get("max_tokens", 4096) or 4096),
            reasoning_effort=settings.get("reasoning_effort") or None,
            extra_body=settings.get("extra_body") or None,
            tools=tools,
            stream=stream,
            runaway=settings,
        )
        return {"text": clean(raw), "tool_calls": tool_calls}

    def prewarm(self, settings: dict, messages: list[dict],
                tools: list[dict] | None = None, label: str = "") -> dict:
        """Cache-warming request (docs/API.md "Chat prewarm"): the SAME prompt
        a real turn will lead with, answered with max_tokens=1 so the server
        prefills it and publishes the prefix into its prompt cache without
        spending time on a reply. The answer is discarded. Non-streaming so
        the usage block (prompt_tokens, cached_tokens) comes back for logging.
        `label` rides OpenRouter's `session_id` field (radiance accepts it as
        a conversation label) so the prewarm line is recognisable in the
        server log. Raises on transport failures; falls back to no-tools once
        when the server 400s the `tools` parameter. Under 'auto' a fleet with nothing
        resident raises NoResidentModel BEFORE any request goes out: a warm
        must never load a model (docs/MODEL_AUTO.md)."""
        base_url = settings.get("base_url") or ""
        if not base_url:
            raise RuntimeError("LLM not configured")
        client = OpenAI(base_url=base_url, api_key=_api_key_arg(settings),
                        timeout=600)
        model = self._resolve_model(client, settings, purpose="prewarm")
        log_prompt_hashes(f"prewarm {label}".strip(), settings, messages,
                          tools)
        extra_body = dict(settings.get("extra_body") or {})
        if label:
            extra_body["session_id"] = label
        kwargs = {"extra_body": extra_body}

        def _call(with_tools: bool):
            kw = dict(kwargs)
            if with_tools:
                kw["tools"] = tools
                kw["tool_choice"] = "auto"
            return client.chat.completions.create(
                model=model, messages=messages,
                temperature=float(settings.get("temperature", 0.8)),
                max_tokens=1, **kw)

        t0 = time.monotonic()
        try:
            resp = _call(bool(tools))
        except Exception as e:
            if tools and _looks_like_tools_rejection(e):
                resp = _call(False)
            else:
                raise
        seconds = time.monotonic() - t0
        usage = getattr(resp, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        return {"model": model, "seconds": seconds,
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "cached_tokens": (getattr(details, "cached_tokens", None)
                                  if details is not None else None)}


def _api_key_arg(settings: dict) -> str:
    # An OpenAI-compatible server that needs no key still wants *a* key string.
    return settings.get("api_key") or "not-needed"
