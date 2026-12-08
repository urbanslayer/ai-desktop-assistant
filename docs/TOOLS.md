# Plan: tools, internet access and calling other models

Status: **plan approved, not started.** Section C (other models) is **plan only, do not implement** (owner's instruction).
Owner decisions (2026-11-03): drive the owner's **real Firefox** with their logins, asking before anything that sends/buys/posts/deletes; search via the owner's SearXNG.

## Facts checked

- The current LLM (`qwen4exp` on 192.0.2.51:8000, vLLM) **already does OpenAI-style tool calling**: given a
  `web_search` tool and asked about the weather, it returned a proper `tool_calls` entry with a query.
- The owner's **SearXNG** on Nemu (192.0.2.101:8989) answers `format=json` searches: a free, private
  search backend that's already running.
- Maintained building blocks: MCP Python SDK (`modelcontextprotocol/python-sdk`), Microsoft
  `playwright-mcp` (browser automation over MCP), `ChromeDevTools/chrome-devtools-mcp` (drives a real Chrome).
  All of them were active this week.

## A. Where tools run: hub tools vs. client tools

The hub is the brain, so the **tool loop runs in the hub**. Every client (desktop, web, Android later)
gets the same assistant. Tools come in two kinds:

| kind | runs on | examples |
|---|---|---|
| **hub tools** | the hub box (eve) | `web_search` (SearXNG), `fetch_page` (download + readable text), `get_time`, `calculator`, `remember/recall` (long-term notes), any **MCP server** configured on the hub |
| **client tools** | the device you're using (your PC) | `open_url` (opens in your normal browser via `xdg-open` / the desktop portal), `browser.*` (drive your browser, see B), `clipboard_read/write`, `notify`, later `open_app`, `read_file` from allowed folders |

**How client tools reach your PC:** the desktop app keeps a long-poll (or WebSocket) channel open to the hub and
**registers its capabilities** (the list of client tools it offers, with JSON schemas). When the model calls one,
the hub sends a `tool_request` down that channel, the app runs it (asking you first when the policy says so) and
posts the result back. The loop then continues. If no client with that tool is online, the tool reports
"not available right now". The Android app can later register its own tools (open a link on the phone, share,
set an alarm) the same way.

**The loop:** model → tool calls (run in parallel where safe) → results → model, at most N steps
(default 8) and T seconds (default 90). Progress events go out on the state channel ("searching the web for …",
"reading 3 pages") so the avatar plays its `think` animation and can say a short "let me look that up" line.
The final spoken answer is kept short, and the full text and links show in the bubble, the web page and the
history.

**Settings (web page):** tools on/off, the list of tools with per-tool on/off, **permission per tool**
(`always`, `ask me`, `never`), allowed folders, max steps/time, the SearXNG URL, the MCP servers list (command or
URL plus env), plus a **tool log** showing every call, its arguments, result size and who approved it.

## B. "Use my browser" — options

1. **Open links only** (`open_url`): opens in your default browser. Safe, simple, no setup.
2. **Drive your real browser** (recommended for "act as a full assistant"): the desktop app starts or attaches to
   **your Chrome/Chromium/Brave with remote debugging** on localhost and uses **chrome-devtools-mcp** (or
   Playwright over CDP) as a client tool: open tab, read page, click, type, fill forms, screenshot for
   the model.
   - **Upside:** it uses your logins.
   - **Downside:** it can do anything you can, so risky actions need your approval.
   - **Firefox:** only partial support (WebDriver BiDi). A dedicated Chromium profile is the dependable option.
3. **Separate assistant browser:** Playwright with its own profile (on your PC, or headless on eve). It's isolated
   from your logins, so it's safer but can't use your accounts.

**Safety rules (all options):**
- Web page text and tool results go into the model marked as untrusted data. They can't change her instructions
  or permissions (prompt-injection defence).
- Anything that sends, buys, posts, deletes, logs in or submits a form needs your OK by default (tray
  notification or the web page, with a spoken "can I…?").
- Domain allow/deny lists.
- Keys and passwords never pass through the model. Logins happen in the browser with your own sessions.
- Everything is logged on the hub.

### B1. Firefox specifics (decided: real Firefox)

Firefox dropped CDP, Playwright can't attach to a normal Firefox, and no mature Firefox MCP server exists (checked: the
top hits have about 30 stars and are experimental). So:

