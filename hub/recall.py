"""Per-turn memory assembly for round M2 (docs/CONVERSATION_MEMORY.md).

`build_turn_memory` is the ONE narrow entry point the chat request builder
calls: it decides the recent window (min(memory.recent_messages,
llm.max_history)), prepends the open episode's rolling summary to it, and
builds the "What you remember" recall block that rides AFTER the history and
right before the newest user message — so the prefix (system + summary +
window) stays byte-identical between consecutive turns and the LLM prompt
cache keeps it.

Recall ranking is hybrid: semantic cosine (when the embedder is loaded) +
FTS5 keyword + small recency and use bonuses; pinned facts are NOT here
(they stay in the system prefix). Everything is pure over duck-typed inputs
(store + EmbedderHolder) so tests drive it with fakes.
"""
from __future__ import annotations

try:  # package import (repo root: `from hub.recall import ...`)
    from . import conversations as _conv
    from . import episodes as _ep
    from . import memory as _mem
except (ImportError, SystemError):  # standalone: hub/ is on sys.path (Docker: /app)
    import conversations as _conv  # type: ignore[no-redef]
    import episodes as _ep  # type: ignore[no-redef]
    import memory as _mem  # type: ignore[no-redef]

# hybrid score weights (semantic cosine in 0..1 dominates; keyword match is
# a strong hint; recency/use only break ties)
W_SEMANTIC = 1.0
W_FTS = 0.5
W_RECENCY = 0.2      # decays over ~30 days
W_USE = 0.05         # per use, capped
USE_CAP = 4
RECENCY_HALF_DAYS = 30.0

RECALL_HEADER = "What you remember about this (facts and past conversations):"

# ── LAT2 relevance floor ──────────────────────────────────────────────────
# Live incident: "What time is it?" put 91 fact ids / ~1,444 tokens into the
# recall block — with no embedder signal every stored row passes on recency
# alone, and the block fills its whole budget. The budget is a MAX, not a
# target: a row enters only when the turn is actually about it,
#   semantic cosine >= SEM_FLOOR, or
#   an FTS keyword hit on a CONTENT word.
# SEM_FLOOR is calibrated on the real BAAI/bge-small-en-v1.5 (CPU, raw
# queries exactly like hub/embed.py sends them, no instruct prefix):
#   relevant pairs (query <-> matching memory): 0.583 (FTS-backed) .. 0.776
#   irrelevant pairs from the same queries:     0.306 .. 0.559 max 0.599
#     for content-less queries ("what time is it", "hi") which the
#     NO-CONTENT-WORD rule below removes before scoring
# 0.60 separates the scored pairs with the widest margin; the FTS-content
# path keeps high-keyword/low-cosine hits (bm25 exact words) alive.
SEM_FLOOR = 0.60
FACT_CAP = 6         # at most this many facts enter the recall block
EPISODE_CAP = 3      # ...and this many episodes

# a query whose every word is here retrieves NOTHING (no content words: it
# cannot be "about" any stored memory). Includes the small-talk and
# clock/weather interrogatives from the live incident.
_STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "so", "as", "of",
    "to", "in", "on", "at", "by", "for", "with", "from", "about", "into",
    "off", "out", "up", "down", "over", "under", "again", "once", "ever",
    "never", "always", "still", "just", "really", "very", "too", "also",
    "please", "thanks", "thank", "yeah", "yes", "no", "not", "now", "here",
    "there", "this", "that", "these", "those", "it", "its", "i", "me", "my",
    "mine", "we", "us", "our", "you", "your", "yours", "he", "him", "his",
    "she", "her", "hers", "they", "them", "their", "someone", "somebody",
    "any", "anyone", "some", "what", "whats", "when", "where", "which",
    "who", "whom", "whose", "why", "how", "is", "are", "am", "was", "were",
    "be", "been", "being", "do", "does", "did", "doing", "have", "has",
    "had", "having", "will", "would", "can", "could", "should", "shall",
    "may", "might", "must", "ok", "okay", "hi", "hello", "hey", "yo",
    "morning", "afternoon", "evening", "night", "good", "bad", "nice",
    "well", "fine", "sure", "hmm", "oh", "ah", "wow", "whoa", "please_",
    "time", "times", "date", "day", "today", "tonight", "yesterday",
    "tomorrow", "hour", "week", "month", "year", "asking", "asked", "ask",
    "tell", "say", "saying", "want", "wanna", "need", "gonna", "let",
    "like", "d like", "thing", "things", "stuff", "way", "much", "many",
    "lot", "kinda", "sorta", "rather", "actually", "exactly", "else",
})


