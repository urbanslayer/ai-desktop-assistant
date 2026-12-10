# Runaway reply guard (round RG1)

Status: RG1 merged and deployed to eve; live trip verified (loop prompt stopped at 617 chars, server aborted generation).

## Why

An owner turn in the Main web chat ("How are you doing this morning?") produced a degenerate
reply: gibberish that kept looping. The model kept streaming at ~124 tok/s with a budget of
`max_tokens=123107` (hub setting `llm.max_tokens` was 165000, clamped by the server). It ran
for 164 s and 20,001 generated tokens (0 reasoning tokens) until the reviewer restarted the hub
container, which closed the stream (radiance logged `finish=abort`). Nothing was stored, because
the turn never finished. While it ran, the hub refused prewarms (`chat-in-flight`), so the
persona was blocked for the whole time.

Nothing in the hub notices a reply that has gone off the rails. The only limits are
`max_tokens`, which the owner may set high on purpose for long answers, and the web chat's
Stop button. If a reply ends with `finish=length`, `brain._run` retries ONCE with **double**
the budget (capped at `_MAX_TOKENS_RETRY_CAP`), so a degenerate reply that hits the cap gets a
second, longer run.

## Owner decisions

- The guard is hub-side and covers every caller of `brain._attempt`: web chat, `/api/chat`,
  desktop, Show, timers, touch. It is on by default.
- When the guard trips, the hub stops the generation right away. Closing the stream stops the
  server generating for nobody. The degenerate text is never stored as her reply, and the hub
  says plainly that it stopped.

## Behaviour

### R1. Detectors (pure, new module `hub/runaway.py`)
A `RunawayGuard` object is fed every streamed delta (`content` and `reasoning_content`, counted
separately). Each feed is O(1) amortised; the check runs over a rolling window. It trips with a
reason when one of these holds:

1. **Loop:** the recent content window (default the last 2000 chars, and only once at least
   600 chars are in it) is highly repetitive. Two tests, either one trips:
   - zlib compression ratio ≥ `loop_ratio` (default 4.0);
   - a substring of 8 to 200 chars repeated back to back ≥ `loop_repeats` (default 6) times
     at the tail.

   Normal prose, markdown lists, tables and code must NOT trip it. Tests use real stored
   replies, including a long list-heavy reply and a code block with repeated lines.
2. **Content ceiling:** visible content exceeds `max_reply_chars` (default 24000, about 6k
   tokens). This is independent of `llm.max_tokens`.
3. **Reasoning ceiling:** hidden reasoning exceeds `max_reasoning_chars` (default 60000).
4. **Wall time:** one attempt streams longer than `max_attempt_seconds` (default 240) after its
   first chunk.

The pure module has no I/O and no settings reads: the thresholds go into the constructor.

### R2. Hook into `brain._attempt` (one narrow, commented hook)
- Build a guard per attempt from settings; feed it in the chunk loop beside the existing
  `stream.cancelled` check.
- On trip: `close()` the stream (as the cancel path does), log
  `[hub-brain] runaway guard tripped: <reason> after <n> chars / <s> s (model=<m>)`, and raise
  a new `RunawayReply(reason)`.
- The non-stream fallback path checks the final text with the same detectors (loop and content
  ceiling) and raises the same error.
- `_run` must NOT do the length-doubling retry, the "looks cut off" retry, or any other retry
  after a `RunawayReply`. It also skips the doubling retry when the `finish=length` text itself
  fails the loop detector.

### R3. What the owner sees
- The turn ends with a short, plain, persona-neutral reply (hub constant, never the model's
  text), e.g. "Sorry, my reply went off the rails, so I stopped it. Could you ask me again?"
- It is stored like a normal assistant row, with `meta.runaway = {reason, chars, seconds,
  model}`, so the owner can see and delete it in History. Spoken clients speak only that line.
- Web chat (SSE): the partial degenerate deltas the page already showed are replaced by the
  final message. Reuse whatever final/replace event the stream already has; if there is none,
  add one documented in `docs/API.md`. After a trip the page must show only the notice, not
  20k chars of gibberish.
- The hub's chat-in-flight state clears, so prewarms and the next turn work at once.

### R4. Settings
`llm.runaway_guard = {enabled, loop_ratio, loop_repeats, max_reply_chars, max_reasoning_chars,
max_attempt_seconds}` with the defaults above. Settings save validates them (bounds, ints and
floats). They appear on the hub web page's LLM settings card as an "advanced" group: blank means
default, and only changed fields are sent. `docs/API.md` and `docs/CONFIG.md` (if it lists llm
keys) are updated.

## Review decisions (reviewer)
- No sentence-repetition exemption. A first pass exempted a tail of N identical complete sentences
  so that a synthetic test fixture (one sentence repeated 72 times) would pass. N identical
  sentences is the loop shape itself, so it must trip. The fixture is changed to varied filler
  instead, and the default thresholds stay as they are.
- Streamed tool-call argument text counts toward `max_reply_chars`. The loop detector does not
  run on it, because JSON arguments are legitimately repetitive.
- The zlib ratio alone false-trips on structured replies. Over a 4000-char window, a 7-day hourly
  forecast list scores 9.5 and a 400-row price table 6.1, while real loops score 23-28. The loop
  test is therefore tail RECURRENCE: the last 100 chars occur `loop_repeats` times in an 8000-char
  window. Real text scores 1-3 on it and loops 10-46. The back-to-back tail repeat stays, the ratio
  is only a backstop with the default `loop_ratio` raised to 16, and the loop checks run at most
  once per 200 new chars.
- `docs/CONFIG.md` lists no llm keys, so `docs/API.md` carries the settings documentation.

## Tests (hub side)
- Pure module: loop text trips by ratio and by tail repeat; real long replies, a markdown list,
  a table and a fenced code block with repeated lines do not trip; ceilings and wall time (fake
  clock) trip with the right reason.
- `_attempt` with a fake streaming client: a looping stream is closed early (`close()` called,
  far fewer chunks consumed than offered), `RunawayReply` is raised, and `_run` makes no second
  model call.
- Full turn through the real app (TestClient, `/api/chat` and the web-chat SSE route): the
  stored assistant row is the notice with `meta.runaway`, the degenerate text is not stored
  anywhere, the next turn and a prewarm run, and SSE ends with the notice.
- A `finish=length` reply that is degenerate does not trigger the doubling retry; a normal
  `finish=length` reply still does (existing behaviour kept).
- Settings validation and round-trip; page-route test still green.

## Ownership
Hub side only: `hub/runaway.py` (new), `hub/brain.py` (hook + retry rule), the reply-path code in
`hub/server.py` that stores the turn / ends SSE (narrow change), `hub/webchat/**` (only if the
replace event needs page handling), `hub/static/index.html` (settings fields), `docs/API.md`,
`docs/CONFIG.md`, `tests/test_hub_runaway*.py`. The reviewer deploys.
