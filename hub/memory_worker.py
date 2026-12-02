"""Background memory worker for round M2 (docs/CONVERSATION_MEMORY.md).

One MemoryWorker per hub app (no process-global threads — a previous test
flake came from boot threads outliving the app; tests therefore get the
thread OFF by default and drive `tick()` directly, exactly like
TimerScheduler). Per tick it:

1. segments each conversation's messages into episodes (gap rule) and
   closes an episode once the gap has passed since its last message
   (docs/WEBCHAT.md: episodes are per CONVERSATION — a persona's Main chat
   and every non-temporary web chat; temporary chats are skipped entirely,
   and an episode's persona_id is the persona of its last message);
2. rolling summary: while an episode is open and longer than the prompt
   window, summarises the part that fell out of the window into the open
   episode's `summary` (debounced to at most one update per
   episodes.ROLLING_MIN_NEW_MSGS dropped messages);
3. summarises closed-but-unsummarised episodes oldest-first (this queue IS
   the first-start backfill over the existing history), then reflects
   lasting facts from the closed episode through the existing remember path
   (dedup, scope `user`, source `episode:<id>:<date>`);
4. keeps embedding vectors fresh (facts + episodes whose text or model id
   changed) and lazily warms the embedder once.

Every LLM call is polite to the shared model: never while a chat turn is in
flight (`is_turn_active`), at least `min_llm_gap_s` apart, failures are
logged once on the episode row and retried on later ticks. All clocks, the
LLM accessors and the turn flag are injected, so unit tests run the whole
worker with a fake LLM + fake embedder and no sleeps.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable

try:  # package import (repo root: `from hub.memory_worker import ...`)
    from . import episodes as _ep
except (ImportError, SystemError):  # standalone: hub/ is on sys.path (Docker: /app)
    import episodes as _ep  # type: ignore[no-redef]

log = logging.getLogger("hub-memory-worker")

MIN_LLM_GAP_S = 2.0     # contract: >= 2 s between worker LLM calls
TICK_S = 2.0

# docs/MODEL_AUTO.md: a 'no resident model' deferral must not spam the log —
# at most one line per this many seconds however many jobs defer.
DEFERRAL_LOG_GAP_S = 180.0


def _is_no_resident(exc: BaseException) -> bool:
    """Is `exc` hub.brain's NoResidentModel? brain is imported lazily so a
    fake-brain test run never needs the openai SDK (lazy-import discipline)."""
    try:
        from . import brain as _brain
    except (ImportError, SystemError):  # standalone: hub/ is on sys.path
        import brain as _brain  # type: ignore[no-redef]
    return isinstance(exc, _brain.NoResidentModel)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryWorker:
    def __init__(self, store, events, *,
                 get_llm: Callable[[], dict],
                 get_mem: Callable[[], dict],
                 embedder=None,
                 brain=None,
                 is_turn_active: Callable[[], bool] = lambda: False,
                 tick_s: float = TICK_S,
                 min_llm_gap_s: float = MIN_LLM_GAP_S,
                 now: Callable[[], datetime] = _utc_now,
                 sleep: Callable[[float], None] = time.sleep,
                 view_message: Callable[[dict], dict] | None = None):
        self.store = store
        self.events = events
        self.get_llm = get_llm
        self.get_mem = get_mem
        self.embedder = embedder          # EmbedderHolder or None
        if brain is None:
            try:
                from . import brain as _brain
            except (ImportError, SystemError):  # standalone: `import brain`
                import brain as _brain  # type: ignore[no-redef]
            brain = _brain.Brain()
        self.brain = brain                # tests inject a fake with .plain()
        self.is_turn_active = is_turn_active
        self.tick_s = max(0.05, float(tick_s))
        self.min_llm_gap_s = max(0.0, float(min_llm_gap_s))
        self.now = now
        self.sleep = sleep
        # docs/WEBCHAT.md WC3: how a stored row reads in a transcript —
        # attachments become '[attached: name]' (+ a text excerpt), never
        # the uploaded bytes. server.py injects hub.attachments.view_message.
        self.view_message = view_message or (lambda m: m)
        # auto-title failures per conversation (give up after a few)
        self._title_fail: dict[str, int] = {}
        self.last_error = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_llm = -1e18            # monotonic of the last worker LLM call
        self._warmed = False
        # episode ids whose failure we already logged (log once, retry quiet)
        self._logged_fail: set[tuple] = set()
        # docs/MODEL_AUTO.md: rate clock for 'no resident model' deferral lines
        self._last_deferral_log = -1e18

    def _defer(self, what: str, ident) -> None:
        """brain.NoResidentModel hit (docs/MODEL_AUTO.md): the job stays
        pending/unconsumed — it is NOT a failure, never written to
        last_error or the episode row — and we log at most one line per
        DEFERRAL_LOG_GAP_S so an all-parked fleet stays quiet."""
        now = time.monotonic()
        if now - self._last_deferral_log >= DEFERRAL_LOG_GAP_S:
            self._last_deferral_log = now
            log.info("[memory] %s %s deferred: no resident model "
                     "('auto' will not load one for background work)",
                     what, ident)

    # ── lifecycle (per app instance) ───────────────────────────────────
    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop,
                                        name="memory-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _loop(self):
        while not self._stop.wait(self.tick_s):
            try:
                self.tick()
            except Exception as e:  # never let the loop die on one bad pass
                self.last_error = f"{type(e).__name__}: {e}"[:300]
                log.warning("[memory] tick failed: %s", self.last_error)

    # ── per-tick work (tests drive this directly) ──────────────────────
    def tick(self):
        mem = self.get_mem() or {}
        # auto titles are chat bookkeeping, not memory: they run even with
        # long-term memory switched off (docs/WEBCHAT.md "Auto titles")
        self._auto_titles()
        if not mem.get("enabled", True):
            return
        self._warm_embedder(mem)
        for conv in self.store.memory_conversations():
            self._sync_episodes(conv["id"], mem)
        self._rolling_summaries(mem)
        self._summarise_pending(mem)
        self._backfill_embeddings(mem)

    def _warm_embedder(self, mem):
        if self.embedder is None or self._warmed:
            return
        if not self._embed_on(mem):
            return
        self._warmed = True
        self.embedder.warm()

    @staticmethod
    def _embed_on(mem: dict) -> bool:
        """memory.embedder = 'none'/'off' disables vectors entirely (recall
        then runs on FTS5 + recency only)."""
        return str(mem.get("embedder") or "").strip().lower() \
            not in ("none", "off")

    # 1. segmentation + closing ──────────────────────────────────────────
    def _sync_episodes(self, cid: str, mem: dict):
        gap_min = int(mem.get("episode_gap_minutes")
                      or _ep.EPISODE_GAP_MINUTES)
        messages = self._all_messages(cid)
        if not messages:
            return
        runs = _ep.segment(messages, gap_min)
        now = self.now()
        for run in runs:
            last_dt = _ep.parse_iso(run["ended_at"])
            stale = (now - last_dt).total_seconds() > gap_min * 60.0 \
                if last_dt else True
            status = "closed" if stale else "open"
            # the persona of the episode's LAST message (a web chat whose
            # persona was switched holds rows of two personas)
            pid = str(run["messages"][-1].get("persona") or "")
            existing = self.store.episode_by_conv_start(cid, run["start_msg_id"])
            if existing is None:
                self.store.insert_episode(
                    pid, run["start_msg_id"], run["end_msg_id"],
                    run["started_at"],
                    ended_at=run["ended_at"] if status == "closed" else None,
                    status=status, conversation_id=cid)
            elif existing["status"] == "open" and (
                    status == "closed" or run["end_msg_id"] > existing["end_msg_id"]):
                fields = {"end_msg_id": run["end_msg_id"]}
                if pid and pid != existing.get("persona_id"):
                    fields["persona_id"] = pid
                if status == "closed":
                    fields.update(status="closed", ended_at=run["ended_at"])
                self.store.update_episode(existing["id"], **fields)

    def _all_messages(self, cid: str, cap: int = 100_000) -> list[dict]:
        """Every message of one conversation, oldest first."""
        out, after = [], 0
        while len(out) < cap:
            page = self.store.conversation_messages_from(cid, after, 500)
            if not page:
                break
            out += [self.view_message(m) for m in page]
            after = page[-1]["id"]
            if len(page) < 500:
                break
        return out

    # 2. rolling summary of the open episode ─────────────────────────────
    def _rolling_summaries(self, mem: dict):
        if not mem.get("summaries", True):
            return
        window = self._window(mem)
        for conv in self.store.memory_conversations():
            cid = conv["id"]
            ep = self.store.open_episode("", conversation_id=cid)
            if not ep:
                continue
            messages = self._all_messages(cid)
            in_run = [m for m in messages if m["id"] >= ep["start_msg_id"]]
            if len(in_run) <= window:
                continue  # the window still covers the open episode
            covered = int(ep.get("rolling_through_msg_id") or 0)
            window_start = in_run[-1]["id"] - 0  # ids are not contiguous; use index
            spill = in_run[:len(in_run) - window]
            uncovered = [m for m in spill if m["id"] > covered]
            # debounce: at most one rolling update per ROLLING_MIN_NEW_MSGS
            # dropped messages (coverage in the meantime is the verbatim
            # spill the request builder sends, see hub/recall.py)
            if len(uncovered) < _ep.ROLLING_MIN_NEW_MSGS:
                continue
            try:
                title, summary = self._summarise(
                    uncovered, prior=ep.get("summary") or "")
            except Exception as e:
                if _is_no_resident(e):
                    # docs/MODEL_AUTO.md: parked fleet, not a failure — the
                    # uncovered messages stay uncovered until a later tick
                    self._defer("rolling summary", cid)
                    return
                raise
            if not summary:
                continue
            fields = {"summary": summary, "rolling_through_msg_id": uncovered[-1]["id"]}
            if not ep.get("title"):
                fields["title"] = title
            self.store.update_episode(ep["id"], **fields)
            self._embed_row("episodes", ep["id"],
                            (fields.get("title") or ep.get("title") or "")
                            + " " + summary)

    def _window(self, mem: dict) -> int:
        llm = self.get_llm() or {}
        return max(1, min(int(mem.get("recent_messages") or 16),
                          int(llm.get("max_history") or 40)))

    # 3. closed-episode summariser + reflect (the backfill queue) ───────
    def _summarise_pending(self, mem: dict):
        if not mem.get("summaries", True):
            return
        # one episode per tick, oldest first (the contract's backfill order)
        ep = self.store.oldest_pending_episode()
        if ep is None:
            return
        messages = [m for m in self._all_messages(self._ep_conv(ep))
                    if ep["start_msg_id"] <= m["id"] <= ep["end_msg_id"]]
        if not messages:
            # history was deleted under us: settle the row, no LLM call
            self.store.update_episode(ep["id"], title="(messages deleted)",
                                      summary="", error="")
            return
        if not self._polite_wait():
            return  # stop requested
        try:
            title, summary = self._summarise(messages, prior="")
        except Exception as e:
            if _is_no_resident(e):
                # docs/MODEL_AUTO.md: fleet parked — 'auto' must not load a
                # model for background work. The episode stays pending (no
                # error written, last_error untouched); retry on a later tick.
                self._defer("episode", ep["id"])
                return
            err = f"{type(e).__name__}: {e}"[:300]
            self.store.update_episode(ep["id"], error=err)
            self.last_error = err
            key = ("ep", ep["id"], err)
            if key not in self._logged_fail:
                self._logged_fail.add(key)
                log.warning("[memory] episode %s summarise failed: %s",
                            ep["id"], err)
            return
        if not summary:
            return  # LLM answered garbage; retry on a later tick
        self.store.update_episode(ep["id"], title=title, summary=summary,
                                  model=self.llm_model_label(), error="")
        self._embed_row("episodes", ep["id"], title + " " + summary)
        try:
            self.events.publish("episode_changed", id=ep["id"], op="summarised")
        except Exception:
            pass
        if mem.get("reflect", True):
            self._reflect(ep)

    @staticmethod
    def _ep_conv(ep: dict) -> str:
        """The conversation an episode belongs to (pre-v14 rows: Main)."""
        return str(ep.get("conversation_id") or "") or f"main-{ep['persona_id']}"

    def _summarise(self, messages: list[dict], prior: str = "") -> tuple[str, str]:
        """Summarise `messages` (chunk + merge when long); returns
        (title, summary). Every LLM call goes through the politeness gate;
        an empty return means 'no answer this tick — retry later'."""
        return self._llm_summary(_ep.chunk_messages(messages), prior=prior)

    def _llm_summary(self, chunks: list[list[dict]], prior: str = "") -> tuple[str, str]:
        """One multi-step summarisation: each chunk is its own (throttled)
        call and the assistant's previous answer carries the merge forward,
        so a long episode is summarised in chunks then merged (contract)."""
        msgs = []
        for i, chunk in enumerate(chunks):
            if not self._polite_wait():
                return "", ""
            msgs.append({"role": "user",
                         "content": _ep.summarise_prompt(
                             chunk, prior_summary=prior if i == 0 else "")})
            text = self._llm_chat([{"role": "system",
                                    "content": _ep.SUMMARISE_SYSTEM}] + msgs)
            msgs.append({"role": "assistant", "content": text})
        return _ep.parse_summary_reply(msgs[-1]["content"]) if msgs else ("", "")

    def _reflect(self, ep: dict):
        """Ask the LLM for <=5 lasting user facts from a closed episode and
        store them through the existing remember path (dedup applies)."""
        messages = [m for m in self._all_messages(self._ep_conv(ep))
                    if ep["start_msg_id"] <= m["id"] <= ep["end_msg_id"]]
        date = str(ep.get("started_at") or "")[:10]
        if not self._polite_wait():
            return
        try:
            text = self._llm_chat([
                {"role": "system", "content": "You extract memories. Reply "
                                              "with ONLY a JSON array of short sentences."},
                {"role": "user", "content": _ep.reflect_prompt(messages, date)}])
        except Exception as e:
            if _is_no_resident(e):
                # docs/MODEL_AUTO.md: try again later, not a failure (the
                # episode is already summarised; facts wait for a resident model)
                self._defer("reflect", ep["id"])
                return
            err = f"reflect {ep['id']}: {type(e).__name__}: {e}"[:300]
            self.last_error = err
            if ("reflect", ep["id"], err) not in self._logged_fail:
                self._logged_fail.add(("reflect", ep["id"], err))
                log.warning("[memory] %s", err)
            return
        stored = 0
        for fact_text in _ep.parse_facts_reply(text):
            fact, updated = self.store.upsert_fact(
                fact_text, scope="user",
                source=f"episode:{ep['id']}:{date}")
            if updated:
                continue
            stored += 1
            try:
                self.events.publish("memory_changed", id=fact["id"], op="added")
            except Exception:
                pass
        if stored:
            log.info("[memory] reflect episode=%s stored %d facts", ep["id"], stored)

    # 0. auto titles (docs/WEBCHAT.md "Auto titles", round WC3) ──────────
    TITLE_MAX_FAILS = 3

    def _auto_titles(self):
        """One untitled web chat per tick (title_source '' with a reply):
        ask the LLM for a <= 6 word title (max_tokens 24, low effort, same
        polite wait), store it as title_source 'auto' ONLY if the owner has
        not renamed it meanwhile, publish conversation_changed. Temporary
        chats never get here (they keep the quick title). NoResidentModel
        defers; other failures retry up to TITLE_MAX_FAILS times."""
        try:
            from . import conversations as _conv
        except (ImportError, SystemError):  # standalone: hub/ on sys.path
            import conversations as _conv  # type: ignore[no-redef]
        queue = [c for c in self.store.conversations_needing_title(limit=10)
                 if self._title_fail.get(c["id"], 0) < self.TITLE_MAX_FAILS]
        if not queue:
            return
        conv = queue[0]
        cid = conv["id"]
        msgs = [m for m in self.store.conversation_messages_from(cid, 0, 6)
                if m.get("role") in ("user", "assistant")]
        msgs = [self.view_message(m) for m in msgs]
        if not any(m["role"] == "assistant" for m in msgs):
            return
        if not self._polite_wait():
            return
        try:
            raw = self._llm_chat(
                [{"role": "system", "content": _conv.AUTO_TITLE_SYSTEM},
                 {"role": "user", "content": _conv.auto_title_prompt(msgs)}],
                max_tokens=_conv.AUTO_TITLE_MAX_TOKENS,
                # 24 tokens leave no room for hidden thinking: a reasoning
                # model at effort 'low' spent all of them thinking and
                # answered '' (live radiance check, WC3). 'none' answers in
                # ~4 tokens; a server that rejects it gets the plain retry.
                effort="none",
                # a title has no final punctuation by design: brain's
                # 'reply looked cut off' retry would double every call
                retry_cut_off=False)
        except Exception as e:
            if _is_no_resident(e):
                self._defer("auto title", cid)
                return
            self._title_fail[cid] = self._title_fail.get(cid, 0) + 1
            err = f"title {cid}: {type(e).__name__}: {e}"[:300]
            self.last_error = err
            log.warning("[memory] %s", err)
            return
        title = _conv.clean_auto_title(raw)
        if not title:
            self._title_fail[cid] = self._title_fail.get(cid, 0) + 1
            return
        if self.store.set_auto_title(cid, title):
            log.info("[memory] auto title conversation=%s title=%r", cid, title)
            try:
                self.events.publish("conversation_changed", id=cid, op="updated")
            except Exception:
                pass

    # 4. embedding freshness (no LLM, cheap) ─────────────────────────────
    def _backfill_embeddings(self, mem: dict):
        h = self.embedder
        if h is None or not self._embed_on(mem) or not h.ready:
            return
        for table, limit in (("facts", 64), ("episodes", 16)):
            stale = [r for r in self.store.stale_embeddings(
                table, h.model, limit=limit) if str(r.get("text") or "").strip()]
            if not stale:
                continue
            vecs = h.embed([r["text"] for r in stale])
            if vecs is None:
                return
            try:
                from .embed import pack_vec
            except (ImportError, SystemError):  # standalone: `import embed`
                from embed import pack_vec  # type: ignore[no-redef]
            for r, v in zip(stale, vecs):
                self.store.set_embedding(table, r["id"], pack_vec(v), h.model)

    def _embed_row(self, table: str, row_id: int, text: str):
        h = self.embedder
        if h is None or not text.strip():
            return
        vecs = h.embed([text])
        if vecs:
            try:
                from .embed import pack_vec
            except (ImportError, SystemError):  # standalone: `import embed`
                from embed import pack_vec  # type: ignore[no-redef]
            self.store.set_embedding(table, row_id, pack_vec(vecs[0]), h.model)

    # ── LLM plumbing ────────────────────────────────────────────────────
    def _polite_wait(self) -> bool:
        """Gate one LLM call: never start one while a chat turn runs (the
        tick retries later) and keep min_llm_gap_s between calls. Returns
        False when this call should be skipped or stop was requested."""
        if self._stop.is_set():
            return False
        try:
            if self.is_turn_active():
                return False
        except Exception:
            pass
        while not self._stop.is_set():
            wait = (time.monotonic() - self._last_llm) < self.min_llm_gap_s
            if not wait:
                return True
            self.sleep(min(0.2, max(0.01, self.min_llm_gap_s)))
        return False

    def _llm_chat(self, messages: list[dict], max_tokens: int = 400,
                  effort: str = "low", retry_cut_off: bool = True) -> str:
        settings = dict(self.get_llm() or {})
        if not settings.get("base_url"):
            raise RuntimeError("LLM not configured")
        # low reasoning effort for background bookkeeping (contract); an
        # explicit owner setting wins, and a server that rejects the
        # parameter gets one clean retry without it
        if effort == "none" or not settings.get("reasoning_effort"):
            settings["reasoning_effort"] = effort
        try:
            settings["temperature"] = min(0.4, float(settings.get("temperature") or 0.2))
        except (TypeError, ValueError):
            settings["temperature"] = 0.2
        settings["max_tokens"] = int(max_tokens)
        if not retry_cut_off:
            settings["cut_off_retry"] = False   # hub/brain.py plain()
        self._last_llm = time.monotonic()
        try:
            return self.brain.plain(settings, messages)
        except Exception as e:
            if settings.get("reasoning_effort") in ("low", "none") and \
                    "reasoning_effort" in str(e):
                settings.pop("reasoning_effort", None)
                return self.brain.plain(settings, messages)
            raise

    def llm_model_label(self) -> str:
        llm = self.get_llm() or {}
        return str(llm.get("model") or "auto")

    # ── status for GET /api/memory/status ───────────────────────────────
    def status(self) -> dict:
        stats = self.store.episode_stats()
        pending = stats["pending"]
        return {
            "worker": {"running": self.running},
            "episodes": {"total": stats["total"],
                         "summarised": stats["summarised"],
                         "pending": pending},
            "backfill": {"running": pending > 0,
                         "done": stats["summarised"],
                         "total": stats["total"] - stats.get("open", 0)},
            **({"last_error": self.last_error} if self.last_error else {}),
        }