def content_tokens(text: str) -> set[str]:
    """Lowercase word tokens of `text` minus the stop words. A result of a
    trailing digit run is also stripped ('kyoto21' -> 'kyoto')."""
    import re
    toks = set(re.findall(r"[a-z0-9]+", str(text or "").lower()))
    out = set()
    for t in toks:
        stem = re.sub(r"\d+$", "", t)
        if stem and stem not in _STOP_WORDS:
            out.add(stem)
    return out


def has_content(text: str) -> bool:
    return bool(content_tokens(text))


def hybrid_rank(query_vec, rows, fts_ids: set[int], now) -> list[dict]:
    """rows: [{id,text,embedding(list|None),created_at/updated_at,use_count}]
    Returns rows ranked by score desc, each with a `score` (0..~2) added
    (plus `sem` / `fts` — the raw relevance signals the LAT2 floor reads).
    `now` is a tz-aware datetime (injected for tests)."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    sem = {}
    if query_vec:
        vecs = [r["embedding"] for r in rows if r.get("embedding")]
        ids = [r["id"] for r in rows if r.get("embedding")]
        if vecs:
            try:
                from .embed import cosine_matrix
            except (ImportError, SystemError):  # standalone: `import embed`
                from embed import cosine_matrix  # type: ignore[no-redef]
            for i, s in zip(ids, cosine_matrix(query_vec, vecs)):
                sem[i] = max(0.0, s)
    out = []
    for r in rows:
        score = W_SEMANTIC * sem.get(r["id"], 0.0)
        fts = r["id"] in fts_ids
        if fts:
            score += W_FTS
        dt = _ep.parse_iso(r.get("updated_at") or r.get("created_at") or "")
        if dt is not None:
            age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
            score += W_RECENCY * (0.5 ** (age_days / RECENCY_HALF_DAYS))
        score += W_USE * min(USE_CAP, int(r.get("use_count") or 0))
        d = dict(r)
        d["score"] = score
        d["sem"] = sem.get(r["id"], 0.0)
        d["fts"] = fts
        out.append(d)
    out.sort(key=lambda r: (-r["score"], -r["id"]))
    return out


def build_recall_block(fact_lines: list[str], episode_lines: list[str],
                       budget_tokens: int) -> str:
    """Header + interleaved lines in the given (already-ranked) order,
    capped at the token budget; empty string when nothing fits."""
    used = _mem.est_tokens(RECALL_HEADER) + 1
    lines = []
    for line in list(fact_lines) + list(episode_lines):
        text = f"- {line}"
        cost = _mem.est_tokens(text) + 1
        if used + cost > budget_tokens:
            continue
        used += cost
        lines.append(text)
    if not lines:
        return ""
    return RECALL_HEADER + "\n" + "\n".join(lines)


def _ranked_facts(store, holder, query, scopes, now, exclude_ids):
    fts_ids = {f["id"] for f in store.search_facts(query, scopes=scopes, limit=20)}
    listed, _total = store.list_facts(scopes=scopes, limit=500)
    vectors = {r["id"]: _vec_of(r, holder.model if holder else "")
               for r in store.embedded_rows("facts", scopes=scopes, limit=500)}
    rows = []
    for f in listed:
        if f["id"] in exclude_ids:
            continue
        rows.append({"id": f["id"], "text": f["text"], "kind": "fact",
                     "embedding": vectors.get(f["id"]),
                     "created_at": f["created_at"],
                     "updated_at": f["updated_at"], "use_count": f["use_count"]})
    qv = holder.embed_one(query) if (holder and query) else None
    return hybrid_rank(qv, rows, fts_ids, now)


def _vec_of(row, model: str = "") -> list[float] | None:
    """Vector for a stored row, or None when unusable — including vectors
    written by a DIFFERENT embed model (they are not comparable with the
    current query vectors; the worker will re-embed them)."""
    if model and row.get("embed_model") != model:
        return None
    blob = row.get("embedding")
    if not blob:
        return None
    try:
        from .embed import unpack_vec
    except (ImportError, SystemError):  # standalone: `import embed`
        from embed import unpack_vec  # type: ignore[no-redef]
    vec = unpack_vec(blob)
    return vec or None


def _conversation_meta(store) -> dict:
    """{conversation_id: {kind,title,temporary}} — duck-typed: a store
    without conversations (old fakes) answers {} and nothing is labelled."""
    fn = getattr(store, "conversation_meta", None)
    try:
        return fn() if callable(fn) else {}
    except Exception:
        return {}


def _ranked_episodes(store, holder, query, persona_id, now,
                     conversation_id: str = ""):
    """Episodes of `persona_id` across ALL non-temporary conversations
    (docs/WEBCHAT.md "Memory"), minus the current conversation's OPEN
    episode (its messages are already in the window); an episode from
    another chat carries that chat's label in its line."""
    convs = _conversation_meta(store)
    fts_ids: set[int] = set()
    if store.episodes_fts_enabled:
        fts_ids = {e["id"] for e in store.search_episodes_fts(
            query, persona_id=persona_id, limit=20)}
    eps = store.list_episodes(persona_id=persona_id, limit=500)[0]
    vectors = {r["id"]: _vec_of(r, holder.model if holder else "")
               for r in store.embedded_rows("episodes", persona_id=persona_id,
                                            limit=500)}
    rows = []
    for e in eps:
        if not (e.get("title") or e.get("summary")):
            continue  # never summarised: nothing to recall
        ecid = str(e.get("conversation_id") or "")
        meta = convs.get(ecid)
        if meta and meta.get("temporary"):
            continue  # a temporary chat never feeds shared memory
        if conversation_id and ecid == conversation_id \
                and e.get("status") == "open":
            continue  # already in this turn's window (+ rolling summary)
        label = (_conv.recall_label(meta, ecid, conversation_id)
                 if conversation_id and ecid else "")
        rows.append({"id": e["id"], "text": _ep.episode_line(e, label=label),
                     "kind": "episode",
                     "embedding": vectors.get(e["id"]),
                     "created_at": e["started_at"],
                     "updated_at": e["updated_at"], "use_count": 0})
    qv = holder.embed_one(query) if (holder and query) else None
    return hybrid_rank(qv, rows, fts_ids, now)


