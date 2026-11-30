# Round M2: conversation memory (short window + episodes + semantic recall)

Owner decision 2026-11-30. Problem: every chat turn sent ~30k prompt tokens (`llm.max_history` 200
raw messages + 118 tool schemas). On a cold LLM prompt cache that is 40–50 s before her first word.
She must still remember conversations and facts. Everything stays self-hosted (hub on eve, SQLite,
CPU embeddings). Evaluated and rejected as the core: Hillock (document fact QA with a refusal gate,
no episodic memory), mem0 (LLM extraction on every message), Letta (replaces the hub's agent loop),
Graphiti/Zep (needs a graph DB).

## What she sees per turn

1. Stable prefix (cache-friendly, unchanged turn to turn): persona system prompt, memory instruction,
   tool schemas, pinned facts.
2. The **recent window**: the last `memory.recent_messages` messages (default **16**) of the current
   persona's thread, verbatim, plus — when the open conversation is longer than the window — the
   open episode's **rolling summary** of its earlier part, placed before the window.
3. The **recall block** ("What you remember", budget `memory.recall_budget_tokens`, default **1500**),
   placed AFTER the history and right before the newest user message, so the prefix (1)+(2) stays
   byte-identical between consecutive turns and the LLM's prompt cache keeps it: top facts and
   episode summaries by hybrid score for the newest user message (semantic cosine + FTS5 keyword +
   small recency and use bonus; pinned facts are already in the prefix). Each entry is one line;
   episodes carry their date ("2026-11-28 evening: talked about TIDAL setup; he registered the redirect
   URI…"). **LAT2 relevance floor** (`hub/recall.py`): the budget is a MAX, not a target — a query
   with no content words ("what time is it", "hi") retrieves NOTHING; a row enters only on
   semantic cosine ≥ `SEM_FLOOR` (0.60, calibrated on the real bge-small-en-v1.5 with raw queries:
   relevant pairs 0.583–0.776, irrelevant ≤ 0.599) or an FTS hit on a content word that also
   appears in the row; at most 6 facts + 3 episodes compete for the budget. The live incident this
   fixes: "What time is it?" once carried 91 fact ids / ~1,444 tokens of irrelevant memory.
4. Volatile context (time, presence, device) stays after the history as today.

The full transcript is never deleted; it just isn't resent. `recall(query)` (existing tool) searches
facts AND episodes semantically. New tool `recall_conversation(query, when?)` returns the matching
episode summaries plus up to 6 verbatim messages around the best hit, for "what exactly did I say
about…" questions.

## Episodes

- An **episode** = a run of one persona thread's messages with no gap > `memory.episode_gap_minutes`
  (default 30). Table `episodes(id, persona_id, start_msg_id, end_msg_id, started_at, ended_at,
  title, summary, embedding BLOB, model, created_at, updated_at)`; FTS5 on title+summary.
- **Closing:** a background worker in the hub notices an episode is closed (gap passed) and summarises
  it with the hub's own LLM (same base_url/model, low reasoning effort, `max_tokens` ~400): a short
  title + 2–6 sentence summary in third person about the user and her, keeping names, decisions,
  dates, promises and open threads; never secrets (keys, passwords). Long episodes are summarised in
  chunks then merged.
- **Rolling summary:** while an episode is open and longer than the window, the part that fell out of
  the window is summarised (debounced: at most once per 8 new messages) into `episodes.summary` of the
  open episode; the window + rolling summary always cover the whole open conversation.
- **Fact extraction (reflect):** after closing an episode the same worker asks the LLM for lasting
  facts about the user (JSON list, ≤ 5) and stores them through the existing `remember` path (dedup,
  scope `user`, source = episode). Owner-visible in the web Memory tab as before ("from conversation
  on …").
- **Backfill:** on first start the worker segments the existing history into episodes and summarises
  them oldest-first, throttled (one LLM call at a time, pause while a real chat turn is in flight,
  nice to the shared LLM: ≥ 2 s between calls). Progress in `GET /api/memory/status`.
- Worker calls never run during a user turn and never block one; failures retry with backoff and are
  logged once.

## Embeddings

- CPU, in the hub container: `fastembed` (Apache-2.0) with `BAAI/bge-small-en-v1.5` (MIT, 384-d,
  ONNX). The model is downloaded at image build time (baked into the image, no runtime download).
- Vectors stored as float32 BLOBs on `facts` and `episodes`; search is brute-force numpy cosine
  (thousands of rows — microseconds; no vector DB). Re-embed when text changes or the model id
  changes (column `embed_model`).
- If the embedder is unavailable the hub falls back to FTS5 + recency (today's behaviour) and says so
  in `/api/memory/status`.

## Settings (`memory.*`, blank = default, web Settings → Memory)

`recent_messages` 16 · `recall_budget_tokens` 1500 · `episode_gap_minutes` 30 · `summaries` on ·
`reflect` on · `embedder` `bge-small-en-v1.5` · existing `enabled`, `auto_remember`. `llm.max_history`
stays as a hard upper cap (the window uses min(recent_messages, max_history)).

## API

- `GET /api/memory/status` → `{embedder: {model, ready}, episodes: {total, summarised, pending},
  backfill: {running, done, total}, last_error}`.
- `GET /api/memory/episodes?persona=&q=&limit=&offset=` (q = semantic+FTS), `GET/PUT/DELETE
  /api/memory/episodes/{id}` (owner can correct or delete a summary), `POST
  /api/memory/episodes/{id}/resummarise`.
- `GET /api/chat/debug-prompt?persona=&text=` (admin) → the exact messages + tools the next turn would
  send, with a token estimate per part (for the owner and for tests).
- Web Memory tab: an "Episodes" list (date, title, summary, edit/delete) next to Facts.

## Acceptance

- Unit tests with a fake LLM + fake embedder: window size, rolling summary coverage (no message lost
  between summary and window), prefix byte-identity across two consecutive turns, recall block after
  history, episode segmentation by gap, backfill throttling and pause during turns, reflect dedup,
  embedder fallback, status/episodes routes, settings defaults.
- Live, after deploy: `debug-prompt` for a short message shows ≤ ~8k tokens total (report the parts);
  backfill completes over the real history (report counts and time; it must not disturb live turns);
  radiance log shows the first-call prompt size for a real turn (owner's live test).

## Implementation notes (as merged, hub/m2)

Deviations from the contract above, all deliberate:

- **Recall placement merged with the lat1 cache layout** (docs/API.md
  "Prompt cache layout", merged at 356de50): the recall block is the LAST
  section of the single post-history VOLATILE system message (body/presence,
  hints, clock, recall), not a separate message of its own. Still after the
  history, still right before the newest user message, still outside the
  cached prefix; pinned facts + memory instruction ride the stable prefix,
  and `POST /api/chat/prewarm` + `GET /api/prompt/breakdown` lead with the
  SAME window + pinned prefix byte-for-byte (test_prewarm_uses_the_memory_window).
- `POST /api/chat/debug-prompt` (body `{text, persona?}`) instead of
  `GET /api/chat/debug-prompt?…`: it adds the real window/recall parts, the
  per-section token estimate and the full `messages` list on top of the
  lat1 `GET /api/prompt/breakdown` (which owns the stable-prefix/tools
  per-block view). It approximates the non-memory parts of the system
  prefix (persona prompt + pinned block only).
- Episodes routes are READ-ONLY this round: `GET /api/memory/episodes`
  (persona/limit/offset paging; no `q` search param — retrieval lives in
  the recall path) and `GET /api/memory/episodes/{id}`. `PUT/DELETE
  /api/memory/episodes/{id}`, `/resummarise`, the `recall_conversation`
  tool and the web episode EDIT are deferred (web tab shows the list +
  status line); schema/worker already support re-summarising (an episode
  with both `title` and `summary` cleared re-queues itself).
- Worker LLM calls pause by SKIPPING the tick while a chat turn is in
  flight (retry next tick) rather than blocking inside it — same effect
  (never during a turn, never blocks one), simpler shutdown. Thread is
  per-app and only started by the real hub (`worker_start`); tests drive
  `tick()` directly.
- `memory.status` adds `worker.running` and `embedder.enabled` to the
  contracted shape; the embedder error text appears only when set.
- Schema `user_version` 13 (episodes table + FTS5, `facts.embedding/
  embed_model/source/source_message_id`, `episodes.*`), migrated in place.