- **Recommended: a small "Riko Helper" Firefox extension** (WebExtension, kept in `browser-ext/`).
  - It runs inside your everyday Firefox and profile, with no special start flags.
  - It connects to the desktop app on `127.0.0.1` (a local WebSocket with a per-install token; native messaging is
    the fallback).
  - Capabilities:
    - tabs: list, open, switch, close
    - read page: readable text plus a numbered list of links/buttons/inputs (a compact accessibility snapshot)
    - click / type / select by snapshot number
    - scroll, back/forward
    - `captureVisibleTab` screenshots
  - Approval prompts appear in the page itself (a small Riko banner) and in the tray.
  - Per-site permissions use Firefox's own optional host permissions, and there's a kill switch in the toolbar.
  - Release Firefox only installs signed extensions. It's signed once as **unlisted on AMO** (free, needs your
    Mozilla account and `web-ext sign`). It never appears in the store and you install the `.xpi` yourself.
- Fallback: Marionette (`firefox --marionette` plus geckodriver `--connect-existing`). Less code, but Firefox
  then shows its remote-control striped address bar, and it's an all-or-nothing control port, so it's not the default.

## C. Letting her call other models (plan only — do not implement)

> 2026-12-08: one narrow use is released: a cloud model as the **tool-building orchestrator** only
> (docs/TOOL_FORGE.md). Chat-turn delegation below stays plan-only.

Goal: the core model (local qwen) stays the personality and the router, and can hand a task to a stronger or
special model when it needs to: OpenAI GPT models, Anthropic Claude, Gemini, OpenRouter, or other local models
(a coder model, a vision model).

- **As a tool:** `ask_model(model, task, context?, attachments?)`. The core model writes the sub-task and gets
  back text (plus any tool results), then answers in her own voice. A cheaper variant, `route`, lets the hub
  send the whole turn to another model and re-voice its answer through the persona.
- **Providers registry** in hub settings: name, kind (`openai-compatible`, `anthropic`, `gemini`), base URL,
  write-only API key (same blank-means-default rules as the LLM key), model list, and per-model notes the
  core model sees ("claude-…: best for long reasoning and code; costs $$"). OpenAI-compatible covers OpenAI,
  OpenRouter, vLLM, LM Studio and Ollama. Anthropic and Gemini get small native adapters in the hub, or a
  LiteLLM-style unified client (decide at build time after checking its maintenance and licence).
- **Guardrails:** monthly and per-call spend caps per provider, with a token count and estimated cost logged
  per call; `ask me` permission for paid providers by default; a privacy flag per provider (never send chat
  history, only the sub-task); timeouts; and fallbacks when a provider is down.
- **Sub-model tools:** off by default. A delegated model only gets the hub tools that are explicitly allowed for
  it, and never client tools without your approval.
- **API surface for clients:** nothing new except progress events ("asking Claude…"). History stores which model
  answered.
- **What's needed to build it later:** provider adapters, the settings UI, spend tracking, a tool schema, tests
  with fake providers, docs.

## Work split (when approved)

- **T1** hub tool loop + tool registry + permissions + tool log + `web_search` (SearXNG) + `fetch_page` +
  `get_time`, plus the progress events.
- **T2** client-tool channel (register / long-poll / result) + desktop `open_url` + approval prompts (tray
  notification + bubble).
- **T3** browser control client tool (option chosen below) + safety rules.
- **T4** MCP client in the hub (stdio and HTTP servers from settings).
- **C**: delegation to other models, held back until the owner says go.
- T1 and T2 can run in parallel. T3 and T4 come after.

## Open questions for the owner

1. Browser: drive your real browser with your logins (needs approvals for risky actions), a separate assistant
   browser, or open links only?
2. Which browser do you use day to day (Chrome, Chromium, Brave, Firefox)?
3. Default permission for actions that change things (send, buy, post, delete): always ask (recommended), or
   allow some per site?