def _passes_floor(r: dict, ctoks: set[str]) -> bool:
    """LAT2 relevance floor: enter the recall block only when the row is
    actually about the query — semantic cosine >= SEM_FLOOR, or a real FTS
    hit on a CONTENT word (the store FTS already matched the row; require
    one query content word to occur in the row text so a stray stopword
    match cannot smuggle an unrelated memory in)."""
    if r.get("sem", 0.0) >= SEM_FLOOR:
        return True
    if r.get("fts") and content_tokens(r.get("text") or "") & ctoks:
        return True
    return False


def gather_recall(store, holder, *, persona_id: str, query: str,
                  budget_tokens: int, pinned_ids: set[int],
                  now=None, conversation_id: str = ""
                  ) -> tuple[str, list[int], list[int]]:
    """Returns (recall_block_text, used_fact_ids, used_episode_ids).

    No-content-word queries ("what time is it", "hi", "thanks") retrieve
    NOTHING — nothing can be relevant to them. Otherwise rows pass the
    LAT2 floor (see _passes_floor) and at most FACT_CAP facts /
    EPISODE_CAP episodes compete for the budget."""
    ctoks = content_tokens(query)
    if not ctoks:
        return "", [], []
    scopes = ["user", f"persona:{persona_id}"]
    facts = [r for r in _ranked_facts(store, holder, query, scopes, now,
                                      pinned_ids)
             if _passes_floor(r, ctoks)][:FACT_CAP]
    eps = [r for r in _ranked_episodes(store, holder, query, persona_id, now,
                                       conversation_id=conversation_id)
           if _passes_floor(r, ctoks)][:EPISODE_CAP]
    # interleave: best fact, best episode, next fact, … (both kinds stay
    # competing for the budget on score, facts lead by one slot)
    merged = []
    i = j = 0
    while i < len(facts) or j < len(eps):
        if i < len(facts):
            merged.append(facts[i]); i += 1
        if j < len(eps):
            merged.append(eps[j]); j += 1
    fact_lines = [r["text"] for r in merged if r["kind"] == "fact"]
    ep_lines = [r["text"] for r in merged if r["kind"] == "episode"]
    fact_ids = [r["id"] for r in merged if r["kind"] == "fact"]
    ep_ids = [r["id"] for r in merged if r["kind"] == "episode"]
    block = build_recall_block(fact_lines, ep_lines, budget_tokens)
    if not block:
        return "", [], []
    # keep only ids whose line actually made it into the block
    kept = block
    fact_ids = [fid for fid, r in zip(fact_ids, fact_lines) if f"- {r}" in kept]
    ep_ids = [eid for eid, r in zip(ep_ids, ep_lines) if f"- {r}" in kept]
    return block, fact_ids, ep_ids


