# Context budget: tool loading, schemas, outputs, sub-loops (rounds CB1 + CB2)

Status: **CB1 + CB2 implemented and deployed (2026-12-02).** Measured prewarm ("hello", desktop): 4900 -> 3931 real prompt tokens, cold ttft 2.04 s -> 1.34 s.

Goal: the smallest byte-stable initial prompt for every turn, and tool turns that do not
bloat the context, without changing what Riko can do. The hub stays model-agnostic
(`model: "auto"`, docs/MODEL_AUTO.md); nothing here picks or loads a model.

## Baseline (measured 2026-12-02, live hub, `GET /api/prompt/breakdown?source=desktop&text=hello`)

| block | chars | est tokens |
|---|---|---|
| stable prefix (persona 2992, appearance 949, tools_rules 890, mcp_prompts 537, emotes 304, location 130) | 5812 | 1453 |
| tools: 14 (hub:core 8 = 4623 chars, HA meta 5 = 3937, client music 1 = 748) | 9308 | 2327 |
| M2 window (16 msgs) | 2392 | 598 |
| **total** | | **~4378** |

Tool results are capped at `tools.max_result_chars` = 12000 chars (`hub/toolloop.py _truncate`).
Stored history already keeps only the final user/assistant text (no tool_call/tool messages):
that part of "cull stale tool messages" is DONE and must stay that way (pin it with a test).

Persona text, appearance and the owner's own words are NOT trimmed by these rounds.

## Invariants (both rounds)
- Prefix layout rules of docs/API.md "Prompt cache layout" and skill notes hold: messages[0] stable,
  tools array = deterministic always-set first, gated packs appended at the END, client tools last.
- **Never mutate a message already sent within a turn.** Radiance reuses the previous step's
  prefix inside the tool loop; editing an earlier tool result kills the cache for every later step.
  Compaction happens ONCE, when a result is inserted.
- Gated-out tools stay registered (a hallucinated call still gets "not offered this turn").
- Every saving is reported as measured numbers: `GET /api/prompt/breakdown` before/after in the
  report, plus a test that pins an upper bound on the always-set chars.

## CB1 — tool definitions + dynamic tool loading (owner of `hub/tool_gate.py`, `hub/tools/registry.py`,
`hub/ha_meta.py`, `hub/tools/{timers,weather,memory_tools,spotify_tools,tidal_tools,reading_tools,animation_tools}.py`)

1. **Trim descriptions** of every hub tool and the 5 HA meta-tools: one short imperative line
   ("Find customer by email" style), parameter descriptions only where the name is not
   self-explanatory, no prose examples. Keep information the model NEEDS to act right (e.g. the
   create_animation measured pose cookbook stays, but only inside the gated animation group; enum
   values stay). Target: always-set tool chars ≤ 55% of baseline (≤ ~5100 chars for the 13 hub+HA tools).
2. **Drop rarely-used optional params** from schemas and hardcode the default in the executor
   (e.g. `max_results`, sort/timeout-style flags). The executor still accepts the param if sent.
   List each dropped param + its default in this doc's "CB1 notes" section.
3. **`find_tools(query)` meta-tool** in hub core: searches gated-out hub groups / MCP packs (not
   client tools of other devices) by keyword + the hub's existing CPU embedder (`hub/embed.py`) and
   returns up to 3 matches as compact TypeScript-style signatures
   (`spotify_play(query: string, kind?: "track"|"album"|"playlist"|"artist")` + one-line description).
   Matched tools become offered for the REST OF THIS TURN by APPENDING them to the end of the tools
   array (never reordering), via one narrow, commented hook in `hub/toolloop.py` (the tool result
   carries `_offer_tools: [names]`). They also count as a keyword hit for stickiness.
4. **Semantic gating:** besides keywords, offer a gated group when the user text's embedding is
   ≥ a calibrated floor to the group's description (same floor-calibration method as recall,
   docs/CONVERSATION_MEMORY.md). Keep `tests/test_hub_tool_gating.py`'s regression phrase table
   green and extend it (time/weather/lamp/timer → no server packs; "play some music" → music group).
5. Trim `tools_rules` + `mcp_prompts` stable text where it repeats what schemas already say.

## CB2 — tool outputs + sub-loops (owner of `hub/toolloop.py` (except CB1's single hook),
`hub/tools/web.py`, new `hub/tool_output.py`, new `hub/subloop.py`)

1. **Per-tool shapers** (`hub/tool_output.py`): before a result enters the conversation, keep only
   the fields the model needs (web_search: title/url/snippet ≤ 200 chars each; fetch_page:
   readable text only; MCP/HA: drop ids, timestamps, schema echoes, nulls/empties). Unknown tools get
   the generic compactor: drop null/empty fields, collapse whitespace, compact JSON separators.
2. **Hard cap** default `tools.max_result_chars` → 2000 (setting still overrides), and the note
   becomes `[Output truncated at N chars. Call again with a narrower query for specific parts.]`.
   fetch_page gets its own cap setting (default 4000) because reading pages is its job.
3. **Insert-time compaction only** (see invariants). Additionally, when the in-turn message list
   exceeds a budget (`tools.turn_budget_chars`, default 24000), the NEXT inserted result is
   shortened harder instead of editing earlier ones.