4. Web search: your SearXNG on Nemu (recommended, private, free), or a paid API (Brave, Tavily)?

## Music (phase 1, built): Spotify over the Web API

Decisions and the verified 2026 API rules live in `docs/SPOTIFY_NOTES.md`;
routes/event in `docs/API.md` (*Spotify*); implementation `hub/spotify.py`,
`hub/tools/spotify_tools.py`, desktop side `riko/music/` (spotifyd manager +
loopback OAuth listener + MPRIS ducking).

Seven hub tools: `spotify_play(query, kind=track|album|playlist|artist,
device?, shuffle?)`, `spotify_control(action=pause|resume|next|prev|seek|volume|
shuffle, value?)`, `spotify_now_playing()`, `spotify_devices()`,
`spotify_transfer(device)`, `spotify_like_current()`,
`spotify_playlists(query?)` (the owner's playlist names + track counts — the
answer to "what playlists do I have?"). They are listed in
`GET /api/tools` even when Spotify is off (permissions stay editable) but
only *offered* once a client id is saved. The hub never streams audio; it
steers Spotify Connect devices, and the desktop sound is `spotifyd`
(`desktop.music.spotifyd: off | managed | external`).

The owner's library is searched FIRST for their own playlists
(`GET /me/playlists`, cached ~5 min): catalogue search does not reliably
surface private playlists, so "play my dance playlist" needs
`kind=playlist` (a query containing "playlist" forces it anyway). "my liked/
saved songs" plays the saved tracks. `playlist-read-private`,
`playlist-read-collaborative` and `user-library-read` joined SCOPES
(2026-11-10): an older connection answers "reconnect Spotify to allow
playlists" until the owner Disconnects + Connects once (the web card shows
the same via `missing_scopes`).

Prompt line while the tools are offered (registry `_music_line`):

> For music requests use spotify_* tools; the device named Riko is the
> desktop player (spotify_devices shows what is online,
> spotify_play/spotify_transfer pick where it plays). For the owner's own
> playlists ("my X playlist") use spotify_play with kind=playlist — the
> owner's library is searched first; spotify_playlists lists what they have.
> Never claim you cannot play music while these tools are offered.

## Custom animations (phase built, docs/SELF_ANIMATION.md)

"Make up a little victory dance" — she invents the keyframes herself and the
hub owns validation, storage and model scoping. The full keyframe format,
per-bone limits and playback contract live in **docs/SELF_ANIMATION.md**;
routes in docs/API.md (*Custom animations*).

Five hub tools (`hub/tools/animation_tools.py`, offered whenever tools are
on):

| tool | permission | what it does |
|---|---|---|
| `create_animation(animation)` | always | validate + clamp + save (**draft**; kept under `settings.animations.auto_keep`); the turn's reply carries the preview play action `{type:"gesture", name, custom:true, preview:true}` |
| `keep_animation(name)` | always | flip a draft to **kept** — only kept moves are taggable `[act:name]` |
| `delete_animation(name)` | **ask** | remove it from the current model (owner said no) |
| `list_animations()` | always | every model of the persona, `on_current_model` flagged |
| `adapt_animation(name, from_model?)` | always | copy a named animation from another VRM model onto this one, re-clamped; `from_model` only when the name sits on several models |

A rejected animation returns `{"error": "animation_error: …"}` — one
precise, fixable message (up to 8 issues) so she can repair and retry in
the same turn; out-of-range bone angles clamp instead and every clamp is
listed in `clamped`. Reserved names (built-in gesture names from
`client/js/gestures.js`, the `[act:]`-taggable action tags) are refused —
a test re-parses that file so drift fails CI.

Prompt line while the tools are offered (registry `_animation_line`):

> When the owner asks you to invent/make up a move or dance, use
> create_animation, perform it as a preview, and ask whether to keep it
> (keep_animation) — never claim a move you did not actually create.

Guard twin (docs/API.md *Claimed-action guard* family): an
invent-a-move/dance request answered in words while `create_animation`
sat offered triggers one `INVENT_NUDGE` retry this turn
(`hub/animations.py` `detect_invent_request`, `hub/intents.py`).