def pinned_prefix_block(store, persona_id: str, auto_remember: bool,
                        tools_offered: bool, budget_tokens: int = 600):
    """The stable prefix half of the memory prompt: pinned facts only +
    the memory instruction (pinned facts 'are already in the prefix' per
    docs/CONVERSATION_MEMORY.md — unpinned facts reach the turn through the
    recall block). Capped at `budget_tokens` (newest pinned facts are
    dropped first — pins the owner wants kept should stay few).
    Returns (block, pinned_facts_kept)."""
    scopes = ["user", f"persona:{persona_id}"]
    listed, _ = store.list_facts(scopes=scopes, limit=500)
    pinned = [f for f in listed if f["pinned"]]
    if not pinned:
        return "", []
    instr = _mem.memory_instruction(auto_remember, tools_offered)
    used = _mem.est_tokens(_mem.MEMORY_HEADER) + _mem.est_tokens(instr) + 2
    lines, kept = [], []
    for f in pinned:                      # oldest first: newest pins survive
        text = f"- {f['text']} (pinned)"
        cost = _mem.est_tokens(text) + 1
        if used + cost > budget_tokens and kept:
            break
        used += cost
        lines.append(text)
        kept.append(f)
    return (_mem.MEMORY_HEADER + "\n" + "\n".join(lines) + "\n" + instr,
            kept)


def build_turn_memory(store, holder, *, persona_id: str, text: str,
                      mem_cfg: dict, max_history: int, history: list[dict],
                      auto_remember: bool, tools_offered: bool,
                      include_recall: bool = True, now=None,
                      conversation_id: str = "", temporary: bool = False) -> dict:
    """The M2 request-builder integration.

    `history` is the store's recent_messages(persona, llm.max_history) list
    (id/role/content dicts, oldest -> newest) of `conversation_id` (default
    "" = the persona's Main chat, docs/WEBCHAT.md). Returns:
      prefix_extra    — text appended to the system prompt (pinned facts +
                        memory instruction); empty when memory is off
      window_messages — role/content messages to send as history: the open
                        episode's rolling summary (system role) when the
                        open conversation is longer than the window, then
                        the last `window` messages verbatim
      window_size     — the effective window size (min of the two caps)
      recall_block    — text for the message AFTER the history, right before
                        the newest user message ("" when nothing fits)
      used_fact_ids / used_episode_ids — for touch_facts / stats
    """
    out = {"prefix_extra": "", "window_messages":
           [{"role": m["role"], "content": m["content"]} for m in history],
           "window_size": len(history), "recall_block": "",
           "used_fact_ids": [], "used_episode_ids": []}
    if not mem_cfg.get("enabled"):
        return out
    if str(mem_cfg.get("embedder") or "").strip().lower() in ("none", "off"):
        holder = None  # owner turned embeddings off: keyword + recency only
    window = max(1, min(int(mem_cfg.get("recent_messages") or 16),
                        int(max_history or 40)))
    if temporary:
        # docs/WEBCHAT.md: a temporary chat has no episodes/rolling summary
        # (the worker skips it), so its window IS its context: twice the
        # normal window, still capped by llm.max_history
        window = max(1, min(2 * window, int(max_history or 40)))
    recent = history[-window:]
    out["window_size"] = len(recent)
    window_msgs = []
    # Coverage rule (docs/CONVERSATION_MEMORY.md): the rolling summary +
    # spill + window always cover the open conversation. Everything here is
    # independent of the user's query, so the cached prefix only moves when
    # messages actually arrive — never because recall picked other lines.
    if mem_cfg.get("summaries", True) and recent:
        ep = (store.open_episode(persona_id, conversation_id=conversation_id)
              if conversation_id else store.open_episode(persona_id))
        if ep:
            start = int(ep.get("start_msg_id") or 0)
            covered = int(ep.get("rolling_through_msg_id") or 0)
            summary = str(ep.get("summary") or "").strip()
            if summary and covered >= start:
                window_msgs.append({"role": "system", "content":
                                    "Earlier in this conversation:\n" + summary})
            # messages that fell out of the window but are not covered by
            # the rolling summary yet ride along verbatim (bounded by the
            # rolling debounce); ids inside the fetched history only
            spill = [m for m in history[:-len(recent)]
                     if start <= m["id"] < recent[0]["id"] and m["id"] > covered]
            window_msgs += [{"role": m["role"], "content": m["content"]}
                            for m in spill]
    window_msgs += [{"role": m["role"], "content": m["content"]} for m in recent]
    out["window_messages"] = window_msgs
    prefix, pinned = pinned_prefix_block(store, persona_id, auto_remember,
                                         tools_offered)
    out["prefix_extra"] = prefix
    if not include_recall:       # prewarm: window only, no query retrieval
        return out
    block, fact_ids, ep_ids = gather_recall(
        store, holder, persona_id=persona_id, query=text,
        budget_tokens=int(mem_cfg.get("recall_budget_tokens") or 1500),
        pinned_ids={f["id"] for f in pinned}, now=now,
        conversation_id=conversation_id or f"main-{persona_id}")
    out["recall_block"] = block
    out["used_fact_ids"] = fact_ids
    out["used_episode_ids"] = ep_ids
    return out
