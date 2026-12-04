# Web chat: Open WebUI-style chats with sessions (rounds WC1–WC3)

Owner request 2026-12-02: besides the desktop app and the Echo Show app, the hub gets an Open
WebUI-like chat page with separate chats ("sessions"), each keeping its own context, plus shared
memory as today. It runs on its own port; the existing hub page (`:8002`) stays the configuration
page.

Status: WC1 ✅ · WC2 ✅ · WC3 ✅ — merged and **deployed to eve 2026-12-02** (hub :8002 + chat :8005; live DB migrated v13→v15, backup `hub.db.bak-webchat-20261202`)

Notes from building (reviewer accepted):
- `messages_fts` landed in schema **v15**, not v14 (WC1 never created it); the v14→v15 migration is
  tested against a store blob pinned by content.
- Auto titles need `reasoning_effort: "none"` with `max_tokens: 24`: on a reasoning model every
  title token otherwise goes to hidden thinking and the title comes back empty, and brain's
  "looks cut off" retry must be skipped for titles (they end without punctuation).
- `body._tidy` keeps fenced code verbatim and line-leading indentation (only in-line space runs
  collapse); this changes stored text for EVERY reply path, desktop included.
- A failed `regenerate`/`edit` keeps the reused user message (WC1's failed-turn cleanup deleted it).
- Deliberate: search may return a title hit and message hits for the same chat (Open WebUI-like);
  editing a message deletes it and everything after before rerunning, so a failed rerun leaves the
  chat without that message and the page shows the error.
- Temporary chats hide the toggle on Main chats (Main feeds the desktop/Show memory).

## Owner decisions (2026-12-02)

1. **Desktop + Show keep talking in each persona's "Main" chat.** Every persona has exactly one
   Main conversation. It is what `/api/chat` without `conversation_id` uses (today's behaviour, so
   the desktop app and the Android app need NO change). The web chat lists Main chats at the top
   and the owner can read and continue them there.
2. **Persona per chat, switchable.** A new chat picks a persona; the chat header can switch it
   mid-chat (the history stays in that chat; later replies come from the new persona). A Main chat
   cannot switch persona (it IS that persona's Main); its header persona picker opens the other
   persona's Main instead.
3. **Shared memory:** facts and dated episode summaries of all chats are shared (recalled when
   relevant, same relevance floor as today); each chat keeps its own verbatim window + rolling
   summary. A chat can be marked **temporary**: it reads shared memory but never writes it (no
   episodes, no reflect facts, no `remember` tool, no "remember this" on its messages).
4. **Token streaming** in the web chat, plus a per-reply **speak** button (hub voice, played in
   the browser).
5. **Extras in v1, all of:** auto-generated titles + search across chats; edit the last user
   message / regenerate the last reply; attach text files and images; export a chat as Markdown.

Reviewer decisions (owner may veto): port **8005** (next free on eve; checked with `ss -ltn`);
the chat page is served by the SAME hub process (one store, one event bus, one set of persona
locks) through a second listener; auth is the same hub key, typed once on the chat page and kept
in `localStorage` exactly like the config page does.

## Data model (schema v14)

```
CREATE TABLE conversations(
  id              TEXT PRIMARY KEY,        -- 'main-<persona_id>' for Main chats, else 'c_' + 12 url-safe chars
  persona         TEXT NOT NULL,           -- current persona of the chat
  kind            TEXT NOT NULL,           -- 'main' | 'chat'
  title           TEXT NOT NULL DEFAULT '',
  title_source    TEXT NOT NULL DEFAULT '',-- '' | 'auto' | 'owner'  (owner rename is never overwritten)
  temporary       INTEGER NOT NULL DEFAULT 0,
  archived        INTEGER NOT NULL DEFAULT 0,
  pinned          INTEGER NOT NULL DEFAULT 0,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  last_message_at TEXT
);
ALTER TABLE messages ADD COLUMN conversation_id TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]';   -- JSON, see Attachments
ALTER TABLE episodes ADD COLUMN conversation_id TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_messages_conv ON messages(conversation_id, id);
CREATE INDEX idx_episodes_conv ON episodes(conversation_id, id);
CREATE VIRTUAL TABLE messages_fts USING fts5(content);   -- rowid = messages.id (WC3, search)
```

Migration v13 → v14 (in a transaction, idempotent, tested on a copy of a v13 DB built from the
pinned old store blob — see the skill's "pin by CONTENT" rule): create a Main conversation for
every persona (title = persona name, kind main); set every existing message's and episode's
`conversation_id` to `main-<its persona>`. New personas get their Main on creation; deleting a
persona deletes its conversations' rows like it deletes its messages today.

`messages.persona` stays the persona that wrote/received that row (a switched chat holds rows of
two personas). The Main chat of persona P = conversation `main-P`.

## Behaviour rules

- **Turn threading.** Every place that builds a turn's history from `store.recent_messages(pid, …)`
  (chat, touch, read-aloud, timers, prewarm, debug-prompt) reads by conversation instead; callers
  without a conversation resolve to `main-<pid>`. One lock per CONVERSATION for turns (today: per
  persona); Main chats keep the persona-lock behaviour because their id is per persona.
- **`POST /api/chat`** gains optional `conversation_id`. Absent → `main-<persona>` (unchanged
  wire behaviour for desktop/Android). Present → the turn runs in that chat with the chat's
  persona (`persona` override in the same body is rejected 422 for a non-Main chat — switch with
  PATCH). The persona-switch phrase ("switch to X") only acts in Main chats / bodies without
  `conversation_id`; in a web chat it is ordinary text.
- **Prewarm**: `POST /api/chat/prewarm` keeps working on Main; it accepts optional
  `conversation_id` (the web chat fires it when the composer gets focus).
- **Events.** Turns in non-Main chats publish `turn_started`/`turn_finished` with
  `conversation_id` and `source: "webchat"`. Desktop (`riko/session.py`) and Android
  (`KioskSession.kt`) only play `turn_finished` with `origin == "timer"`, so web-chat turns never
  make her speak on the desktop or the Show. Keep it that way: **a timer created inside a non-Main
  chat fires into THAT chat** (stored there, `turn_finished` carries its `conversation_id`), and
  the desktop/Show announce it only when `conversation_id` is a Main chat (add the field check on
  the hub side: timer events for non-Main chats carry `origin: "timer_webchat"`).
- **Client tools.** A web-chat turn gets hub tools only (no desktop/Android client tools, no body
  block): the requesting client is the browser (existing owner decision "client tools only for
  the requesting client"). Main chats continued from the web page behave the same.
- **Memory.**
  - Episodes are segmented per conversation (same 30-min gap rule); `episodes.persona_id` = the
    persona of the episode's last message. Rolling summary = the open episode of THAT conversation.
  - Recall (`hub/recall.py`) stays persona-scoped exactly as today but searches episodes of all
    non-temporary conversations, excluding the current conversation's open episode (already in the
    window). A recalled episode from another chat is labelled with its chat title: `2026-11-28
    evening (chat "TIDAL setup"): …`; Main chats are labelled `(main chat)`.
  - Temporary chats: the memory worker skips them entirely (no episodes, no rolling summary from
    the worker — the window is the whole context, capped by `memory.recent_messages` × 2), the
    `remember`/`forget`-style write tools are not offered, `POST /api/history/{id}/remember` on
    their messages answers 409. Toggling temporary OFF later makes the worker pick the chat up from
    then on; toggling ON deletes nothing already written (the page says so).
- **Deleting a chat** deletes its messages, its episodes (and their embeddings/FTS rows) and its
  attachment files; facts already extracted stay (they're in the Memory editor). Main chats cannot
  be deleted (409), only cleared (`DELETE /api/history?persona=` as today).

## API (all under the hub key; documented in docs/API.md "Conversations")

Conversation object:
`{id, persona, kind, title, title_source, temporary, archived, pinned, created_at, updated_at,
last_message_at, message_count, preview}` (`preview` = first 120 chars of the last message).
Message objects are today's history objects plus `conversation_id` and `attachments`.

WC1 (hub core):
- `GET /api/conversations?archived=0|1&limit=&before=` → `{conversations:[…]}` ordered pinned
  first, then `last_message_at DESC`; Main chats always included (kind main) regardless of age.
- `POST /api/conversations` `{persona?, title?, temporary?}` → 201 conversation (persona defaults
  to the active persona).
- `GET /api/conversations/{id}` → conversation.
- `PATCH /api/conversations/{id}` `{title?, persona?, temporary?, archived?, pinned?}` → 200
  conversation. `title` sets `title_source: "owner"`. `persona` on a Main chat → 409.
- `DELETE /api/conversations/{id}` → 204 (Main → 409).
- `GET /api/conversations/{id}/messages?after=&limit=` → `{messages:[…], conversation}` (same
  paging as `/api/history`).
- `DELETE /api/conversations/{id}/messages/{message_id}` → 204 (existing per-message delete,
  scoped).
- `POST /api/conversations/{id}/chat` `{text, attachments?: [attachment_id…]}` → **SSE stream**
  (`Content-Type: text/event-stream`), one JSON object per `data:` line, `event:` names:
  - `start` `{user_message_id, conversation_id, persona}`
  - `delta` `{text}` — reply text as the model writes it (every model round; text of a round that
    ends in tool calls is followed by a `tool` event and the page keeps it as "thinking aloud")
  - `tool` `{name, label, status: "running"|"done"|"error", error?}` (`error` = the
    failure reason on an `error` event; the page shows it in the chip's details)
  - `replace` `{text}` — the hub's guard chain rewrote the reply (retry); page replaces the bubble
  - `done` `{reply, speech, emotion, message_ids, assistant_message_id, tools_used, title?}` —
    final stored text is authoritative; `title` is present when an auto title arrived (WC3)
  - `error` `{error, code}` then the stream ends.
  A client disconnect (Stop button / closed tab) cancels the turn between deltas; whatever text
  was generated is stored with ` …(stopped)` appended and no tools run after the cancel.
  Heartbeat comment line (`: ping`) every 15 s while waiting for the first token.
- `POST /api/chat/prewarm` `{conversation_id?}` as above.

WC3 (hub extras):
- `POST /api/conversations/{id}/regenerate` → SSE as above: deletes the last assistant message
  (only if it is the newest row) and reruns on the last user message.
- `POST /api/conversations/{id}/edit` `{message_id, text, attachments?}` → SSE: only the LAST user
  message may be edited (else 409); it and everything after are deleted, then the turn reruns.
- `POST /api/conversations/{id}/attachments` multipart `file` → 201 `{id, name, kind: "text"|"image",
  mime, size}`. Text: utf-8 decodable, ≤ 256 KiB, any of txt/md/csv/json/log/py/js/ts/yaml/toml/
  html/xml/ini/sh. Images: png/jpeg/webp/gif ≤ 8 MiB, sniffed by magic bytes not the name. Stored
  under `<data>/attachments/<conversation_id>/<id>` (id `^[A-Za-z0-9_-]{1,40}$`), never joined from
  a client-supplied name. Unclaimed uploads older than 24 h are swept.
  - In the turn: text attachments are inlined into that user message for the LLM as
    `<attachment name="…">…</attachment>` (cap 24,000 chars per message total, truncated with a
    note); images go as OpenAI `image_url` data-URL content parts on that turn ONLY. In later turns'
    history, and in memory-worker transcripts, an attachment is the placeholder `[attached: name]`
    (text attachments keep their first 2,000 chars) so the prompt doesn't grow.
  - `GET /api/conversations/{id}/attachments/{att_id}` → the file (images inline, text as
    text/plain; `Content-Disposition: attachment` for text).
  - `GET /api/conversations/capabilities` → `{images: bool, model}`: `images` comes from the
    RESOLVED model's radiance `/v1/models` entry `capabilities.image` (cached 60 s; false when
    unknown). Real captured shape (eve, 2026-12-02):
    `{"id": "flashnext", "object": "model", "owned_by": "radiance", "max_model_len": 200000,
    "capabilities": {"chat": true, "tools": true, "reasoning": true, "grammar": true,
    "embedding": false, "image": true, …}, "state": …}`. A non-resident model entry may have no
    `capabilities` key at all → false. An image turn when `images` is false → 422 before the LLM.
- **Auto titles:** a chat with `title_source == ""` gets the first user message's first 48 chars
  as title immediately; after its first assistant reply the memory worker asks the LLM for a ≤ 6
  word title (same polite-wait / `NoResidentModel` deferral rules, low effort, `max_tokens` 24),
  sets `title_source: "auto"`, and publishes `conversation_changed {id}`. Temporary chats get the
  quick title only (no LLM call).
- **Search:** `GET /api/conversations/search?q=&limit=20` → `{results:[{conversation_id, title,
  message_id, role, snippet, created_at}]}` over `messages_fts` (FTS5 `snippet()`, query terms
  escaped so user punctuation never raises) plus title matches first. Backfill `messages_fts` in
  the v14 migration; keep it in sync on insert/delete.
- **Export:** `GET /api/conversations/{id}/export.md` → `text/markdown` with
  `Content-Disposition: attachment; filename="<slug>.md"`: title, persona, dates, then `### You` /
  `### <persona name>` blocks with timestamps; attachments listed by name.
- Event `conversation_changed {id}` on create/patch/delete/new message (debounced per id), so open
  chat pages refresh their sidebar via the existing `GET /api/events` long-poll.

## The second port (WC1)

- `RIKO_CHAT_PORT` (default `8005`; empty or `0` = no chat listener). `main()` runs two
  `uvicorn.Server`s in ONE asyncio loop (`asyncio.gather(main.serve(), chat.serve())`); the chat
  server has `lifespan="off"` so startup work (workers, schedulers) runs once.
- The chat listener is a tiny ASGI wrapper: `GET /` → `hub/webchat/index.html`; `/webchat/*` →
  files under `hub/webchat/` (no directory listing, path traversal rejected); `/api/*` → forwarded
  in-process to the main app (same auth). Everything else 404. The config page (`/` on 8002)
  gets a "Chat" link to `http://<same host>:<chat port>/` (port from `GET /api/health`
  `chat_port`).
- `hub/compose.yaml`: `ports` gains `"${RIKO_CHAT_PORT:-8005}:8005"`, `environment` gains
  `RIKO_CHAT_PORT: "8005"`; `.env.example` and `tests/test_hub_packaging.py` updated; the
  Dockerfile already `COPY . ./` (verify `hub/webchat/**` lands in the image).

## The chat page (WC2, `hub/webchat/**`)

Plain HTML + ES modules + CSS, no build step, no CDN: vendored `marked`, `DOMPurify` and
`highlight.js` (core + common languages) under `hub/webchat/vendor/` with versions + sha256 in
`hub/webchat/vendor/README.md` and a test guarding them (mirror `tests/test_client_vendor.py`).
All model text is rendered through marked → DOMPurify (links `rel="noopener noreferrer"`,
`target="_blank"`); never `innerHTML` unsanitised text.

Layout (Open WebUI-like, responsive; sidebar collapses to a drawer under 800 px):
- **Sidebar:** "New chat" button (+ persona picker), search box (debounced 250 ms → search API,
  results show title + snippet, click jumps to the message), list: **Main chats** section (one per
  persona, persona avatar thumbnail when `has_avatar`), then Pinned, Today, Yesterday, Previous 7
  days, Previous 30 days, Older; Archived behind a toggle. Row menu: rename, pin, archive, export,
  delete (confirm). Temporary chats show a clock badge.
- **Header:** editable title, persona dropdown (rule 2), temporary toggle (with the "doesn't write
  memory" hint), export, delete.
- **Messages:** markdown with highlighted code blocks + copy-code button; per message: copy, time;
  assistant: speak (calls `POST /api/tts` with the message's speech text and the chat's persona,
  plays the returned audio; one clip at a time, click again stops); last assistant: regenerate;
  last user: edit (inline textarea, save reruns). Tool events show as small collapsible chips
  ("🔧 web search… done"). Stopped replies show their marker. Attachments render as chips (text)
  or thumbnails (images, via the attachment GET with the key header → blob URL).
- **Composer:** auto-growing textarea, Enter sends, Shift+Enter newline, attach button + drag &
  drop + paste-image; image attach disabled with a tooltip when capabilities say no images; Stop
  button while streaming (aborts the fetch). Prewarm on focus (at most once per 60 s per chat).
- **Live updates:** while a Main chat is open, new messages from the desktop/Show appear (poll via
  events long-poll + `messages?after=`).
- **Login:** if no key or a 401, a small key form; stored in `localStorage` under its own key name.
- Light/dark following `prefers-color-scheme`, plus a toggle.
- SSE is read with `fetch()` + `ReadableStream` (EventSource can't send the auth header).

## WC4: document attachments (owner ask 2026-12-04)

Status: WC4 + `.ppt` follow-up merged + deployed to eve 2026-12-04 (live-verified pdf, docx, doc, odt,
rtf, epub, xlsx, xls, ods, pptx; `.ppt` native OLE2 parser deployed & verified in container/tests,
live HTTP upload check skipped after approval timeout).

Owner: "it doesn't support xls or xlsx files for import; add that along with other common document
types such as doc, docx, pdf, epub". Engineering choices below are the reviewer's.

- New attachment kind **`document`** (additive; `attachments.kind` has no CHECK constraint, no schema
  bump). Formats, by extension, each verified by CONTENT (zip/OLE/PDF magic) — a mismatch is 422:
  | ext | extractor |
  |---|---|
  | pdf | `pypdf` text layer, page markers `--- page N ---`; encrypted with no empty password → 422; no text at all → 422 "no text layer (scanned PDF?)" |
  | docx, docm | stdlib zip + XML: paragraphs, headings as `#`, tables as Markdown tables |
  | xlsx, xlsm | `openpyxl` (read_only, data_only = cached values): one `## Sheet: <name>` block per sheet, Markdown table, trailing empty rows/cols trimmed |
  | xls | `xlrd` (dates rendered ISO) same layout as xlsx |
  | ods, odt, odp | stdlib zip + XML (content.xml) |
  | pptx | stdlib zip + XML: `## Slide N` + text frames (+ notes) |
  | epub | stdlib zip: OPF spine order, XHTML → text, chapter headings |
  | rtf | stdlib RTF→text (port of `riko/reading/extractors/rtf.py` logic; hub may not import `riko/`) |
  | doc | `antiword` subprocess (fallback `catdoc`), argv list, timeout 20 s; installed in the hub image (Debian trixie: antiword 0.37, catdoc 0.95); missing converter → 415 "needs antiword on the hub" |
  | ppt | native OLE2 `[MS-PPT]` record reader (`olefile`, `## Slide N` + text + notes), `catppt` fallback |
  | tsv | plain text kind (add to TEXT_EXTS) |
- Limits: documents ≤ 20 MiB upload; zip members: total uncompressed ≤ 100 MiB and ratio guard
  (zip-bomb), member count ≤ 5,000; spreadsheets ≤ 50 sheets / 20,000 rows / 200 cols per sheet;
  PDF ≤ 500 pages; extraction stops at 400,000 chars of text (noted in the text). Extraction runs off
  the event loop (threadpool) and has a wall-clock budget (30 s) → 422 on timeout. Never
  `eval`/macros; XML parsed with stdlib `xml.etree` with DTDs/entities refused (`defusedxml`-style
  guard: reject documents containing `<!DOCTYPE`/`<!ENTITY`).
- Storage: the ORIGINAL bytes stay at `<data>/attachments/<conv>/<id>`; the extracted text is a
  sidecar `<id>.txt` written at upload. Upload response `{id, name, kind: "document", mime, size,
  chars}` (`chars` = extracted length; additive field). Sweeping/deleting removes both files.
- In the turn: a document is inlined exactly like text (`<attachment name="…" type="xlsx">…`),
  sharing the 24,000-char per-message cap; when truncated the note says how much was shown
  ("[truncated: showed 24,000 of 183,402 chars]"). Later turns/memory: `[attached: name]` + first
  2,000 chars, same as text.
- `GET …/attachments/{att_id}` → the original file with its real mime and
  `Content-Disposition: attachment`; `?as=text` → the extracted text (text/plain).
- Page (`hub/webchat/**`): `policy.attachmentKind` returns `"document"` for those extensions,
  `LIMITS.document = 20 MiB`, the file input gets an `accept` list (images + text + document exts),
  attach tooltip says "text, documents (PDF, Word, Excel, …) or images", document chips show 📄/📊
  and download the original. Node tests for the new classification.
- Acceptance: unit tests per format on small fixtures BUILT IN THE TEST (zipfile/openpyxl writers,
  hand-made minimal PDF bytes) plus a committed tiny `.xls` fixture (created once, e.g. with xlwt in
  a throwaway `uvx`); zip-bomb, DOCTYPE, encrypted/scanned PDF, ext/content mismatch, oversize cases;
  `antiword` path with a fake runner + one real run skipped when the binary is absent; route test
  upload → turn prompt contains the sheet table → GET original/`?as=text`; packaging test that the
  Dockerfile installs antiword + catdoc and hub/pyproject lists openpyxl/xlrd/pypdf; cross-system
  probe gains an xlsx + docx attach step.

## Acceptance (reviewer runs these after merging)

- Full gates (`uv run pytest -q`, client `node --test js/`, `node --test browser-ext/test/`).
- `tests/test_webchat_routes.py`: every API call in `hub/webchat/**/*.js` matches a registered
  route + method (mirror `tests/test_hub_page_routes.py`).
- Cross-system probe `scripts/webchat_cross_system_probe.py` (+ opt-in slow test): a REAL scratch
  hub subprocess with `RIKO_CHAT_PORT=<free>` and a fake OpenAI-compatible streaming LLM (in the
  probe) → via the CHAT port: create chat, stream a turn (≥ 3 deltas, `done` text == stored row),
  second chat does not see the first chat's verbatim lines in its prompt (assert on the fake LLM's
  received messages), a recalled episode from chat A appears labelled in chat B's prompt,
  temporary chat produces no episode/facts, Main chat via `/api/chat` (no conversation_id) still
  works and appears in `GET /api/conversations/main-<pid>/messages`, regenerate, edit, image
  attach rejected when capabilities false, search hit, export.
- A headless DOM screenshot (CDP `Page.captureScreenshot`, `--mute-audio`) of the chat page
  against that scratch hub: sidebar with Main + 3 chats, a streamed markdown reply with a code
  block, dark and light. Reviewer looks at it.
- Migration test on a real v13 DB shape; and on a COPY of eve's live `hub.db` before deploy.

## Rounds and file ownership

| Round | Owner | Files |
|---|---|---|
| WC1 hub core | child A | `hub/store.py`, `hub/server.py`, `hub/brain.py`, `hub/toolloop.py`, `hub/memory_worker.py`, `hub/episodes.py`, `hub/recall.py`, new `hub/conversations.py`, new `hub/chat_listener.py`, `hub/compose.yaml`, `hub/.env.example`, `hub/static/index.html` (Chat link only), `docs/API.md`, `tests/test_hub_*` (new files `tests/test_hub_conversations*.py`), `tests/test_hub_packaging.py` |
| WC2 chat page | child B (parallel with WC1) | `hub/webchat/**` (new), `tests/test_webchat_*.py`, `tests/webchat/**` (node tests) |
| WC4 documents | one child | `hub/attachments.py`, new `hub/doc_extract.py`, `hub/server.py` (attachment routes only), `hub/pyproject.toml`, `hub/uv.lock`, `hub/Dockerfile`, root `pyproject.toml`/`uv.lock`, `hub/webchat/**`, `tests/test_hub_*`, `tests/test_webchat_*`, `tests/webchat/**`, `tests/fixtures/docs/**`, `scripts/webchat_cross_system_probe.py`, `docs/API.md` |
| WC3 hub extras | child C (after WC1 merges, may run beside a WC2 finisher) | `hub/**` except `hub/webchat/**`, `tests/test_hub_*`, `scripts/webchat_cross_system_probe.py`, `docs/API.md` |

Children never edit this contract's status line, `docs/BACKLOG.md` or the skill; they report
contract concerns instead. WC2 develops against this document; its route-audit test is expected to
fail until WC1/WC3 merge (it must pass against the contract route list in the meantime).
