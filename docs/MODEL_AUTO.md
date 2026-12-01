# `model: "auto"` follows the loaded model (round MA1)

Status: implemented (round MA1) — hub/brain.py resolution, prewarm skip in
hub/server.py, memory-worker deferral in hub/memory_worker.py; covered by
tests/test_hub_model_auto.py.

## Why

The hub's LLM setting `model: "auto"` resolved to **the first id in `/v1/models`** and cached it until
the LLM settings changed. Against a multi-model radiance fleet that list is in config-file order,
not "what is loaded", so every turn — and every prewarm the Show fires on presence, wake word,
push-to-talk or speech start — asked for the first model by name and made the fleet swap it back in,
evicting whatever model the owner had loaded on purpose (measured: prewarms of 17–71 s instead of
~0.3 s, and the owner's other model kicked off the cards by someone walking past the Show).

## Owner decisions

- The hub is **model-agnostic** under `auto`: it uses whatever chat model is already loaded and never
  causes a model switch by itself. The owner switches models deliberately (another client, the
  radiance admin API, or an explicit hub model setting).
- An **explicit** model in the hub settings is the owner "asking for it": unchanged behaviour (that
  model is always requested, loads included).

## Behaviour

Resolution of `auto` (all callers: `chat`, `chat_tools`, `plain`, `prewarm`, `test`):

1. `GET /v1/models` (cached for a short TTL, default 5 s, so a switch is followed within seconds
   without a models call per request; `invalidate()` on settings change still clears it).
2. Consider only chat-capable entries: `capabilities.chat` is true, or the entry has no
   `capabilities` at all (plain OpenAI-compatible servers).
3. If the entries carry a `state` field (radiance fleet):
   - **resident models exist** → if the model the hub last used is resident, keep it (sticky);
     otherwise the first resident one in list order;
   - **none resident** (everything parked/cold):
     - a **real turn** (`chat`, `chat_tools`) uses the model the hub last used if it is still listed,
       else the first `parked` one, else the first listed — a turn needs an answer, so this one may
       load a model;
     - **`prewarm` and background work (`plain`: memory worker summaries/reflection)** do NOT load
       anything: they raise a dedicated `NoResidentModel` error. Prewarm logs
       `[prewarm] persona=<p> reason=<r> skipped: no resident model` and returns (the 202 contract
       of `POST /api/chat/prewarm` is unchanged). The memory worker treats it as "try again later":
       the job stays queued/unconsumed, is not marked failed, and no error spam (one log line per
       deferral at most every few minutes).
4. If the entries carry **no** `state` field (vLLM, llama.cpp, OpenRouter…): first chat-capable id,
   as before (sticky to the last used id while it is still listed).
5. An empty list still raises the existing "lists no models; set the model in the hub settings" error.

`cached_model()` (shown as `llm_model` in hub status) keeps returning the last resolved id without
network access. `test()` (`POST /api/settings/test`) resolves with the turn rules and reports that id.

## Non-goals

- No hub UI change in this round (the settings page already shows the resolved model).
- No change to radiance config or fleet order.
- No change to the Android app; its prewarm pokes stay as they are.

## Tests (hub)

Fake `/v1/models` payloads: radiance-style with `state` + `capabilities`, plain OpenAI-style without.
Cover: resident model chosen over list-first; sticky last-used while resident; switch followed after
the TTL; none-resident → turn picks last-used/parked/first, prewarm raises `NoResidentModel` and the
server logs the skip line and returns 202 without calling completions; memory worker defers without
marking the job failed; embedding-only / non-chat entries skipped; plain server unchanged; explicit
model unchanged (no models call needed); `invalidate()` clears the TTL cache.