4. **Research sub-loop** (`hub/subloop.py`): a `research(task)` hub tool (in the web group) runs
   web_search/fetch_page in a FRESH message list (task + a short system line, no persona/history),
   same model setting as the turn (agnostic), its own step/time budget, and returns only a ≤ 1500-char
   summary with source URLs to the main loop. The main loop never sees the raw pages. Its spec is
   exported from `hub/subloop.py` and wired by ONE commented line in the web group of
   `hub/tools/registry.py` (CB1 trims the other web specs' text there but does not restructure that
   block). Homelab
   multi-step reads may use the same helper later (backlog).
5. **Pin history culling:** a test that a turn with tool calls stores only user + final assistant
   text (no tool_call/tool messages, no raw results) and that the next turn's prompt contains none.

## Measuring (reviewer, after merge + deploy)
Fire `POST /api/chat/prewarm {persona, source:"desktop"}` and read radiance's `prompt=` for it, before
and after; one live web-search turn's step prompts from radiance's log. Report measured numbers only.

## CB1 notes / CB2 notes
(children append their dropped-param list, caps and calibrated floors here)

### CB1 notes (branch `hub/cb1`)

**Char counts** (in-process `/api/prompt/breakdown` computation, e2e hub with
the 21 raw HA tools in meta mode, spotify configured; `tests/test_hub_tool_budget.py`
pins the <= 5100 budget):

| block | before | after |
|---|---|---|
| always-set tool specs (13) | 8560 | **5011** (incl. new `find_tools` 404; the original 13's remaining always-set share = 3389, −60%) |
| `tools_rules` stable text | 890 | 867 (after +95 find_tools nudge line; ~120 prose trimmed, test-pinned rule literals kept verbatim) |
| `mcp_prompts` (HA meta+speech hints) | 537 | 487 |
| stable prefix total (persona+emotes+rules+prompts) | 1936 | 1863 |

The HA admin trio (`ha_history` 390 + `ha_logs` 313 + `ha_admin` 915 = 1618)
left the always-set array: gated as virtual pack `hub:ha_admin` behind
explicit admin vocab (never names-harvested tokens), reachable meanwhile via
`find_tools`.

**Dropped advertised params** (executors still accept them; default in parens):
`web_search.max_results` (hub hardcodes 5), `recall.limit` (5),
`remember.pinned` (false), `ha_state.area`/`ha_state.domain` (no filter — the
compact full live state names everything), `ha_control.device_class`/
`ha_control.floor` (unused target filters), `ha_history.end_time` (now) /
`ha_history.period` (backend default window), `ha_logs.logger` (core log) /
`ha_logs.contains` (none) / `ha_logs.limit` (backend default),
`ha_admin.domain`/`ha_admin.status` (unfiltered integration search),
`spotify_playlists.query` (full list).

**Semantic gate** (`SEM_GATE_FLOOR = 0.60`, real `BAAI/bge-small-en-v1.5`,
raw cosine vs per-pack anchor prose; a STRICT unique winner over the floor
opens, this-turn-only, never for prewarm/breakdown):
semantic-only relevant pairs 0.621–0.742 (jazz 0.639, spin 0.666, vpn→opnsense
0.600, hypervisor→proxmox 0.696, plex→proxmox 0.652); regression phrases stay
closed — max scores: time 0.553, weather 0.540, timer 0.501, lamp 0.495.
Accepted over-offer: "what am i reading" cross-scores web 0.710 (> reading
0.659) and also opens the small web group; over-offering one small group is
cheap. The strict-winner rule also makes a flat/degenerate embedder (all
cosines equal) open nothing — keeps the prewarm byte-identity invariant.

### CB2 notes (shipped on hub/cb2)

- Caps (settings still override): `tools.max_result_chars` default
  **2000** (was 12000), new `tools.fetch_page_max_chars` default **4000**
  (bounds 500–100000) and `tools.turn_budget_chars` default **24000**
  (bounds 2000–400000). Truncation note (exact):
  `[Output truncated at N chars. Call again with a narrower query for specific parts.]`
- Shapers live in `hub/tool_output.py` (`shape()`/`body()`); web.py needed no
  change (its payloads were already clean — the shaper caps snippets ≤ 200,
  keeps fetch_page readable text only, and drops ids/timestamps/schema
  echoes for `source: "mcp"`; `entity_id` deliberately stays, it is the
  handle the next HA call needs). Error results skip the shapers.
- Insert-time-only compaction: `execute_call` hands `_prefix`/`_body` to
  `_insert_results()`, the single insertion point (CB1's `_offer_tools` hook
  runs on the results right before that call). While the in-turn list
  exceeds the budget, the NEXT inserted result rides `max(500, cap // 4)`;
  messages already in the list are never edited (test pins every step's
  list as a strict byte-identical extension of the previous step's).
- `research(task)` (`hub/subloop.py`, spec wired by ONE commented line in
  the web group of `hub/tools/registry.py`): fresh message list (short
  system line + task, no persona/history), the turn's llm_settings, own
  budget 4 steps / 45 s capped by the parent deadline, returns
  `{summary ≤ 1500 chars, sources}`. Sub-calls ride `execute_call` (same
  permissions, tool log, events) but not the turn's `tools_used` chip.
  `run_turn` now publishes `brain`/`llm_settings`/`tools_cfg`/`permissions`
  on the turn ctx for it.
- Gate follow-up (resolved at CB-integration): `research` rides the gated
  web group — added to `HUB_TOOL_GROUPS["web"]` in `hub/tool_gate.py` —
  so it is offered only on web-keyword turns, not every turn, and stays
  findable via `find_tools` meanwhile (the discovery meta reads the same
  spec strings). It no longer rides `core_rest`.
