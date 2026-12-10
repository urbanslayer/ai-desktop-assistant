# Riko hub HTTP API (v1)

The hub is one small FastAPI server that owns Riko's personas, chat memory and
LLM settings. Every client (desktop, Android, terminal, web page) talks this
API over plain HTTP — there is no other state anywhere.

* **Base URL** — local mode: `http://127.0.0.1:<local_port>`; Docker on the AI
  box: `http://<box>:8002`. Examples below use `HUB=http://192.0.2.51:8002`.
* **Content type** — JSON (`application/json; charset=utf-8`) everywhere,
  except avatar bodies (binary `model/gltf-binary`) and avatar uploads
  (multipart).
* **Timestamps** — ISO-8601 UTC strings with a `Z` suffix, second precision.
* **CORS** — not enabled: the web config page is served by the hub itself.
  Native clients are unaffected.

## Auth

When the hub was started with a key, **every** `/api/*` route except
`GET /api/health` requires:

```
Authorization: Bearer<key>
```

Missing or wrong key → `401 {"detail": "invalid api key"}`. If the hub has no
key configured, send nothing and everything is open. Get the key from your
`.env` (`RIKO_HUB_KEY`) — in the Android app keep it in `BuildConfig`/secure
storage, never in a log.

```bash
curl -s $HUB/api/health                        # always open
curl -s -H "Authorization: Bearer$KEY" $HUB/api/state

# the examples below reuse:
#   AUTH='Authorization: Bearer '"$KEY'
```

## Objects

### Persona

```json
{
  "id": "riko",
  "name": "Riko",
  "keywords": ["riko"],
  "system_prompt": "You are a helpful assistant named Riko…",
  "greeting": "Riko here. Miss me, senpai?",
  "tts_voice": "",
  "avatar_version": 1,
  "has_avatar": true,
  "wakeword": {                    // only present when a head is stored (A7)
    "phrase": "hey riko",          // what the head was trained to hear
    "version": "9f2c1ab37d04",     // short sha256 of the ONNX bytes
    "threshold": 0.425             // A7b: detection cutoff for this head
  },
  "voice": {
    "mode": "design",              // design | clone | off
    "description": "A proud, sharp teenage girl…",
    "style": "",                   // optional delivery direction
    "ref_text": "",                // transcript of the reference clip (clone)
    "has_reference": false,        // read-only: is a clip stored on the hub?
    "seed": 823145,                // fixed => the designed voice is reproducible
    "cfg_scale": null              // null = breeze server default
  },
  "voice_version": 1,              // +1 on every voice/reference/lock change
  "emotes": true,                  // emotion tags on/off (see *Emotion tags*)
  "appearance": "long white-and-blue hair, blue eyes, a blue tailcoat…",
                                   // how she looks (≤ 1000 chars, see *Body actions*)
  "embodied": true,                // may act with the 3D body (see *Body actions*)
  "updated_at": "2026-11-03T18:00:00Z"
}
```

* `id` — lowercase slug of the name (`[a-z0-9-]`), unique, **immutable**. It
  never changes, even if `name` is edited; use it as your cache key.
* `keywords` — extra words that switch to this persona (see *Switching*).
* `greeting` — what a switch replies with (fallback `"<name> here."`).
* `tts_voice` — legacy client-side voice name, kept for old clients; the
  hub-side voice is `voice` (see *Voice & audio*). The hub synthesises all
  speech via Breeze-TTS-2.
* `voice` / `voice_version` — per-persona Breeze voice. `voice_version` is
  the **audio cache key**: fetch audio URLs with `?v=<voice_version>` and
  cache the bytes by `(persona, v)`; when it grows, old audio is stale.
* `avatar_version` — integer, +1 on every avatar upload. **Cache avatars by
  `id` + `avatar_version`** (see *Avatars*).
* `wakeword` — **absent when the persona has no on-device wake word head.**
  When present: `phrase` is `"hey <display name>"` (lowercased) and `version`
  is the first 12 hex chars of the head's sha256. **Cache the ONNX head by
  `id` + `version`** (see *Wake word head*). `threshold` (A7b) is the float
  detection cutoff the head was evaluated at; the head's output is already a
  sigmoid probability, so clients fire when score >= `threshold`. **Absence of
  `threshold` (older head) means the client falls back to its own configured
  threshold.**
* `emotes` — when true the hub instructs the model to open every reply with
  an emotion tag and hands you the parsed emotion as structured metadata (see
  *Emotion tags*). Default **true**, including for personas that existed
  before this field existed.
* `appearance` — free text (≤ 1000 chars, `422` above that) describing how
  she looks; when set the hub appends `Your appearance: …` to the system
  prompt so she can describe herself, **even in text-only chats with no body
  online** (see *Body actions*). Default `""`.
* `embodied` — when false the body block is **never** added for this persona
  and switch greetings never auto-wave, even with an embodied client online
  (see *Body actions*). Default **true**, including for existing personas.

### Message

```json
{
  "id": 42,
  "persona": "riko",
  "role": "user",
  "content": "hi",
  "source": "android",
  "emotion": "teasing",            // assistant messages only, else null
  "actions": [{"name": "wave", "at": 0.0}],  // assistant messages; [] unless the turn acted
  "tools_used": [                  // [] unless the turn ran tools
    {"tool": "web_search", "label": "searching the web for “tokyo weather”",
     "args": {"query": "tokyo weather"}}
  ],
  "memory_writes": [               // [] unless the turn saved facts (memory round M)
    {"id": 7, "text": "User's cat is called Miso"}
  ],
  "voice": false,                  // user messages: true when the text came from speech recognition
  "timer_id": null,                // set on BOTH messages of a fired timer turn (docs/TIMERS.md)
  "meta": {},                      // structured extras per source; touch rows carry meta.touch (docs/TOUCH.md)
  "created_at": "2026-11-03T18:00:00Z"
}
```

`id` is global and monotonically increasing across all personas — it is your
`after` cursor. `role` is `user`, `assistant`, or `system` — a grey
**touch note** line (`source: "touch"`, `meta.touch.note: true`) recording a
physical touch that never became speech (docs/TOUCH.md; render it grey, it
is not something anyone said). `meta.touch` on touch rows carries
`{kind, mode, part, held_ms}` plus `silent: true` on the placeholder line or
`note_id` on the spoken reaction. A **reading note** is the same grey idea
(`role: "system"`, `source: "reading"`, `meta.reading = {doc_key, title,
chapter_index, chapter_title, op}` — docs/READ_ALOUD.md); it is the ONLY
transcript trace an announced read-aloud start/resume ever leaves. `source` is the client name
you passed to `/api/chat` (`desktop`, `android`, `web`, `terminal`,
`import`, …). When `source` names an ONLINE client (its `kind` or
`client_id`), that turn is offered **only that client's** client-tools —
the Show never pays prompt tokens for the desktop's tool schemas — an
empty or unmatched source keeps offering every online client's tools. `emotion` is one of the fixed emotion ids (see *Emotion tags*)
and `content` **never contains the raw tag**; `actions` is the parsed
body-action list (see *Body actions*, where an action may carry the additive
`"asked": true` flag) and `content` never contains the raw
action tags either; `tools_used` is the compact trace of which tools the turn
called — `{tool, label, args}` (`args` = the arguments the tool was called
with, so a later "try that again" can replay them; full history in
`/api/tools/log`; a **failed** call additionally carries `error: "<failure
text>"`, which the retry-after-failure replay looks for, and a chip the hub
pre-acted itself carries `auto: true`); `memory_writes` lists the long-term
facts the turn saved via `remember` — render it as a "remembered" chip (see
*Memory*).

### State

```json
{
  "version": 17,
  "active": { …full Persona… },
  "personas": [{"id": "riko", "name": "Riko"}, {"id": "asuka", "name": "Asuka"}],
  "last_message_id": 42,
  "llm_model": "qwen4exp"
}
```

`version` increments on **any** change: switch, persona create/edit/delete,
avatar upload, new message, history cleared, settings change, memory add/edit/
forget. `llm_model` is
the currently believed model id. For `model: "auto"` it is the model the hub
actually uses — the one **loaded** on the server (resident on a radiance
fleet; docs/MODEL_AUTO.md), followed within seconds of a deliberate switch
(the `/v1/models` list is cached ~5 s) — and it appears after the first
chat/test that resolves it.

## The polling pattern (how clients stay in sync)

Every client owns writes; nobody owns reads. Poll `GET /api/state` every few
seconds (the desktop app uses 3 s) and diff:

```kotlin
// pseudo-Kotlin loop, every 3s on a background coroutine
val s = hub.state()
if (s.version != last.version) {
    if (s.active.id != last.active.id) reloadPersona(s.active)      // prompt + voice
    if (s.active.avatarVersion > last.active.avatarVersion) refetchAvatar(s.active)
    if (s.lastMessageId > last.lastMessageId) {
        val delta = hub.history(persona = s.active.id, after = last.lastMessageId)
        appendToChat(delta.messages)                                 // no re-fetch of everything
    }
    last = s
}
```

Messages never mutate; individual rows can be deleted
(`DELETE /api/history/{id}`, `POST /api/history/delete`) or saved to
long-term memory (`POST /api/history/{id}/remember`), and the only whole-
transcript operation is `DELETE /api/history`, which resets a persona's
history (your cursor may then jump *backwards*; if
`lastMessageId < last.lastMessageId`, refetch the transcript with `after=0`).

## Routes

| method & path | purpose |
|---|---|
| `GET /api/health` | liveness (no auth) |
| `GET /api/state` | everything a client needs to detect changes |
| `GET /api/personas` | list personas |
| `POST /api/personas` | create |
| `GET /api/personas/{id}` | fetch one |
| `PUT /api/personas/{id}` | edit |
| `DELETE /api/personas/{id}` | delete (+ its messages, avatar and wake word head) |
| `GET /api/personas/{id}/avatar` | download `.vrm` |
| `PUT /api/personas/{id}/avatar` | upload `.vrm` (multipart) |
| `GET /api/personas/{id}/wakeword` | download the openWakeWord ONNX head (ETag; `404` = none) |
| `PUT /api/personas/{id}/wakeword` | upload the ONNX head (multipart, admin) |
| `POST /api/active` | switch active persona |
| `GET /api/history` | read transcript (paged by id, `after`/`before`) |
| `DELETE /api/history` | clear a persona's transcript |
| `DELETE /api/history/{message_id}` | delete one message |
| `POST /api/history/delete` | bulk-delete messages by id |
| `POST /api/history/{message_id}/remember` | save a message as a memory fact |
| `POST /api/history/import` | bulk-import old logs |
| `POST /api/chat` | the only writing route in daily use |
| `POST /api/chat/prewarm` | warm the LLM prompt cache for the next turn (202, debounced, stores nothing — see *Chat prewarm*) |
| `GET /api/prompt/breakdown` | size of the next turn's prompt per block/pack (read-only, see *Prompt cache layout*) |
| `POST /api/touch` | physical-touch reaction (docs/TOUCH.md); instant no-LLM answer whenever she stays silent |
| `GET /api/reading` | read-aloud bookmarks, newest `last_read_at` first (`?status=` filter, docs/READ_ALOUD.md) |
| `GET/PUT/DELETE /api/reading/{doc_key}` | one bookmark (PUT upserts + optional `announce`; DELETE `204`) |
| `POST /api/reading/{doc_key}/resume` | signal the desktop to resume it → `{delivered, reason?}` |
| `POST /api/reading/uploads` · `GET /api/reading/uploads` | upload a document (multipart, streamed to disk) / list uploads |
| `GET/DELETE /api/reading/uploads/{id}` | stream the file down / delete it |
| `POST /api/reading/uploads/{id}/read` | signal the desktop to read an upload → `{delivered, reason?}` |
| `GET /api/memory` | list/search long-term facts (scope filter) |
| `POST /api/memory` | add a fact by hand (dedups) |
| `PUT /api/memory/{id}` | edit a fact's text / pin |
| `DELETE /api/memory/{id}` | forget one fact |
| `DELETE /api/memory` | forget everything (`confirm=yes`; optional `scope`) |
| `GET /api/memory/export` | all facts as JSON |
| `POST /api/memory/import` | restore exported facts (`replace?`) |
| `GET /api/events` | long-poll live events (turn/tool progress, approvals) |
| `GET /api/tools` | built-in + online client tools, permissions, settings, status |
| `GET /api/tools/log` | recent tool-call log entries |
| `GET /api/tools/status` | function-calling health (`ok` / `rejected` / `unknown`) |
| `GET /api/clients` | online client-tool registrations |
| `POST /api/clients/{id}/register` | register this client's runnable tools |
| `POST /api/clients/{id}/heartbeat` | keep-alive (~every 30 s) |
| `GET /api/clients/{id}/requests` | long-poll for tool calls to run |
| `POST /api/clients/{id}/results` | return a tool call's result/approval |
| `DELETE /api/clients/{id}` | unregister |
| `GET /api/messages/{id}/audio` | cached WAV of an assistant reply |
| `GET /api/personas/{id}/greeting/audio` | cached WAV of a greeting |
| `POST /api/tts` | one-shot WAV (never cached) for a client line |
| `GET /api/tts/status` | `{enabled, reachable, base_url, voices}` |
| `PUT /api/personas/{id}/voice` | edit voice (mode/description/style/seed/cfg_scale) |
| `PUT /api/personas/{id}/voice/reference` | upload reference clip (multipart) → clone |
| `GET /api/personas/{id}/voice/reference` | download the stored clip |
| `DELETE /api/personas/{id}/voice/reference` | drop clip → back to design |
| `POST /api/personas/{id}/voice/preview` | uncached WAV in this voice (`text`/`voice` overrides) |
| `POST /api/personas/{id}/voice/lock` | freeze designed voice: its take becomes the clone |
| `GET /api/settings` | LLM + TTS + tools settings + defaults + per-field source (key never returned) |
| `PUT /api/settings` | change settings (blank field = unset → default; `clear_api_key`) |
| `POST /api/settings/reset` | drop saved LLM/TTS/tools/memory/MCP/timers/touch/reading/animations/timezone/location/switch-phrase overrides → defaults |
| `GET /api/geocode?q=<place>` | Open-Meteo geocoder for the Settings Location picker (up to 5 matches) |
| `POST /api/settings/test` | model probe + breeze health → `{ok, model, tts}` |
| `GET /api/dashboard/ha/status` | dashboard: `{configured, reachable}` for Home Assistant (cached 30 s) |
| `GET /api/dashboard/ha/entities` | dashboard: tile picker list (`?domain=`, `?q=`; domain-then-name order) |
| `GET/PUT /api/dashboard/config` | dashboard: pinned tile list `{ha_entities: […]}` — entries are entity_id strings or `{"entity_id","name"}` labels (≤ 48, order kept) |
| `GET /api/dashboard/ha/states` | dashboard: pinned tiles' states in pinned order (`attrs` whitelisted per domain, cached 2 s) |
| `POST /api/dashboard/ha/action` | dashboard: one whitelisted action on a pinned entity → `{ok, state}` |
| `GET /api/timers` | one-shot timers (docs/TIMERS.md; `?status=` filter) |
| `DELETE /api/timers/{id}` | cancel a pending/firing timer |
| `POST /api/chat/read` | "owner read this persona's chat" → cancels `chat.read` timers |
| `GET /api/personas/{id}/animations` | custom animations (docs/SELF_ANIMATION.md; `?model=current\|all\|<sha>`, `?status=all\|kept\|draft`) |
| `POST /api/personas/{id}/animations` | validate + save → `201` `{animation, clamped}` (draft; kept under `auto_keep`) |
| `PUT /api/personas/{id}/animations/{name}` | edit `{name?, description?, status?}` (keep = `{"status":"kept"}`) |
| `DELETE /api/personas/{id}/animations/{name}` | delete → `204` |
| `POST /api/personas/{id}/animations/{name}/preview` | publish the play action to clients |
| `GET /api/personas/{id}/animations/{name}/vrma` | the stored `.vrma` bytes of a generated animation (docs/SELF_ANIMATION.md Round M2; `application/octet-stream`, model-independent) |
| `GET /api/dashboard/ha/picture/{entity_id}` | proxied tile artwork for a **pinned media player** (relative `entity_picture` paths only, ≤ 2 MB, `image/*`) |
| `GET /` | web config page (no auth; asks for the key) |

### GET /api/health

```bash
curl -s $HUB/api/health
# {"ok": true, "version": "1", "chat_port": 8005}
```

`version` is the API major version. No auth. Use it to detect "hub is up"
before authenticating. `chat_port` is the web chat listener's HOST-facing
port (docs/WEBCHAT.md, see *Conversations*): `RIKO_CHAT_PUBLIC_PORT` when
set (compose sets it to the published `${RIKO_CHAT_PORT}` while the
listener binds 8005 inside the container), else the bind port; `null` when
the hub runs without a chat listener. The config page links to
`http://<same host>:<chat_port>/`.

### GET /api/state

Returns the State object. Cheap — poll it freely.

```bash
curl -s -H "$AUTH" $HUB/api/state
```

### GET /api/personas

```bash
curl -s -H "$AUTH" $HUB/api/personas      # -> [Persona, …] in creation order
```

### POST /api/personas → `201`

Body: `{name, system_prompt, keywords?, greeting?, tts_voice?, emotes?}`
(`system_prompt` defaults to `""`; keywords default to `[slug(name)]` plus
whatever you pass; keywords are lower-cased by the hub; `emotes` defaults to
`true`).

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"Asuka","system_prompt":"You are Asuka, a tsundere…","keywords":["asuka","td"],"greeting":"Hmph! What is it, senpai?"}' \
  $HUB/api/personas
```

Errors: `409` the slug already exists; `422` name empty (or no slug possible);
`400` invalid JSON body.

### GET /api/personas/{id} · PUT /api/personas/{id}

`PUT` takes any subset of `{name, system_prompt, keywords, greeting,
tts_voice, emotes}` — everything else stays. The `id` never changes. Returns
the full updated Persona; `404` unknown id.

### DELETE /api/personas/{id} → `204`

Deletes the persona **with its messages and uploaded avatar**. `409` if it is
the last persona (the hub always has ≥1). If you delete the active persona,
the first remaining one becomes active.

### GET /api/personas/{id}/avatar

Streams the persona's `.vrm` file: `Content-Type: model/gltf-binary`,
`ETag: "<id>-<avatar_version>"`. With no upload on that persona you get the
built-in default avatar (still correctly ETagged, `avatar_version` 0).
Send `If-None-Match: "<id>-<avatar_version>"` and you get `304` with no body.

**Client caching rule:** store the file next to a record of
`(id, avatar_version)` (or just rely on ETag revalidation). When
`state.active.avatar_version` grows, re-download.

```bash
curl -s -o asuka.vrm -D - -H "$AUTH" $HUB/api/personas/asuka/avatar
# ETag: "asuka-2"   …later:
curl -s -H "$AUTH" -H 'If-None-Match: "asuka-2"' -o /dev/null -w '%{http_code}\n' \
  $HUB/api/personas/asuka/avatar     # -> 304
```

### PUT /api/personas/{id}/avatar

Multipart field name is `file`. Max 200 MB; the bytes must start with the
glTF magic (`glTF`) or you get `400`. On success the Persona comes back with
`avatar_version` +1 (and `state.version` has moved).

```bash
curl -s -X PUT -H "$AUTH" -F 'file=@asuka.vrm;type=model/gltf-binary' \
  $HUB/api/personas/asuka/avatar
```

### GET /api/personas/{id}/wakeword · PUT /api/personas/{id}/wakeword

The persona's on-device wake word head (docs/ANDROID.md A7): a small
openWakeWord ONNX classifier for `"hey <display name>"`, trained on eve's GPU
by `tools/wakeword/` and uploaded there.

GET streams the bytes: `Content-Type: application/octet-stream`, strong
`ETag: "<sha256 of the bytes>"`. `304` on a matching `If-None-Match`; `404`
when the persona has no head (the Persona JSON then has no `wakeword` field).
**Cache rule:** keep the file keyed by `(id, wakeword.version)`; when the
persona's `wakeword.version` changes, re-download.

PUT (multipart field `file`, optional multipart field `threshold` — a float
in (0, 1) that ships with the head as `wakeword.threshold`, A7b; max 8 MB,
bytes must open like an ONNX
ModelProto) replaces the head — same bearer auth as the avatar upload; the
trained heads are build artifacts, never in git. The Persona comes back with
the new `wakeword: {phrase, version[, threshold]}`. A PUT without `threshold`
drops any previously stored threshold. Deleting the persona deletes its head.

```bash
curl -s -o hey-jahoda.onnx -D - -H "$AUTH" $HUB/api/personas/jahoda/wakeword
curl -s -X PUT -H "$AUTH" -F 'file=@hey-jahoda.onnx;type=application/octet-stream' \
  -F 'threshold=0.425' \
  $HUB/api/personas/jahoda/wakeword
```

### POST /api/active

Body `{"persona": "<id, name or keyword>"}` — case-insensitive, surrounding
`!?.` tolerated. Returns the new State; `404` when nothing matches. Switching
to the already-active persona returns `200` with no `version` bump.

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"persona":"asuka"}' $HUB/api/active
```

### GET /api/history

Query params: `persona` (default: active), `after` (message id, default 0),
`before` (message id, default 0 = off), `limit` (default 50, max 500 —
larger values are clamped).

```json
{"persona": "asuka", "messages": [ …oldest → newest… ]}
```

**Semantics:** `after=0` → the **last** `limit` messages (fetch the tail);
`after=<id>` → messages with `id > after` (fetch a delta); `before=<id>` →
the **last** `limit` messages with `id < before` (page *older* than a cursor,
used by the web page's "Load older"). Unknown persona →
`404`; non-integer `after`/`before`/`limit` → `400`.

Messages carry the same `speech` field as ChatResults (assistant rows: the
cleaned spoken text, never a URL — filled on read for rows stored before the
spoken-text round; `""` on user rows). `content` stays the full display text.

```bash
curl -s -H "$AUTH" "$HUB/api/history?limit=200"                   # tail of active persona
curl -s -H "$AUTH" "$HUB/api/history?persona=asuka&after=42"      # everything after id 42
```

### DELETE /api/history → `204`

Clears the transcript of `?persona=` (default active). Bumps `state.version`.

### DELETE /api/history/{message_id} → `204`

Deletes one stored message (its cached audio goes with it). `?persona=`
(default: the message's own persona) guards the delete: a persona mismatch or
an unknown id → `404`. Publishes `history_changed` and bumps `state.version`.

### POST /api/history/delete → `{deleted: n, skipped: [ids]}`

Bulk delete: `{"persona": id?, "ids": [...]}`. `persona` defaults to the
active one; ids belonging to another persona (or already gone) are **not**
deleted and come back in `skipped`. Non-empty integer `ids` list required
(`422`), unknown persona `404`. Publishes one `history_changed` with the
deleted ids and bumps `state.version` (no bump when nothing was deleted).

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"persona":"riko","ids":[41,42,43]}' $HUB/api/history/delete
```

### POST /api/history/{message_id}/remember → fact (`201`)

Save a message to long-term memory (the web page's "Add to memory"):
`{"text"?, "scope"?: "persona"|"global"}`. `text` defaults to the message's
own content, clamped like any fact (whitespace-collapsed, 500 chars);
`scope` defaults to `persona` (a private note on the message's persona),
`global` stores it as a shared `user` fact. Same dedup path as
`POST /api/memory` — a near-identical fact comes back `"updated": true` with
the existing id. The fact records `source_message_id` (provenance). Unknown
message `404`; bad scope or a message with no text to remember `422`.
Publishes `memory_changed` and bumps `state.version`.

### POST /api/history/import

Body: `{"persona": id, "messages": [{"role","content"}…], "replace": false}`.
Appends (or with `replace: true`, clears then appends) with `source:
"import"`; returns `{"imported": n}`. Used once to migrate an old
`chat_history.json`. `422` on a bad role/content, `404` on unknown persona.

### POST /api/chat → ChatResult

Body: `{"text": "…", "source": "android", "persona": optional id,
"speak": optional bool (default true), "voice": optional bool (default
false), "speak_client": optional bool (default false)}`. `voice: true` says the text came off speech recognition: the hub
adds one line to the system prompt telling her names may be misheard
(e.g. *Farina* for *Furina*, with the hub's persona names listed) and that
she must silently assume the closest name instead of commenting, and the
stored user message carries `voice: true` (🎤 on the web page). Clients on
older hubs may send it anyway — the field is simply ignored there.
`speak_client: true` says the SENDER will speak this reply itself (the
embodied desktop client): `spotify_play` then queues its start instead of
playing during the turn, and the ChatResult gains `music_after_speech`
(see *Spotify — music after her speech*). Timer-fired turns defer too
whenever a desktop client is online, without any request field.

**`conversation_id`** (optional, docs/WEBCHAT.md, see *Conversations*):
absent = the turn runs in the persona's **Main** chat `main-<persona>`
exactly as before (desktop and Show need no change). Present = the turn
runs in that conversation with ITS persona: a `persona` field naming a
different persona answers `422` (switch a chat's persona with `PATCH
/api/conversations/{id}`), an unknown id `404`. The persona-switch phrase
("switch to X") only acts in Main chats / bodies without
`conversation_id`; inside a web chat it is ordinary text. A turn in a
non-Main chat gets hub tools only (no client tools, no body block). The
ChatResult gains `conversation_id` on every turn.

```json
{
  "reply": "It is 21 C and sunny in Tokyo today, senpai.",
  "speech": "It is 21 C and sunny in Tokyo today, senpai.",
  "persona": "riko",
  "switched": false,
  "emotion": "happy",
  "actions": [{"name": "wave", "at": 0.0}],
  "tools_used": [{"tool": "web_search", "label": "searching the web for “tokyo weather”"}],
  "memory_writes": [{"id": 7, "text": "User's cat is called Miso"}],
  "timers_set": [{"id": 3, "label": "stretch",
                  "due_at_local": "2026-11-05T12:30:00+00:00", "asked": false}],
  "message_ids": [41, 42],
  "audio_url": "/api/messages/42/audio",
  "audio_stream_url": "/api/messages/42/audio/stream",
  "state_version": 17
}
```

Two outcomes:

1. **Switch command** (see below): `switched: true`, `reply` is the target's
   greeting, `message_ids: []`, `emotion: null`, `tools_used: []` — **nothing
   is stored** and the target becomes active (which bumps `state.version`).
   `speech` is that greeting's spoken text (see below).
   `audio_url` points at the greeting WAV:
   `/api/personas/<id>/greeting/audio?v=<voice_version>`; a switch result
   has **no** `audio_stream_url` key (greetings are not streamed).
   `actions` is `[{"name": "wave", "at": 0.0}]` when the target persona is
   `embodied` and the online body set has `wave` (see *Body actions*), else
   `[]`.
2. **Normal turn**: the hub builds the **stable system prefix** (persona
   prompt, emotion/appearance rules, tool-usage rules, MCP prompts, home
   location) + last <max_history> stored messages + a **volatile system
   block** (body/presence lines, the clock, per-turn hints, retrieved
   memories, pre-fetch results — + the speech-recognition line when
   `voice: true`) + your text (see *Prompt cache layout*), runs the
   model (possibly through the tool loop — see *Tools*), strips any emotion
   tag and action tags, then stores your message and the clean reply (both
   with your `source`, the assistant one with `emotion` + `actions` +
   `tools_used`) and returns both ids. `audio_url` is
   `/api/messages/<assistant_id>/audio` and `audio_stream_url` is
   `/api/messages/<assistant_id>/audio/stream` (see *GET
   /api/messages/{id}/audio/stream*).

`emotion` is the parsed emotion id (`neutral` when the persona has `emotes`
off or the model gave no/unknown tag) — drive your VRM expression from it,
the raw `[tag]` is **never** in `reply` (see *Emotion tags*). `actions` is
**always present**, `[]` when the turn did not act; on tool-loop turns it
comes from the **final** reply only (see *Body actions*). `tools_used` is
`[]` when no tools ran; `memory_writes` is likewise **always present** and
lists the long-term facts this turn saved with `remember`
(`[{id, text}]`) — render it as a "remembered" chip on the reply (see
*Memory*). `timers_set` is likewise **always present** and lists the timers
this turn created (`[{id, label, due_at_local, asked}]`, see *Timers*):
`asked: true` marks the hub's asked-for fallback timer — created because the
owner explicitly asked for one and the model answered without calling the
tool. A switch's ChatResult carries `timers_set: []`. While a turn runs you
can watch live progress on
`GET /api/events` (see *Events*). A turn that uses tools can take noticeably
longer than a plain one (each tool step is another model call): keep your
chat timeout generous (minutes, not seconds).

`speech` is what she **says**; `reply` is what she **shows**. The hub
synthesizes its audio from `speech`, not `reply`: URLs dropped (markdown
links keep only their label), bare website names and email addresses dropped
(`docs.godotengine.org`, `you@example.com` — while version numbers like
`3.10.2`, file names like `config.yaml`, abbreviations like `e.g.`, and tech
names like `Node.js`/`ASP.NET` stay), code blocks and inline code dropped,
markdown furniture and emoji dropped, source citations like `[1]` dropped.
**Every prose paragraph is spoken** — a multi-paragraph answer is spoken in
full, not just its first paragraph. What gets dropped instead are the
details blocks, wherever they sit: paragraphs that are only links or link
intros ("Docs at X:"), bullet/numbered lists of links, "Sources:"/"Links:"
sections, markdown tables and images. Prose bullet lists ARE spoken (markers
removed). The whole spoken text is capped at **2500 characters**, cut at a
sentence end (Breeze splits long text itself on sentence boundaries —
`split_chars`, default 600, docs/VOICE.md and `hub/voice.py` — so the hub
sends one request; the cap is there because a wall of prose is not a spoken
answer (docs/TOOLS.md A: links and sources go after a blank line, they are
shown, not spoken).
A reply whose paragraphs were all links/details speaks a short fallback line
("I put the link on screen."). The rule set is versioned (the hub's audio
cache keys on it); clients that run their own TTS (`tts: openai/sovits/fish`)
must speak `speech` — never `reply` — or apply the identical cleaner
(`riko/speech.py`). Display `reply` in full: links stay visible. Roleplay
stage directions are NOT spoken (`*glances up through her bangs*`,
`(sighs)`, clause-start `[looks away]` vanish from `speech`; one-word
emphasis like `*everything*` is spoken without its marks — docs/VOICE.md
"Stage directions"). A reply that is ONLY a stage direction has `speech:
""` and `audio_url: null`: she gestures, stays silent, the bubble shows
the direction; a direct audio GET of such a message answers `409`.

`audio_url` is `null` when `speak: false`, when TTS is off/unconfigured,
when that persona's `voice.mode` is `off`, or when the reply speaks
nothing (emote-only, as above). `audio_stream_url` is `null` exactly when
`audio_url` is `null` (older hubs omit it: treat a missing key as null).
**The chat never waits for
speech** — synthesis happens lazily on the first audio fetch (see *Voice &
audio*), so fetch it only if you actually play it.

`persona` (optional) answers with that persona **without** switching the
active one. Errors: `422` empty `text`; `404` unknown persona; `503 {"detail":
"LLM not configured"}`; `502 {"detail": "<reason>"}` when the LLM call fails —
**in that case nothing was stored** and your send can be retried safely.
Chats are serialised hub-side (one LLM turn at a time); concurrent requests
queue, so set a generous client timeout (the LLM may think for up to a
minute).

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"text":"hi","source":"android"}' $HUB/api/chat
```

#### Prompt cache layout

The chat prompt is laid out so consecutive turns share the longest possible
**byte-identical prefix** — LLM servers cache on content, so a byte that
changes early invalidates everything after it. (The owner-facing lesson:
"she takes quite a while to respond" was a ~30k-token cold prefill every
turn, `ttft` 40-50 s):

1. `messages[0]`, role `system` — **STABLE**: persona prompt, emote rules,
   appearance line, tool-usage rules, MCP server prompts, the homelab pack
   line, the owner's location. Nothing that changes between turns: the
   date/time line deliberately does **not** live here (it lives in
   `time_prompt()`, below), and neither does the presence/body block.
   Online **client** tool names are also deliberately absent (HA1): they
   are device-scoped, and enumerating them here made the prefix differ
   between a source-less prewarm and the scoped real turn — the divergence
   sat ~150 tokens into `messages[0]` and radiance's 2048-token first cache
   block died whole (live 16:57: prewarm `cache 8192`, real turn 15 s later
   `cache 0`). They ride the volatile block instead (3).
2. the **history window**: the rolling-summary line (once M2 memory
   summarizes older turns) plus the last
   `min(memory.recent_messages, llm.max_history)` stored messages
   (default 16), oldest first — grows one pair per turn; the store keeps
   up to `<llm.max_history>` and everything older than that stays cached
   from the previous turn.
3. one more `system` message — **VOLATILE**: body/presence block and its
   request hints, the online **client**-tool enumeration for the device
   this turn rides (`client_tools_prompt()`, HA1 — see 1), timer/voice/
   workspace/read hints, the retrieved-memory block, weather/workspace/read
   pre-act results, and the local-time line. Dropped entirely when empty.
4. your user message.

`GET /api/prompt/breakdown?persona=&source=` answers the size of what the
NEXT turn would send: `stable_prefix.blocks[]` (label, chars, est_tokens),
`history` (the window the turn ACTUALLY sends — count/chars per role,
`window_size`, `summary_chars`, and the raw `llm.max_history` store fetch
as subordinate `raw_store_slice`), `tools` (count/chars grouped by pack:
`hub:<group>`, `client:<id>`, `mcp:<server>`, `mcp:homeassistant:meta` for
the compact meta-tools) — `est_tokens ≈ chars/4`; the LLM
server's tokenizer is the authority. `mcp_gating.packs[]` shows which MCP
packs the next turn offers and why (see *Tool-pack gating*); `&text=<msg>`
simulates that message as the newest user message. Read-only, sends nothing.

Why it matters for **radiance** (the self-hosted server, stilldeadcode/
radiance): its prefix cache is content-hashed and LRU-managed and the
server deliberately exposes **no cache-slot controls** — `user`,
`metadata`, `prompt_cache_key`, `cache_prompt` and `id_slot` are listed
`kInert` in `core/server/oai.cpp` ("this server caches and speculates on
its own terms"), and `session_id` is accepted only as a **log/dashboard
label** (`core/rad_core.h`: "A label for the…"). Nothing per-client pins a
prefix resident; `--prefix-cache-ttl` (VRAM grace for idle conversations)
and `--prefix-cache-mib` (host-RAM tier for finished ones) are the only
residence knobs, and `priority` is honoured for **scheduling only**. So:
keep the prefix byte-stable (above), warm it before the turn (below), and
let eviction be a sizing question for those two radiance flags.

#### Chat prewarm

`POST /api/chat/prewarm` → `202 {"status":"accepted","persona":id}`

Body: `{"persona": optional id (default: the active one), "source":
optional client tag (default ""), "reason": optional log tag (≤32 chars)}`.
`404` unknown persona, `401` without auth like everything else.

Fire this the moment your **wake word fires** (or capture starts): the
seconds of recording + ASR are exactly the lead time a cold ~30k-token
prefix needs. In the background the hub sends the **same stable prefix the
next real turn will lead with** — `build_stable_system` + the same history
window + the same tools array (built by the same code path, so it is
byte-identical, not "similar"), closed by one neutral `(·)` user line,
`max_tokens=1`, answer discarded. The server prefills it and publishes the
prefix into its cache; the real turn then starts warm. Guarantees:

* **never stored, never spoken** — nothing enters history, no TTS, no
  events; the ChatResult path is untouched;
* **debounced per persona**: a warm that started in the last 60 s, or one
  still in flight, makes the next call a cheap no-op (the 202 still
  returns — devices should not think about this);
* **never delays a real turn**: while a chat turn holds the persona lock
  the warm is skipped;
* **never loads a model**: with `model: "auto"` against a radiance fleet
  whose models are all parked/cold the warm is skipped (202 still returns,
  nothing hits `/v1/chat/completions`) — logged
  `[prewarm] persona=… reason=… skipped: no resident model`
  (docs/MODEL_AUTO.md);
* logged with its token numbers: `[prewarm] persona=… reason=… tools=N
  prompt_tokens=… cached_tokens=… ms=…` — the radiance log's matching
  `done … prompt=… (cache …) ttft=…` line shows the cache effect.
* **pass the `source` of the device you expect the next turn from** — the
  only remaining scope difference between a prewarm and a real turn is the
  client-tool tail at the END of the tools array (see *Prompt cache
  layout*). Same `source`: the real turn is byte-identical to the warmed
  prefix. No `source`: everything up to the client tools still hits.
* `llm.debug_prompt_hash: true` (settings, off by default) adds one line
  per LLM call — `[llm-prompt] <kind> msg0_sha=<12 hex> tools_sha=<12 hex>
  tools=N msgs=N` — hashes of `messages[0]` content and of the tools array
  JSON, never prompt content. A prewarm line and the next real-turn line
  with the SAME hashes prove the wiring is warm; different hashes localize
  the divergence to system text vs tools array straight from the log.

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"source":"android"}' $HUB/api/chat/prewarm
```

#### Weather pre-fetch

When the user message is a weather question (deterministic conservative
matcher in `hub/intents.py`: today/now/tomorrow/tonight/this week/weekend,
"is it going to rain", "do I need a coat/umbrella", "how hot/cold is it",
"what's it like outside", "weather in <place>", "forecast" — but **not**
idioms ("under the weather", "weather the storm"), past weather, questions
*about* the weather tool, or timer/reminder asks), the hub calls the weather
tool **itself before the LLM** and injects the compact result into the
system prompt:

> `Live weather data (fetched just now for <place>): {…}. Answer from this;
> do not call the weather tool again unless they ask about another place.`

The place is the one named in the message (geocoded like the tool does) or
the saved location; horizon: 1 day today, 2 for tomorrow, up to 7 for
week/weekend, hourly added for tonight/"later". Units follow
`tools.units` + overrides exactly like the tool. The pre-fetch is logged in
the tools log (`approval: "auto (hub pre-fetch)"`) and surfaces in
`tools_used` as `{"tool": "weather", "label": "checking the weather in
<place>", "source": "hub", "auto": true}` so the chip/progress show it.
Weather answers then cost **one** LLM round-trip. Skipped when the weather
permission is `never` (with tools enabled). If the pre-fetch fails (bad
place, upstream down, no location saved) the turn falls back to normal tool
behaviour plus a hint to *call the weather tool* — never an invented answer.

#### Workspace pre-act

When the user message imperatively asks to change workspace (deterministic
conservative matcher in `hub/intents.py`: `switch to workspace 4`, `go to
desktop 2`, `change to virtual desktop 3`, `switch to workspace gaming`,
`switch to the coding desktop`, each with an optional `on|to the <screen>
screen`, plus the softeners an owner types), **and** an online client offers
`desktop__switch_workspace` with permission != `never`, the hub performs the
switch **itself before the LLM**: one `switch_workspace` call down the
existing client-tool channel (`workspace` = the number or name, `monitor` =
the screen phrase when one was named), permission **always** for it (owner
decision 2026-11-05, same as the tool itself), same wait semantics as the
tool loop. The result is injected into the system prompt:

> `You just switched the owner's screen to workspace 4 via the desktop
> tool. Result: {…}. Confirm briefly in character; if the result is an
> error, say what failed. Do not call switch_workspace again for this
> request.`

Speech-aware targets (`normalize_workspace_text`, shared with the action
guard below): number words `one`..`twenty`, ordinals (`the first workspace`
-> `1`), and the Whisper homophones `won/to/too/for/ate` **only directly
after** the workspace/desktop keyword at the end of the ask (`switch to
workspace won` -> `1`); leading fillers/conjunctions (`and`, `now`, `ok`,
`right`, `so`, `then`, `please`, `could you`…), a leading vocative (any
`Name,` prefix or the active persona's name) and trailing `please/now/for
me` are stripped, so `And switch to workspace one.` pre-acts workspace `1`.

If the client tool errors, the block carries the error instead and she
reports what failed. The call is logged in the tools log
(`approval: "auto (hub pre-act)"`) and surfaces in `tools_used` as
`{"tool": "desktop__switch_workspace", "label": "switching to workspace 4",
"source": "client", "auto": true, "args": {"workspace": "4"}}`; the `args`
(also present on model-called entries) are what a later repeat replays. The
pre-act counts as this turn's tool call, so the action guards stay silent.
Skipped on timer-fired turns, when no client offers the tool, or when its
permission is `never` — then the normal tool path plus the guards apply. The
bare `switch to 4` (no workspace/desktop word) pre-acts **only** when the
previous assistant turn in this persona chat called `switch_workspace`;
vague targets (`switch to the other desktop`) and questions (`what workspace
am I on?`) never pre-act.

**Repeat.** When the previous assistant turn switched a workspace, a bare
repeat ask (`try that again`, `again`, `do it again`, `once more`, `retry`,
`one more time`, …) re-runs the **same** `switch_workspace` pre-act with the
**same args** (monitor included) from that turn's `tools_used` entry. A
repeat without a prior switch turn is ordinary chat; `say that again` and
messages carrying their own target never match.

**Complaint read.** When the previous assistant turn switched a workspace
and the owner says it did not show (`it isn't`, `it didn't`, `nothing
happened`, `it's not showing`, `still on`, `didn't switch`, `no it didn't`,
…), the hub pre-acts a **READ** instead: one `desktop_monitors` call (or
`desktop_focused` when no client offers monitors, read/always) down the
client-tool channel, logged like the pre-act (`auto (hub pre-act)`,
`tools_used` label `checking the desktop state`), and injects:

> `The owner says the switch didn't show. Current state from the desktop:
> {…compact JSON…}. Report this honestly; if it differs from what you
> claimed, apologise and offer to retry. Never claim a tool result you
> didn't receive.`

The hub never re-switches behind his back here; a failed read injects the
error and tells her to say she could not check.

#### Promised-action guard

If a chat turn ends with **no tool call** while tools were offered, and the
final reply merely *announces* an action (`let me check`, `I'll check/look/
search/find`, `checking (it|that) now`, `one moment`, `give me a sec(ond)`,
`hold on`, `let me look that up`, `I'll set (a|that) timer`, … — conservative
list, case-insensitive, final reply only), the hub re-runs the model **once**
in the same turn with an extra assistant+system nudge ("You said you would
check but didn't call a tool. Call the appropriate tool now, then answer.")
and replaces the announced-only reply with the real one. The discarded reply
is never stored and never spoken. Cap: one retry per turn; skipped when a
tool ran, when the reply announces nothing, when tools are off, or when the
server rejected tools. The hub log records
`[turn] nudged: promised action without a tool call persona=<id>`.

#### Claimed-action guard

The past-tense twin of the guard above: the owner *asks* for a tool-backed
action and the reply **claims it is already done** without any tool call in
the turn (live case: `Try to switch to 4.` → `Done — Hyprland confirms
you're on workspace 4 now`, tools log empty). Two conservative matchers in
`hub/intents.py` must both hit on a turn with **no tool call** while tools
were offered (and the server did not reject them):

* `detect_action_request(user text)` — an **imperative** request for one of
  the tool-backed action kinds: switch/go to workspace|desktop N (incl. bare
  `switch to 4`, number words and ordinals: `And switch to workspace one.`),
  open/launch an app, focus/bring up a window, turn/toggle a device on/off,
  set a timer / `remind me`, **play music** (`play X`, `could you play X by
  Y please`, `put on X`, `can you put some X on`, `play my X playlist`,
  `play it here` / `play it on the House` — the refusal twin maps this kind
  to `spotify_play`; mentions and questions like `I played X yesterday` or
  `what's playing?` never match). The message goes through the same
  `normalize_workspace_text` as the pre-act, so filler-prefixed and
  word-number asks the pre-act catches, the guard catches too. Questions
  *about* such an action (`what workspace am I on?`, `did you open Firefox?`),
  past mentions and plain chat never match.
* `claims_completed_action(final reply)` — the reply claims completion
  (`done`, `switched`, `opened`, `launched`, `you're on workspace …`, `it's
  up`, `turned on`, `timer set`, `there you go`, …) **or that music is
  playing/queued/started** (`is now playing`, `is playing on`, `spinning`,
  `queued up`, `starts right after`, `up next`, `dropping it on`, `firing
  it up`, … — live case 2026-11-18: `Could you play You Oughta Know by
  Alanis Morissette please?` failed on an offline player, the retry turn
  called no tool and announced `"You Oughta Know" … is now playing on
  Riko`; nothing played).

On a hit the hub re-runs the model **once** in the same turn with the nudge
"You claimed to do it but called no tool. Call the right tool now; never
claim an action you didn't perform." and replaces the false reply, which is
never stored and never spoken. The two guards **share the one-retry-per-turn
cap** (the promise check runs first). Skipped on timer-fired turns — their
"user" message is the timer prompt and the deterministic timer fallback
already covers timer claims. The hub log records
`[turn] nudged: claimed a completed action without a tool call persona=<id>`.
The tools system-prompt block additionally carries the permanent rule:
*"Only say you did something after the tool result confirms it; if a tool
fails, say what failed. Never suggest the owner press keys for you when a
tool exists for it."*

**Refusal twin.** The same zero-tool-call turn is also checked against
`refuses_tool_backed_action(final reply)`: a refusal of the requested action
(`I can't`, `I'm unable to`, `no way to`, `press Super+4`, `you'll have to
press`, … — live case: `Switch to Workspace 4.` → "…I have no way to
actually press Super+4"). It fires only when the *matching* tool was offered
this turn — the kind from `detect_action_request_kind` must map to an
offered name (`…__switch_workspace`, `…__open_app`, `…__focus_window`,
Home Assistant / smart-home tools for device asks, `timer`) — and re-runs
the model once with "You have a tool for this; call it instead of refusing."
same shared cap, same discard rules; the hub log records
`[turn] nudged: refused a request a tool could serve persona=<id>`.

**Hallucinated-tool-talk twin.** The same zero-tool-call turn is also
checked against `claims_tool_evidence(final reply)`: a reply that CITES
tool results the turn never got (`my tools…`, `the tool says/insists/
confirms`, `Hyprland confirms`, `it confirms`, `according to the desktop`
— live case: `Unfortunately, it isn't.` → "my tools insist workspace 1 is
showing", tools log empty). It re-runs the model once with "You called no
tool this turn; don't cite tool results you didn't get. Call the tool or
say you don't know." — same shared cap (promise → claim → refusal →
tool-talk, first hit wins), same discard rules; the hub log records
`[turn] nudged: cited tool results without a tool call persona=<id>`.

#### Retry-after-failure replay

The owner fixes the blocker and asks again in one breath (`I've started the
player, do it here please.`, `it's on now, try again`, `ok do it now`, `go
ahead`, `try that again`, `on the desktop please`). When the **previous
assistant turn of this persona chat** has a FAILED tool call in its
`tools_used` trace (an entry with `error` set) and the WHOLE message is an
acknowledge-the-blocker clause plus a short do-it-again ask
(`hub/intents.detect_retry_followup`), the hub **replays that stored call
itself** with the args saved in the failed entry — before the model writes
her reply — and injects the real result (or the real error when it fails
again) as a system message, so she describes what actually happened instead
of announcing a playback that never started (live case 2026-11-18). The
replay is logged and traced exactly like the workspace repeat: tool log
`approval: "auto (hub pre-act)"`, and the ChatResult/`turn_finished`
`tools_used` carries the chip first with `auto: true` and label
`retrying …`. A `spotify_play` replay runs through the same deferred-start
logic (`speak_client` → `music_after_speech` on the reply, docs/SOLOIST.md).
Location hints in the follow-up retarget ONLY tools that have a `device`
argument and only when the name is resolvable: `here` / `on the desktop` =
the fixed desktop player (Spotify settings `device_name`, default `Riko`);
`on the <word>` = a **known** Spotify device (unique exact/substring name
match, else the stored args stay). Deferred asks (`do it later`), fresh
asks (`play something else`), timer-fired turns and turns without a failed
previous call never replay. The hub log records
`[turn] retry-after-failure persona=<id> tool=<name> ok=<bool> ms=<n>`.

**Replay gate (never bypass approvals).** `go ahead` is exactly what people
say to APPROVE an action, so the hub only ever replays when all three hold
(`hub/server.py`, `RETRY_REPLAY_SAFE_TOOLS`):

* the failed call's tool is on the **allow-list** — the hub-source Spotify
  playback/control tools `spotify_play`, `spotify_control`,
  `spotify_transfer`, `spotify_like_current` (safe, idempotent, failures
  typically environmental). Client tools (`run_command`, `typing`,
  `switch_workspace`, …) and MCP tools (Home Assistant `call_action`, …)
  are **never** replayed pre-LLM; their retry goes through the normal model
  path, where the tool's own permission applies;
* the tool's **current effective permission** (the same `permission_for`
  the tool loop uses, settings map included) is `always`. `ask` or `never`
  ⇒ no replay — the hub never assumes the approval and never dispatches
  with `needs_approval=False`; the model path re-asks normally instead;
* the failure was **not a refusal**: error text matching approval denial /
  approval timeout / permission block (`did not approve`, `denied this
  action`, `not approved`, `no approval within …`, `permission: never`)
  means the owner or the rules said no — a decision, not a blocker — and
  is never second-guessed by a replay.

Skipped replays log `[turn] retry-after-failure skipped persona=<id>
tool=<name>: …` and the turn continues as a plain model turn (the
claimed-action guard still keeps her from announcing a success she did not
perform).

#### Cut-off reply guard

Some template builds end the stream after a couple of words with
`finish_reason: stop` (live case: qwen4exp on vLLM with
`llm.extra_body.chat_template_kwargs.enable_thinking: false` — replies like
`Oh! Then`, `Right away`, or empty; the empty one then made breeze-tts fail
with `HTTP 400 input is required`). The guard lives in `hub/brain.py` and
applies to every final answer (chat and chat_tools, tool-call turns
excluded): the cleaned reply (leading `[happy]`-style tags not counted) is
judged cut off when it is empty/whitespace-only with `finish` other than
`length`, OR `finish` is `stop`/`length` and the reply is under 4 words or
under 25 chars without terminal punctuation (`. ! ? …`, optional closing
quote/bracket after them, or a closing emoji), OR `finish` is `length` and
the reply does not end on terminal punctuation. A cut-off reply gets **one**
retry on the same messages (shared budget with the token-doubling retry for
empty `length` replies — never more than one second attempt). If the first
attempt set `enable_thinking: false`, the retry **drops that key** so the
model may think again (`reasoning_effort` and every other passthrough key
are kept). The retry wins when it is non-empty and either ends on terminal
punctuation or is longer; otherwise the longer of the two is kept. If both
attempts stay empty, `chat` answers with the placeholder
`"...sorry senpai, I lost my train of thought."`.

Server-side floor (`POST /api/chat`): after emotion/action stripping the
stored `reply` is never empty, and neither is `speech` for a worded reply —
a wordless reply is replaced by the same placeholder, so an audio route can
never hand `''` to Breeze (`breeze-tts HTTP 400 input is required`). The one
deliberate exception: a reply that is ONLY a roleplay stage direction keeps
`speech: ""` and gets `audio_url: null` (silence, docs/VOICE.md "Stage
directions"). The log
records `[hub-brain] reply looked cut off (<n> chars, finish=<f>); retrying
once` and, on the server, `empty reply persona=<id>; storing the
empty-reply placeholder`.

#### Runaway reply guard (RG1, docs/RUNAWAY_GUARD.md)

A degenerate reply — looping gibberish, an answer that never ends, one very
long attempt — is stopped mid-stream by `hub/runaway.py` (pure detectors,
thresholds in `llm.runaway_guard`, merged like every other llm setting;
blank field on the settings page = default). Four trips, each with a reason
id stored as `meta.runaway.reason`:

- `loop` — judged once 600 chars are buffered, in a rolling window of the
  last 8000 chars, when ANY of: the last 100 chars of the window occur
  (overlapping count, including the tail itself) at least `loop_repeats`
  (default 6) times within the window — the primary test, catching
  long-period loops up to ~1300-char cycles while structured replies score
  1-3 on it; OR an 8..200-char substring repeats back-to-back at least
  `loop_repeats` times at the tail; OR the last 4000 chars compress worse
  than `loop_ratio` (default 16.0, zlib) — a backstop only, since
  structured replies measure up to ~9.5 on it while true loops measure
  23-28. The recurrence/ratio scans run at most once per 200 newly fed
  content chars. A tail of identical complete sentences is NOT exempt — N
  copies of one sentence is the runaway loop shape itself, so it trips.
  Realistic long replies (markdown lists, tables, fenced code with repeated
  lines, `Sources:` lists, prose, 400-row price tables, hourly forecast
  lists) never trip it — pinned by tests.
- `content_ceiling` — the answer passes `max_reply_chars` (default 24000).
  Streamed tool-call argument deltas count toward this ceiling too (the
  loop detector never runs on arguments — JSON is legitimately repetitive).
- `reasoning_ceiling` — hidden thinking passes `max_reasoning_chars`
  (default 60000).
- `wall_time` — the attempt runs past `max_attempt_seconds` (default 240)
  after the first chunk.

On trip the stream is closed, the trip is logged
(`[hub-brain] runaway guard tripped: <reason> after <n> chars / <s> s`), and
`RunawayReply` propagates with **no retry** (the doubling and cut-off
retries also skip a `finish=length` reply whose text already loops). The
server stores the hub's plain notice
(`"Sorry, my reply went off the rails, so I stopped it. Could you ask me
again?"`) as the assistant row with `meta.runaway = {reason, chars, seconds,
model}`; the degenerate text is stored nowhere. Web chat: the partial bubble
is replaced by the notice over the existing `replace` SSE event, and `done`
carries the same notice as `reply`. Settings: `PUT /api/settings` with
`llm.runaway_guard` validates each key (bounds: ratio 1..64, repeats 2..100,
chars 500..500000 / 500..1000000, seconds 5..3600; unknown keys and wrong
types are 422; a `null` value removes the override).


### GET /api/geocode

Keyless proxy for the Open-Meteo geocoder (5 s timeout, 10-min cache) that
backs the Settings **Location** picker:

```bash
curl -s -H "$AUTH" '$HUB/api/geocode?q=Gloucester%2C%20UK'
# {"results": [{"name": "Gloucester", "latitude": 51.86772, "longitude": -2.24435,
#               "country": "United Kingdom", "country_code": "GB",
#               "admin1": "England", "timezone": "Europe/London"}, … up to 5]}
```

`422` without `q`, `502` when the geocoder is unreachable. The picked entry
is what the page PUTs as `settings.location`.

### GET /api/settings · PUT /api/settings · POST /api/settings/reset · POST /api/settings/test

`GET` returns the **merged** settings plus where each value came from:

```json
{
  "llm": {"base_url": "http://192.0.2.51:8000/v1", "model": "auto",
          "temperature": 0.8, "max_tokens": 4096, "max_history": 40,
          "reasoning_effort": "", "extra_body": {}, "api_key_set": true,
          "runaway_guard": {"enabled": true, "loop_ratio": 16.0,
                            "loop_repeats": 6, "max_reply_chars": 24000,
                            "max_reasoning_chars": 60000,
                            "max_attempt_seconds": 240}},
  "tts": {"enabled": true, "base_url": "http://breeze-tts:8137",
          "timeout": 120, "parallel_note": ""},
  "tools": {"enabled": true, "max_steps": 8, "max_seconds": 120,
            "max_result_chars": 2000, "fetch_page_max_chars": 4000,
            "turn_budget_chars": 24000,
            "searxng_url": "http://192.0.2.101:8989",
            "allow_private_fetch": false, "units": "auto",
            "units_temperature": "", "units_wind": "mph", "units_precipitation": "",
            "permissions": {"desktop__do_thing": "never"}},
  "mcp": {"servers": [{"name": "time", "transport": "stdio", "enabled": true,
                       "command": "uvx", "args": ["mcp-server-time"], "env": {},
                       "tool_permissions": {}, "timeout": 60}]},
  "memory": {"enabled": true, "prompt_budget_tokens": 600,
             "auto_remember": true},
  "timers": {"allow_chaining": false},              // docs/TIMERS.md reviewer additions
  "touch": {"mode": "quiet", "cooldown_s": 45, "max_per_10min": 4},   // docs/TOUCH.md
  "reading": {"max_upload_mb": 512},                   // docs/READ_ALOUD.md
  "animations": {"auto_keep": false},                                 // docs/SELF_ANIMATION.md
  "motion": {"configured": true, "healthy": true},  // riko-motion (Round M2): READ-ONLY
               // state; env-driven, the key is never returned here
  "switch_phrases": ["switch to", "change to", "become", "persona",
                     "talk to", "i want to talk to"],
  "timezone": "",                                  // saved override, "" = server zone
  "timezone_source": "default",                    // docs/TIMERS.md: timers + spoken times
  "location": {"name": "Gloucester", "latitude": 51.86772, "longitude": -2.24435,
               "timezone": "Europe/London", "country": "United Kingdom",
               "country_code": "GB",
               "admin1": "England"},               // Weather: the picked place ({} / {name:""} = none)
  "location_source": {"name": "saved", "latitude": "saved", "timezone": "saved",
                      "...": "saved | env | default"},   // "env" = the RIKO_LOCATION default
  "units_effective": {"preset": "uk", "temperature": "°C", "wind": "mph",
                      "precipitation": "mm"},      // Weather: the units resolved right now
  "defaults": {"llm": {"base_url": "http://192.0.2.51:8000/v1", "model": "auto",
                       "temperature": 0.8, "max_tokens": 4096, "max_history": 40,
                       "reasoning_effort": "", "extra_body": {}, "api_key_set": true,
                       "runaway_guard": {"enabled": true, "loop_ratio": 16.0,
                                         "loop_repeats": 6, "max_reply_chars": 24000,
                                         "max_reasoning_chars": 60000,
                                         "max_attempt_seconds": 240}},
               "tts": {"enabled": true, "base_url": "http://breeze-tts:8137",
                       "timeout": 120, "parallel_note": ""},
               "tools": {"enabled": true, "max_steps": 8, "max_seconds": 120,
                         "max_result_chars": 2000, "fetch_page_max_chars": 4000,
                         "turn_budget_chars": 24000, "searxng_url": "",
                         "allow_private_fetch": false, "units": "auto",
                         "units_temperature": "", "units_wind": "",
                         "units_precipitation": "",
                         "permissions": {}},
               "mcp": {"servers": []},
               "memory": {"enabled": true, "prompt_budget_tokens": 600,
                          "auto_remember": true},
               "timers": {"allow_chaining": false},
               "switch_phrases": ["switch to", "..."],
               "timezone": "Europe/London",
               "location": {"name": ""}},          // RIKO_LOCATION env default (name only)
  "llm_source": {"base_url": "saved", "model": "default", "api_key": "default",
                 "temperature": "default", "...": "...", "switch_phrases": "default"},
  "tts_source": {"base_url": "default", "enabled": "default", "...": "..."},
  "tools_source": {"enabled": "default", "searxng_url": "saved", "...": "..."},
  "mcp_source": {"servers": "saved"},
  "memory_source": {"enabled": "default", "prompt_budget_tokens": "default",
                    "auto_remember": "saved"},
  "timers_source": {"allow_chaining": "saved"},
  "animations_source": {"auto_keep": "default"},
  "touch_source": {"mode": "default", "cooldown_s": "default",
                   "max_per_10min": "default"},       // docs/TOUCH.md
  "reading_source": {"max_upload_mb": "default"}      // docs/READ_ALOUD.md
}
```

`defaults.llm` is the built-in default overlaid with the `RIKO_LLM_*` env the
server started with; `defaults.tts` likewise with `RIKO_TTS_BASE_URL` /
`RIKO_TTS_ENABLED`; `llm_source` / `tts_source` say per field whether the
effective value is `"saved"` (via PUT) or `"default"`. The API key is
**write-only** — only `api_key_set` is ever returned.

`PUT` takes a partial body — send only what you changed:

```bash
curl -s -X PUT -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"llm":{"temperature":0.7,"api_key":"sk-secret"}}' $HUB/api/settings
```

Semantics (made so a careless form save cannot break the hub):

- **Blank = unset, never an override.** Sending `""` (or whitespace) for
  `base_url`, `model` or `reasoning_effort` **deletes the saved override**, so
  the default applies again (`model` then resolves to `RIKO_LLM_MODEL` or
  `"auto"`). A blank `base_url` can therefore never shadow the env default.
- **`llm.api_key` only changes on a non-empty value.** An empty or absent
  `api_key` leaves the stored key untouched (no accidental wipe, no
  autofill-induced override). `"clear_api_key": true` inside `llm` removes the
  stored key so the `RIKO_LLM_API_KEY` env default applies again — there is no
  way to force a keyless LLM over an env default (not needed).
- **`switch_phrases: []` resets to the defaults**, it does not disable phrase
  switching (a persona's keywords and name still switch on their own either
  way). Any non-empty list replaces the defaults.
- **The `tts` block follows the same rules**: blank `base_url` deletes the
  saved override so `RIKO_TTS_BASE_URL` applies again (an empty default
  means voice is off everywhere); `enabled` is a plain boolean; `timeout` ≥ 1;
  only `base_url` and `parallel_note` blank back to defaults. Voice is on
  only when `enabled` is true **and** a base URL resolves.
- **The `tools` block** (see *Tools*): blank `searxng_url` deletes the saved
  override so `RIKO_SEARXNG_URL` applies again. `enabled` /
  `allow_private_fetch` are booleans; `max_steps` 1–32, `max_seconds` 5–600,
  `max_result_chars` 500–100000, `fetch_page_max_chars` 500–100000 and
  `turn_budget_chars` 2000–400000 (out of range → `422`). `permissions` **is
  replaced wholesale** when sent: `{tool_name: "always" | "ask" | "never"}`,
  and a `null` value for one name removes that explicit override (back to
  the risk-based default). `units` is the **Weather unit preset**: `"auto"`
  (default — follows the location's country), `"metric"` (°C · km/h · mm),
  `"uk"` (°C · mph · mm) or `"us"` (°F · mph · in); the legacy `"imperial"`
  is accepted and saved as `"us"`, anything else → `422`, blank = default.
  Per-quantity overrides `units_temperature` (`celsius|fahrenheit`),
  `units_wind` (`kmh|mph|ms|kn`) and `units_precipitation` (`mm|inch`) win
  over the preset; blank = from the preset, invalid → `422`. The resolved
  units go straight into Open-Meteo's own `temperature_unit` /
  `wind_speed_unit` / `precipitation_unit` params (no client-side
  conversion) and the tool result carries a `units` block
  (`{"preset": "uk", "temperature": "°C", "wind": "mph", "precipitation":
  "mm"}`) next to unit-named value keys (`temp_c`, `wind_mph`, …).
  `GET /api/settings` also answers `units_effective` with that same block —
  the page shows it as "currently: °C · mph · mm". `auto` maps countries to
  presets: GB → uk; US, LR, MM → us; everything else (and no location) →
  metric. `units_effective` uses only the SAVED place (GET never geocodes,
  so a lazy `RIKO_LOCATION` env default reads as metric there; the tool
  itself resolves it properly).
- **The `location` block** (Weather): the place the owner picked on the
  Settings page (resolved via `GET /api/geocode`, stored as `{name, latitude,
  longitude, timezone, country, country_code, admin1}`; missing coords or |lat| > 90 /
  |lon| > 180 → `422`). `null`, `{}` or a blank `name` deletes the saved
  place, so the `RIKO_LOCATION` env default (a plain place name, geocoded
  lazily at first use and cached) applies again; with neither, the hub has
  no location and the weather tool asks the model to ask her where they are.
  A saved location also drives the spoken-time line when `timezone` is
  blank (saved zone → location zone → server zone), and the chat prompt
  gains one line — "The user lives in <name> (<admin1>, <country>); use it
  for weather, time and local questions unless they name another place." —
  whenever a location resolves.
- **The `memory` block** (see *Memory*): `enabled` and `auto_remember` are
  booleans; `prompt_budget_tokens` an integer 100–4000 (the cap for the
  "What you remember" prompt block). Missing keys stay at their saved (or
  built-in) values — same blank-field semantics as the other blocks.
- **The `mcp` block** (see *MCP servers*): `servers` **is replaced wholesale**
  when sent (the web page edits one row at a time by PUTting the whole list).
  Per-server `env` / `headers` **values are write-only** like `llm.api_key`:
  `GET` shows only key names and set-flags (`{"TOKEN": true}`); a PUT with a
  blank value for a key that already exists keeps the stored value, a typed
  value replaces it, and omitting the key removes it. Bad server definitions
  (bad name/transport/command/url, duplicate names, `timeout` < 1) → `422`.
- Numbers validate as before: `422` on non-numeric or negative
  temperature/max_tokens/max_history, or non-object `extra_body`.
- **The `touch` block** (docs/TOUCH.md): `mode` is `off | quiet | chatty`
  (default **quiet**), `cooldown_s` 0–3600, `max_per_10min` 0–100 (int).
  Defaults FOLLOW THE MODE when a number is not explicitly saved: quiet (and
  off) → 45 s / 4 spoken per 10 min, chatty → 15 s / 12. `quiet` speaks only
  for `pat`, `tickle` and `release` after a hold over 3 s; `chatty` speaks
  for every kind; `grab`, `action`, `sit` and `stand` never speak in any
  mode. Values are plain (no secrets). The desktop tray's *Touch reactions*
  writes `mode` through this same route, so the web card and the tray can
  never drift apart.
- **The `reading` block** (docs/READ_ALOUD.md): `max_upload_mb` — the cap
  for `POST /api/reading/uploads`, 1–8192 (int), default **512**. Blank =
  unset the override → default. Non-numeric or out of range → `422`.
- **The `animations` block** (docs/SELF_ANIMATION.md): `auto_keep` (bool,
  default **false**). When true, `create_animation` / `adapt_animation`
  results save straight as **kept**, skipping her "keep it?" question.
  Non-boolean → `422`.
- **The `timers` block** (docs/TIMERS.md reviewer additions):
  `allow_chaining` (bool) decides whether a timer-**fired** turn may set
  another timer at all; non-boolean → `422`. Blank = default = `false`.
  Default-overridable with `RIKO_TIMER_ALLOW_CHAINING=1`.

`POST /api/settings/reset` with `{"llm": true, "tts": true, "tools": true,
"memory": true, "mcp": true, "timers": true, "touch": true, "reading": true, "animations": true, "timezone": true, "location": true, "switch_phrases": true}` (each side optional,
`422` if none)
drops the saved overrides so the defaults apply again. Returns the same body
as `GET`.

`POST /api/settings/test` costs one `GET /v1/models` against the currently
merged settings plus one breeze `GET /health`, and returns
`{"ok": true, "model": "<resolved id>", "tts": {"ok": true}}` or
`{"ok": false, "error": "<reason>", "tts": {"ok": false, "error": "<reason>"}}`
(e.g. `"RuntimeError: LLM not configured"`, `"TTS not configured"`, `"TTS
disabled in settings"`; auth failures surface here). Never reveals the key.
For `model: "auto"` the `<resolved id>` is picked with the **turn rules** of
docs/MODEL_AUTO.md: the resident model if one exists (sticky to the last one
used), else the last-used model while still listed, else the first `parked`,
else the first listed — so a settings test, like a real turn, may ask a
radiance fleet to load a model. Prewarm and memory-worker calls never do
(they wait for the owner to load one).

Changing any LLM setting drops the 5-second `model: "auto"` resolution cache
and its sticky last-used id, so the next chat re-resolves from scratch; the
state `version` bumps on every `PUT` and on a `reset` that actually removed
something.

## Memory (long-term facts, docs/WALK_MEMORY.md M)

Beyond the transcript, the hub keeps a small table of **facts** — lasting
things she may need weeks from now ("the user's cat is called Miso"). Three
models-side tools plus owner-side routes and a page tab revolve around it.

**Scopes.** `user` = about the user, shared by every persona.
`persona:<id>` = a private note only that persona ever sees (and it dies with
the persona — `DELETE /api/personas/{id}` removes its notes and publishes a
`memory_changed` for each). Facts carry `id, text, scope, pinned,
source_message_id, created_at, updated_at, last_used_at, use_count`; text is
clamped to one line, ≤500 chars.

**The tools** (`GET /api/tools` lists them; default permission `always`,
editable like any other tool — `never` hides them from the model entirely):

- `remember(text, scope? = "user", pinned? = false)` — stores one fact.
  Near-identical text in the same scope **updates** the existing fact instead
  of duplicating it (response says `"updated": true`). At most 5 facts per
  turn; the turn's saves come back on ChatResult / the assistant message as
  `memory_writes` ("remembered" chip).
- `recall(query, limit? = 5)` — FTS5 keyword search over her scopes
  (`user` + her own notes), ranked; bumps `use_count`. Returns
  `{count, facts: [{id, text, scope, pinned}]}`.
- `forget_fact(id? , text?)` — deletes by id, or by text when it clearly
  matches exactly one fact (exact normalized match wins; a lone search hit
  is also deleted). Ambiguous text returns an error + `candidates` so the
  model can retry with the right id.

**The prompt block.** When memory is enabled, every chat turn gets a
`What you remember` block appended to the system prompt, budget-capped to
`memory.prompt_budget_tokens` (rough char/4 estimate). Ordering: all pinned
facts, then FTS5 matches for the user's current message, then the most
recently used facts; whatever fits keeps its rank, the rest is cut, and the
facts that made it in get their usage bumped. No facts → no block. With
`auto_remember` on, the block also instructs her to call `remember` on her
own when the user shares something lasting; with it off she only saves when
explicitly asked.

Storage note: facts live in the hub SQLite DB with an FTS5 index; on a SQLite
built without FTS5 the store falls back to LIKE search (and backfills the
index if FTS5 appears later).

### GET /api/memory

`?scope=user|persona:<id>` (blank = every scope), `?q=` for FTS-ranked
search, `limit` (1–500, default 200) + `offset` paging. Returns
`{"facts": […], "total": n}` (`query` echoed when `q` is set). `422` on an
unknown scope.

### POST /api/memory → `201`

Add a fact by hand: `{"text": "…", "scope"? , "pinned"?}`. Same dedup as the
`remember` tool — a near-identical fact comes back with `"updated": true`
and the existing id. `422` on empty text or unknown scope.

### PUT /api/memory/{fact_id}

`{"text"? , "pinned"?}` — inline edit / pin toggle from the page. `404`
unknown id, `422` empty text, non-bool `pinned`, or nothing to change.

### DELETE /api/memory/{fact_id} → `204`

Forget one fact (`404` unknown id).

### DELETE /api/memory → `{deleted: n}`

Forget everything. `confirm=yes` is **required** (the page makes the user
type the word first); `scope` picks `all` (default), `user`, or one
persona's notes. Missing confirm → `400`, unknown scope → `404`.

### GET /api/memory/export · POST /api/memory/import

Export: `{"version": 1, "exported_at": …, "facts": [{text, scope, pinned}…]}`.
Import takes that shape (`{"facts": […], "replace"?}`): new ids are
assigned, persona scopes must exist, one bad entry rejects the whole import,
`replace: true` wipes first → `{"imported": n, "replaced": m}`.

## Conversation memory round M2 (docs/CONVERSATION_MEMORY.md)

The chat prompt now sends the **recent window** — the last
`min(memory.recent_messages, llm.max_history)` messages (default 16) —
instead of the raw `max_history` slice. When the open conversation is
longer than the window, the open episode's **rolling summary** rides as a
system message before the window, so summary + window cover the whole open
thread. Query-relevant facts and past-episode summaries reach the turn
through the **recall block** ("What you remember"), ranked hybrid
(semantic cosine over CPU `fastembed` `bge-small-en-v1.5` vectors + FTS5
keyword + small recency/use bonus) and sent as the LAST section of the
post-history volatile system message (see *Prompt cache layout*) — the
stable prefix, pinned facts included, stays byte-identical between turns,
and `POST /api/chat/prewarm` leads with the same window (§ *Chat prewarm*).

A background worker (one per app instance, started only by the real hub)
segments threads into **episodes** at `memory.episode_gap_minutes` gaps,
summarises closed ones oldest-first, keeps the open episode's rolling
summary, extracts lasting facts (≤ 5 per episode, dedup, `source =
episode:<id>:<date>`) and re-embeds stale vectors — throttled, never
during a live turn. Settings live under `memory.*`
(`recent_messages`, `recall_budget_tokens`, `episode_gap_minutes`,
`summaries`, `reflect`, `embedder`; `embedder: "none"` turns vectors off
and recall falls back to FTS5 + recency).

### GET /api/memory/status

`{worker: {running}, episodes: {total, summarised, pending}, backfill:
{running, done, total}, embedder: {model, ready, enabled[, error]}
[, last_error]}` — no secrets, model names only. The web Memory tab
renders this above the Episodes list.

### GET /api/memory/episodes?persona=&limit=&offset= → `{episodes, total}`

Newest-first page of episodes (title, summary, status `open`/`closed`,
timestamps, per-row `error`). `limit` clamps to 1–200; unknown persona →
`422`. `GET /api/memory/episodes/{id}` returns one row (`404` when gone).
Episodes are read-only over HTTP this round — searches go through the
`recall` tool / the recall block (round-M2 deviations are listed in
docs/CONVERSATION_MEMORY.md).

### POST /api/chat/debug-prompt → `{sections, messages, …}`

Body `{text, persona?}` (`text` required → `422`). Reports what a turn
WOULD send: `window_size`, `max_history`, `window_messages` and
`sections` est_tokens per part (`prefix_tokens`, `summary_tokens`,
`window_tokens`, `recall_tokens`, `user_tokens`) plus the `messages` list
the turn leads with (prefix approximation + real window + real recall
block + the probe text). Complements `GET /api/prompt/breakdown` (which
owns the stable-prefix/tools per-block view) — neither sends anything.

```bash
curl -s -H "$AUTH" $HUB/api/memory | jq '.facts[] | [.id, .scope, .text]'
curl -s -X DELETE -H "$AUTH" "$HUB/api/memory?scope=user&confirm=yes"
curl -s -H "$AUTH" $HUB/api/memory/status | jq .episodes
curl -s -H "$AUTH" -H 'content-type: application/json' \
     -d '{"text":"hi"}' $HUB/api/chat/debug-prompt | jq .sections
```

## Conversations (web chat sessions, docs/WEBCHAT.md rounds WC1 + WC3)

Every persona has exactly one **Main** conversation, id `main-<persona_id>`
(`kind: "main"`): it is what `POST /api/chat` without `conversation_id`
and every desktop/Show/timer/touch turn uses, and what `GET /api/history`
shows. The web chat page adds **chats** (`kind: "chat"`, id `c_` + 12
url-safe chars), each with its own verbatim window + rolling summary; facts
and dated episode summaries stay shared (recall labels an episode from
another chat `2026-11-28 evening (chat "TIDAL setup"): …`, from a Main chat
`(main chat)`). A **temporary** chat reads shared memory but never writes
it: no episodes, no reflect facts, no `remember`/`forget_fact` tools, and
`POST /api/history/{id}/remember` on its messages answers `409`.

All routes need the hub key. The same routes answer on the web chat's own
port (`RIKO_CHAT_PORT`, default `8005`; `''`/`0` = off), which forwards
`/api/*` in-process to the hub and serves the chat page at `/` and its
files under `/webchat/…` (no listing, traversal rejected, everything else
`404`).

Conversation object:

```json
{"id": "c_3kF9x_aQ2LmZ", "persona": "riko", "kind": "chat",
 "title": "TIDAL setup", "title_source": "", "temporary": false,
 "archived": false, "pinned": false,
 "created_at": "2026-12-02T10:00:00Z", "updated_at": "2026-12-02T10:05:00Z",
 "last_message_at": "2026-12-02T10:05:00Z",
 "message_count": 4, "preview": "first 120 chars of the newest message"}
```

`title_source`: `""` (untitled, or the quick title: the first user
message's first 48 characters, set on the first turn), `"auto"` (LLM title,
round WC3, see *Auto titles*) or `"owner"` (set by `POST`/`PATCH`; never
overwritten). A Main chat is titled after its persona. Message objects are
the history objects (see *Message*) plus `conversation_id` and
`attachments`: `[]`, or on a user message the attachment objects it was
sent with `[{id, name, kind, mime, size}]` (see *Attachments*).

### GET /api/conversations?archived=0|1&limit=&before= → `{conversations}`

Pinned first, then newest activity (`last_message_at`, else `created_at`)
first. Main chats are always on the first page (no `before`), whatever
their age. `before` = an activity timestamp to page older chats; `limit`
1–500 (default 50); `archived=1` lists archived chats.

### POST /api/conversations → `201` conversation

Body `{persona?, title?, temporary?}`; `persona` defaults to the active
persona (`404` unknown).

### GET /api/conversations/{id} → conversation (`404` unknown)

### PATCH /api/conversations/{id} → conversation

Body `{title?, persona?, temporary?, archived?, pinned?}`. `title` sets
`title_source: "owner"` (empty → `422`). `persona` switches the chat: the
history stays, later replies come from the new persona (`422` unknown
persona). On a Main chat `persona` (to another persona) and
`temporary: true` answer `409`. Toggling `temporary` on deletes nothing
already written; toggling it off lets the memory worker pick the chat up
from then on.

### DELETE /api/conversations/{id} → `204`

Deletes the chat, its messages (and their cached audio), its episodes
(with their embeddings/FTS rows) and cancels its open timers; facts already
extracted stay (Memory tab). A Main chat answers `409` — clear it with
`DELETE /api/history?persona=`.

### GET /api/conversations/{id}/messages?after=&before=&limit= → `{messages, conversation}`

Same paging as `GET /api/history` (oldest → newest; `after=0` = the newest
`limit`; `before=` pages older).

### DELETE /api/conversations/{id}/messages/{message_id} → `204`

Per-message delete scoped to the chat (`404` when the message is not in
it). Publishes `history_changed {persona, ids, op: "deleted",
conversation_id}`.

### POST /api/conversations/{id}/chat → SSE stream

Body `{text, attachments?}`: `attachments` = up to 10 ids uploaded to THIS
chat (`POST …/attachments`; an unknown or another chat's id → `422`). Empty
text is allowed only with attachments (else `422`); unknown chat `404`; an
image attachment while the resolved model can't see images (`GET
/api/conversations/capabilities` `images: false`) → `422` before any LLM
call. The answer is
`Content-Type: text/event-stream`: one JSON object per `data:` line, named
by `event:`, frames separated by a blank line:

```
event: start
data: {"user_message_id": 41, "conversation_id": "c_3kF9x_aQ2LmZ", "persona": "riko"}

: ping

event: tool
data: {"name": "web_search", "label": "searching the web for “tidal api”", "status": "running"}

event: tool
data: {"name": "web_search", "label": "searching the web for “tidal api”", "status": "done"}

event: delta
data: {"text": "Here is "}

event: delta
data: {"text": "what I found."}

event: done
data: {"reply": "Here is what I found.", "speech": "Here is what I found.",
       "emotion": null, "message_ids": [41, 42], "assistant_message_id": 42,
       "tools_used": [{"tool": "web_search", "label": "…", "args": {…}}],
       "conversation_id": "c_3kF9x_aQ2LmZ", "persona": "riko"}
```

(`done` is one line on the wire.)

- `start` — the user message is stored; its id.
- `delta {text}` — reply text as the model writes it, every model round
  (`<think>` blocks hidden). Text of a round that ends in tool calls is
  followed by `tool` events; keep it as "thinking aloud".
- `tool {name, label, status, error?}` — `running`, then `done` or `error`;
  an `error` event carries the failure reason (`error`, ≤500 chars, e.g.
  `unknown tool 'x'`), the same text the stored `tools_used` entry keeps.
- `replace {text}` — set the bubble to `text`: a model retry restarted the
  round, or the hub's guard chain re-ran the reply (`text` may be `""`).
- `done` — the STORED reply is authoritative (emotion/action tags
  stripped); `stopped: true` when the turn was cancelled. `title` is
  present when the chat already has an auto title (`title_source:
  "auto"`); a fresh chat's first auto title arrives a moment later as
  `conversation_changed {id, op: "updated"}` (the memory worker writes it).
- `error {error, code}` — then the stream ends (`502` LLM failure, `503`
  LLM not configured, …); a failed turn leaves no user row behind.
- `: ping` — SSE comment line every 15 s while nothing else was sent.

Closing the request (Stop button / closed tab) cancels the turn between
deltas: what was generated is stored with ` …(stopped)` appended, and no
tool runs after the cancel. Web-chat turns are stored with `source:
"webchat"`, get hub tools only, and their `turn_started`/`turn_finished`
events carry `conversation_id` and `source: "webchat"`. A timer set inside a
web chat fires into that chat; its `turn_finished` has `origin:
"timer_webchat"` (the desktop and the Show only speak `origin: "timer"`).
One turn at a time per conversation (a Main chat shares its persona's
lock).

### POST /api/conversations/{id}/regenerate → SSE stream (WC3)

No body. When the newest row of the chat is an assistant reply directly
after a user message, that reply is deleted and the turn reruns on the same
user message (same id, same attachments; `start.user_message_id` is that
id, `done.message_ids` = `[user id, new reply id]`). When the newest row is
the user message itself (a failed turn), it simply reruns. Otherwise `409`
(empty chat, or the last row is not a reply to a user message). An image
user message while images are off → `422`. Same events as `/chat`.

### POST /api/conversations/{id}/edit → SSE stream (WC3)

Body `{message_id, text, attachments?}`. Only the chat's LAST user message
may be edited (any other row, or an assistant row → `409`; not in this
chat → `404`; non-integer id → `422`). It and every row after it are
deleted, then the turn reruns with the new text as a NEW user message
(new id in `start`). Without `attachments` the message keeps its own;
`attachments: []` drops them.

### Attachments (WC3)

`POST /api/conversations/{id}/attachments` — multipart field `file` →
`201 {id, name, kind: "text"|"image"|"document", mime, size}` (documents add
`chars`, WC4).

- **Images** png / jpeg / webp / gif, ≤ 8 MiB, recognised by their MAGIC
  BYTES (a picture named `.txt` is still an image; a `.png` that is text →
  `422`). `mime` is the sniffed type.
- **Text** ≤ 256 KiB, utf-8 without NUL bytes, extension one of
  `txt md csv tsv json log py js ts yaml yml toml html xml ini sh` (else `415`;
  not utf-8 → `422`; too large → `413`).
- **Documents (WC4)** ≤ 20 MiB, by extension, each verified by CONTENT (zip /
  OLE / PDF / RTF magic + the container's own structure; a mismatch → `422`):
  `pdf` (text layer, `--- page N ---` markers; encrypted without an empty
  password → `422`; no text at all → `422` "no text layer (scanned PDF?)"),
  `docx docm` (headings as `#`, tables as Markdown), `xlsx xlsm xls ods`
  (one `## Sheet: <name>` block + Markdown table per sheet, cached formula
  values, dates ISO, trailing empty rows/cols trimmed), `odt odp pptx`
  (`## Slide N` + text + notes), `epub` (spine order), `rtf`, `doc`
  (antiword, fallback catdoc; missing on the hub → `415`) and `ppt` (read
  natively from the OLE2 file: `## Slide N` + text + notes in presentation
  order, master/placeholder boilerplate dropped; catppt only as a fallback
  when that finds no text; damaged or truncated → `422`). Text is extracted at upload (off the event loop, 30 s
  budget → `422` on timeout) into a sidecar `<id>.txt`; `chars` is its
  length. Limits: zip members ≤ 5,000 and ≤ 100 MiB unpacked with a
  compression-ratio guard (zip bomb → `422`/`413`), XML with a
  `<!DOCTYPE`/`<!ENTITY` declaration → `422`, ≤ 50 sheets / 20,000 rows /
  200 columns per sheet and ≤ 500 PDF pages (the rest is cut with a note),
  ≤ 400,000 extracted characters (cut with a note).
- `id` is server-generated (`^[A-Za-z0-9_-]{1,40}$`); the file is stored as
  `<data>/attachments/<conversation_id>/<id>`. The client's file name is
  only the display `name` (last path segment, control chars dropped).
- Uploads not sent with a message within 24 h are swept (at start and on
  later uploads). Deleting the chat deletes its files (a document's `<id>.txt`
  sidecar goes with it).

`GET /api/conversations/{id}/attachments/{att_id}` → the bytes: images with
their sniffed `Content-Type` and `Content-Disposition: inline`, text as
`text/plain; charset=utf-8` with `Content-Disposition: attachment`,
documents as the ORIGINAL file with their real `mime` and
`Content-Disposition: attachment` (WC4); always
`X-Content-Type-Options: nosniff`. Another chat's id or a malformed id →
`404`. `?as=text` (WC4) → the extracted text of a document (or a text
file's own text) as `text/plain; charset=utf-8`, file name `<stem>.txt`;
images have no text (`404`); any other `as` value → `422`.

In the turn the message is sent with, text attachments are inlined into
the user message for the LLM as `<attachment name="…">…</attachment>`
(24,000 characters per message in total, cut with a `[… truncated …]`
note). Documents (WC4) are inlined the same way from their extracted text
as `<attachment name="…" type="<ext>">…</attachment>`, sharing that cap; a
cut document says how much was shown (`[truncated: showed 24,000 of
183,402 chars]`). Images go as OpenAI `image_url` content parts with a
`data:<mime>;base64,…` URL — on THAT turn only. Every later turn's history,
prewarm and the memory worker see `[attached: <name>]` instead (a text
attachment or a document's extracted text keeps its first 2,000 characters
after the line).

### GET /api/conversations/capabilities → `{images, model}` (WC3)

`model` is the RESOLVED chat model (the hub's model setting, or what
`auto` picks under docs/MODEL_AUTO.md's turn rules); `images` is that
model's `/v1/models` entry `capabilities.image`. An entry without a
`capabilities` object (a cold radiance model, a plain OpenAI server), an
unlisted model or an unreachable server → `false`. Cached 60 s (failures
10 s); saving LLM settings clears the cache.

```json
{"images": true, "model": "flashnext"}
```

### GET /api/conversations/search?q=&limit=20 → `{results}` (WC3)

```json
{"results": [
  {"conversation_id": "c_3kF9x_aQ2LmZ", "title": "TIDAL setup",
   "message_id": null, "role": null, "snippet": "", "created_at": "2026-12-02T10:05:00Z"},
  {"conversation_id": "c_3kF9x_aQ2LmZ", "title": "TIDAL setup",
   "message_id": 41, "role": "user", "snippet": "how do I link [TIDAL] to…",
   "created_at": "2026-12-02T10:00:00Z"}]}
```

Title matches first (`message_id: null`), then message hits over the
`messages_fts` index (FTS5 `snippet()`, the hit in `[…]`), best first.
Every whitespace-separated term is quoted, so punctuation (`c++ "foo`,
`AND`, `*`, `:`) is literal text and never an error; the last term matches
as a prefix. Titles match as a case-insensitive substring. `limit` 1–100;
empty `q` → `{"results": []}`. All chats (Main included, archived
included) are searched.

### GET /api/conversations/{id}/export.md (WC3)

`text/markdown; charset=utf-8` with `Content-Disposition: attachment;
filename="<slug>.md"`: `# <title>`, persona / created / last message /
exported lines, then per message `### You · <timestamp>` or `### <persona
name> · <timestamp>`, the text, and `Attachments: a.md, b.png` when it had
any.

### Auto titles (WC3)

The memory worker picks untitled chats (`title_source: ""`, not temporary,
at least one reply), asks the LLM for a ≤ 6-word title (`max_tokens` 24,
`reasoning_effort: "none"` — with less there is no room for hidden
thinking — and no cut-off retry), politely (never during a turn, ≥ 2 s
between worker calls, deferred while no model is resident under `auto`).
The title is stored with `title_source: "auto"` only if the owner has not
renamed the chat meanwhile, then `conversation_changed {id, op:
"updated"}` is published. Temporary chats keep the quick title. Titles run
even when long-term memory is off.

`/api/conversations/search` and `/api/conversations/capabilities` are
registered before `/api/conversations/{id}`, so they never match as an id.

### POST /api/chat/prewarm `{conversation_id?}`

As *Chat prewarm*, but warms that chat's next turn (its persona, its
window, hub tools only); `404` unknown chat. The answer adds
`conversation_id`.

### Event `conversation_changed {id, op}`

`op`: `created` · `updated` · `message` · `deleted`. Debounced per chat id
(≤ 1/s; a burst collapses into one trailing event; `deleted` is
immediate). Open chat pages refresh their sidebar from it.

```bash
CID=$(curl -s -H "$AUTH" -H 'content-type: application/json' -d '{}' \
      $HUB/api/conversations | jq -r .id)
curl -N -s -H "$AUTH" -H 'content-type: application/json' \
     -d '{"text":"hello"}' $HUB/api/conversations/$CID/chat
```

## Timers (one-shot scheduled turns, docs/TIMERS.md)

She schedules them by voice — the model calls the hub tools `timer(prompt,
time, label?, cancel_on?)`, `list_timers()` and `cancel_timer(id|label)` —
and when a timer fires its `prompt` enters the same persona chat as a
user-side message and she answers it, through the normal chat path (emotion,
actions, speech, audio, memory and tools all apply). One-shot only.

- **Times:** relative (`10s`, `+10s`, `5m`, `1h`, `2d`, `in 10 seconds`,
  `5 minutes`) or RFC 3339 **with an explicit timezone** (a bare local time
  is rejected, not guessed). The due time must be ≥ 1 s in the future and at
  most 30 days ahead; the hub holds at most 50 pending timers.
- **Never interrupts:** if a turn is generating for that persona when the
  timer comes due it waits and fires once the chat is free.
- **Survives restarts:** timers live in SQLite and resume on boot; one that
  came due while the hub was down fires shortly after start.
- **Captured at set time:** the fire turn runs with the LLM settings and the
  tool set the setting turn had; the persona's system prompt is rebuilt live.
- **Timezone:** timer times speak the hub's configured zone — the
  `timezone` setting (Settings page; blank = server zone, the hub
  container's `TZ`, `Europe/London` in compose).
- **Asked-for fallback** (docs/TIMERS.md reviewer additions): when the
  owner's message explicitly asks for a timer and the model answers without
  calling the tool, the hub creates the requested timer itself —
  `asked: true` on the timer and in the ChatResult's `timers_set`.
- **Chain guard:** a timer-fired turn does not get the `timer` tool unless
  the `timers.allow_chaining` setting is on, and a chained timer inherits
  `chain_depth` +1 with a hard cap of 3 (`chain limit` tool error past it).

Cancel events (`cancel_on`): `chat.user_message` — the owner sends any
message to that persona first; `chat.read` — the owner opens that persona's
chat (web page, or the desktop window focused → `POST /api/chat/read`).

### GET /api/timers

```bash
curl -s -H "$AUTH" "$HUB/api/timers"              # all recent timers
curl -s -H "$AUTH" "$HUB/api/timers?status=pending"
```

```json
{"timers": [{
  "id": 3, "persona_id": "riko", "label": "tea",
  "prompt": "tell the owner the tea is ready",
  "due_at": "2026-11-05T12:30:00Z",
  "due_at_local": "2026-11-05T12:30:00+00:00", "timezone": "Europe/London",
  "cancel_on": ["chat.user_message"],
  "status": "pending",                             // pending|firing|fired|cancelled|failed
  "asked": false, "chain_depth": 0,
  "created_at": "2026-11-05T12:25:00Z",
  "fired_at": null, "result_message_id": null, "error": null, "retry_count": 0
}]}
```

Newest first, capped at the latest 200. `due_at` is always UTC;
`due_at_local` renders it in the hub's effective timezone for display.
`GET` never returns the captured settings (they contain the write-only API
key). A fired turn's two messages carry `timer_id` — render ⏰ for them.

### DELETE /api/timers/{id} → `{cancelled, label}`

Cancels a `pending`/`firing` timer (`409` when already fired/cancelled,
`404` when unknown). Publishes `timer_cancelled` with `reason: "request"`.
`cancel_timer` from voice publishes the same event with `reason: "tool"`.

### POST /api/chat/read → `{cancelled: [ids]}`

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"persona_id":"riko"}' $HUB/api/chat/read
```

"The owner just read this persona's chat" — cancels that persona's open
timers whose `cancel_on` names `chat.read`. `persona_id` optional (defaults
to the active persona). The web page calls it whenever a persona's chat is
rendered; the desktop calls it on window focus (throttled). Any ordinary
`POST /api/chat` user message cancels `chat.user_message` timers the same
way; the fired timer's own turn never self-cancels.

## Spotify (music phase 1, docs/SPOTIFY_NOTES.md)

The hub owns the **one** Spotify connection and only STEERS Spotify Connect
devices over the Web API — nothing here streams audio (the desktop's
`spotifyd` makes the sound). Auth is Authorization Code + PKCE: client id
only, no client secret, so the hub can hold the flow safely.

Settings block (GET /api/settings projection `spotify` — schema keys only;
tokens live in the store under a write-only key, mirror of the api_key
rule): `{enabled, client_id, device_name (default "Riko"), accounts_url,
api_url, idle_poll_s, deferred_fallback_s}`. `accounts_url`/`api_url` default to the real Spotify
hosts; `RIKO_SPOTIFY_ACCOUNTS_URL` / `RIKO_SPOTIFY_API_URL` override them
(tests point them at the in-repo fake server). `idle_poll_s` is the slow
now_playing watch while NOT playing — seconds between checks, default 30,
floor 15, `0` disables (docs/SPOTIFY_NOTES.md song-ticker section).
`deferred_fallback_s` is the desktop's hard-fallback hint for deferred
music starts (see *Music after her speech*): seconds after her speech the
client starts the queued music anyway if the clip-end never arrived —
default 20, clamped to [1, 600]. PUT
accepts the same keys plus `clear_client_id`; a blank `client_id` never
wipes a saved one. Resetting settings drops stored settings but keeps the
tokens (disconnect drops those).

Developer Dashboard app (one-time, owner): create an app at
https://developer.spotify.com/dashboard, add redirect URI
`http://127.0.0.1:8911/callback` (Spotify only allows HTTPS or the literal
127.0.0.1 — the LAN hub can't receive the redirect itself; the desktop app
listens and hands the code to the hub), copy the Client ID into the
Settings page's Spotify card.

```bash
curl -s -H "$AUTH" "$HUB/api/spotify/status"
# {"enabled":true,"configured":true,"connected":true,
#  "connected_as":"owner person","scope":"user-read-playback-state …",
#  "scopes":"…","missing_scopes":["playlist-read-private",…],
#  "default_redirect_uri":"http://127.0.0.1:8911/callback",
#  "device_name":"Riko","token_expires_at":1762400000.0,
#  "quota_backoff_left":0,"now_playing":{…snapshot…}|null,"polling":true,
#  "deferred_pending":0,"deferred_fallback_s":20.0}
# booleans/expiry only — a token string NEVER appears in any GET.
# `missing_scopes` = required scopes the granted token lacks: a connection
# made BEFORE the 2026-11-10 scope change lacks the playlist/library scopes,
# and the card then says "reconnect Spotify to allow playlists" — the owner
# Disconnects + Connects ONCE to re-consent.

curl -s -H "$AUTH" "$HUB/api/spotify/connect-url"          # ?redirect_uri=… optional
# {"url":"https://accounts.spotify.com/authorize?…","state":"…",
#  "redirect_uri":"http://127.0.0.1:8911/callback","expires_in":900}
# the PKCE verifier never leaves the hub; the handshake is single-use, 15 min

curl -s -H "$AUTH" -X POST "$HUB/api/spotify/connect" -d \
  '{"code":"…","redirect_uri":"http://127.0.0.1:8911/callback","state":"…"}'
# from the desktop listener; OR the Settings page paste-back box:
#   {"paste":"http://127.0.0.1:8911/callback?code=…&state=…"}
# a bare code or a bare query string also parse. The hub uses its stored
# PKCE verifier; a state that isn't the pending one, or a handshake older than
# 15 min, is rejected before any token exchange. Returns the status object;
# 400/409 with a plain message on state mismatch, expiry, or no client id.

curl -s -H "$AUTH" -X POST "$HUB/api/spotify/disconnect"   # drop tokens, keep settings
curl -s -H "$AUTH" "$HUB/api/spotify/now-playing"
# {"playing":true,"uri":"spotify:track:…","track":"…","artists":"…",
#  "album":"…","duration_ms":354000,"position_ms":12345,"device":"Riko",
#  "context_uri":"…","art_url":"https://i.scdn.co/image/…"}
#                                  // 409 not connected, 429 inside quota back-off
# device = the ACTIVE playback device's NAME: the hub's snapshot comes from
# GET /me/player (Get Playback State), whose body carries the device object —
# NOT /me/player/currently-playing, which has none, so device used to always
# be "" (live bug D1.1, docs/DANCE.md). context_uri stays "" when playback
# started from a bare URI list (no playlist/album context) — genuine, not a bug.
# art_url = the item's largest https album-cover URL ("" when the item
# carries none): the page ticker may ignore it; the desktop republishes it
# as mpris:artUrl on its MPRIS2 export (docs/SOLOIST.md, "Desktop media
# controls (MPRIS)").
# the call is ALSO the page-interest signal for the idle watch: a client
# that asks within the last 2 min keeps the slow watch alive
curl -s -H "$AUTH" -X POST "$HUB/api/spotify/wake"
# {"ok":true,"polling":true} — desktop fast-path nudge: the desktop's
# Soloist listener saw a local playback event, switch the poller to the
# FAST cadence now instead of waiting for the next idle-watch tick.
# Harmless when idle/disconnected; costs zero Spotify calls by itself.
curl -s -H "$AUTH" -X POST "$HUB/api/spotify/control" \
     -H 'content-type: application/json' -d '{"action":"toggle"}'
# {"ok":true,"action":"pause","now_playing":{…fresh snapshot…}}
# action: play|pause|toggle|next|previous|seek (toggle flips against the fresh
# snapshot: playing->pause, paused->resume). "seek" carries "value": seconds
# from track start (PUT /me/player/seek, value*1000 ms) — the desktop's MPRIS
# export forwards bar scrubbing through it. Same 409/429 rules; this is the
# song ticker's transport button behind the desktop (docs/SPOTIFY_NOTES.md).
curl -s -H "$AUTH" "$HUB/api/spotify/devices"
# {"devices":[{"id":"…","name":"Riko","type":"Speaker","active":true,"volume":40}]}  # cached 60 s
curl -s -H "$AUTH" -X POST "$HUB/api/spotify/transfer" -d '{"device":"Riko"}'
# make that device the player ("make this the player" on the card)
```

### Music after her speech (deferred starts)

When the reply will be **spoken aloud**, the music must not fight her
announcement: `spotify_play` then resolves everything as always (search /
library match, URIs, target device incl. the default Connect name "Riko",
device-online check — anything wrong fails the tool exactly as today) but
**parks the start** under a random opaque token instead of calling play.
A reply is "spoken" when `POST /api/chat` carries `speak_client: true`
(the desktop sibling sets it when it will speak the reply itself; a
persona with `voice.mode: "off"` is never deferred), or when the turn is
a **fired timer's** reply and a desktop client is online (the desktop
speaks timer turns from `turn_finished`). Web/text chat sends neither and
hears the music immediately, exactly as before.

The delivered reply gains one field (`POST /api/chat` result **and** the
`turn_finished` event of timer turns):

```json
"music_after_speech": {"token": "Zk3f…", "label": "Ironic - Alanis Morissette",
                       "fallback_s": 20.0}
```

`label` is `"track - artists"` (or the playlist/Liked-Songs wording) for
the log/speech bubble; `fallback_s` is the current
`spotify.deferred_fallback_s`. Several plays deferred in one turn: only
the LAST one survives. Token TTL is 120 s; a Disconnect clears the queue.

The desktop starts it the moment her speech clip ends (speech skipped or
failed → immediately; its own `fallback_s` timer → anyway):

```bash
curl -s -H "$AUTH" -X POST "$HUB/api/spotify/deferred/$TOKEN/start"
# {"ok":true,"label":"Ironic - Alanis Morissette","error":""}
# performs the REAL start: transfer-first + retry-once rules, then ONE
# GET /me/player playback-state check. ok:true with a non-empty `error` means Spotify
# accepted the start but the snapshot can't confirm it yet — do NOT
# re-claim (the token is already consumed).
# 404 unknown/expired token (plain message; nothing queued under it)
# 409 token already used (second claim, replaced, or started by the hub
#    safety net) — a documented no-op
# 400/403/409/429 the usual Spotify errors AFTER the token was consumed
```

Safety net: the hub itself starts a queued play `fallback_s + 10 s` after
the reply carrying it was returned, so music is never lost when the
desktop crashes mid-sentence; the token is then used (its claim answers
409). The tool result on a deferred turn reads
`Queued <what> on Spotify device “Riko” — it starts right after you finish
speaking. Tell the user what's coming up.` — she announces it, the claim
starts it. `GET /api/spotify/status` exposes `deferred_pending` (count)
for debugging.

Dev-mode rules baked into `hub/spotify.py` (docs/SPOTIFY_NOTES.md): search
`limit` ≤ 10, no batch-fetch endpoints, likes go through
`PUT /me/library?uris=…`, a 429 `QUOTA_EXCEEDED` arms a back-off for the
advertised `Retry-After` window during which every music action answers
"cooling down" instantly (no hammering), and a 403/404 on any player call
answers "is Premium still active?" (`GET /me` no longer reports Premium) —
EXCEPT a 403 whose body says `Player command failed: Restriction violated`
on a command that targets a device: that's Spotify's transient answer to
the FIRST play aimed at a just-registered device, so the hub transfers
playback to that device and retries once; Premium is only blamed when the
body says something else or the retry also fails (docs/SOLOIST.md).
Item lists from Spotify may interleave `null` entries — always filtered.

Owner library first (2026-11-10 live-bug round): catalogue `/search` does
NOT reliably surface the user's own (esp. private) playlists, so
`spotify_play(kind=playlist)` matches `GET /me/playlists` (paginated, cached
~5 min, invalidated on connect/disconnect) by normalised name FIRST
(exact > startswith > contains > fuzzy ≥0.8; ties: exact-case, alternatives
named in the result); only then catalogue search. A query containing
"playlist" forces `kind=playlist`. "my liked/saved songs" plays
`GET /me/tracks` first page as `uris` (the Web API can't start the Liked
Songs context directly; `shuffle: true` shuffles them).
`spotify_playlists(query?)` lists the owner's playlist names + track counts.
Scopes `playlist-read-private`, `playlist-read-collaborative` and
`user-library-read` joined SCOPES — connections made earlier answer "reconnect
Spotify to allow playlists/liked songs" until the owner Disconnects + Connects
once.

`now_playing` event: published on the events long-poll ONLY on a real state
change (uri/playing/device). The snapshot comes from `GET /me/player` (Get
Playback State), so `device` is the ACTIVE device's name — the old
currently-playing source had no device object (live bug D1.1, docs/DANCE.md).
While playing the hub polls ≤ every 5 s; while
NOT playing it keeps the interest-gated SLOW watch (`spotify.idle_poll_s`,
default 30 s) so a play started on the phone/another app still arrives
within one idle period, and takes one immediate snapshot on hub start
(`spotify_hub.wake()` still cuts to the fast poll instantly). Late clients
catch up with `GET /api/spotify/now-playing`.

## TIDAL (docs/ANDROID.md T1)

The hub owns the **one** TIDAL app connection and only reads the catalogue
+ owns the owner's login — nothing here streams audio: **playback happens
on a client** (round T2: `tidal_play` hands the resolved id to the client
tool `tidal_play_local`, and the Echo Show app opens the TIDAL app). The
app's **Client ID + Client Secret live ONLY in the hub's `.env`** (eve:
`~/AI/Docker/riko-hub/.env`) as `RIKO_TIDAL_CLIENT_ID` /
`RIKO_TIDAL_CLIENT_SECRET` — never in hub settings, never in a GET, never
logged. User tokens live in the store under the write-only key
`tidal_user_tokens` (mirror of the api_key / spotify_tokens rule).

Catalogue reads use **client credentials** (`POST
https://auth.tidal.com/v1/oauth2/token`, `Authorization: Basic
base64(id:secret)`, `grant_type=client_credentials` → `expires_in:
14400`), cached until expiry − 60 s and re-granted on a 401. Search uses
the verified current form `GET https://openapi.tidal.com/v2/searchResults
?filter[query]=…&countryCode=XX&include=tracks,albums,artists,playlists`
(one `searchResults` resource whose `relationships.<kind>.data` arrays
carry the ordered hit ids; full objects ride in `included` — JSON:API,
`Accept: application/vnd.api+json`). The older
`GET /searchResults/<query>` path form is a 400 `INVALID_RESOURCE_ID`.
**Accept is per-endpoint, never blanket** (both rules captured live
2026-11-28): the token endpoint answers `Accept:
application/vnd.api+json` with **406** "Acceptable representations:
[application/json]." — it takes `application/json` or no Accept only —
while the catalogue API answers anything but exactly
`application/vnd.api+json` with 404 "No static resource jsonapi/…".
Sending one blanket header for both broke every production search (the
in-repo fake now enforces both policies). GETs carry no Content-Type.
Spec: TIDAL OpenAPI v1.10.277 (tidal-music/tidal-api-reference).

Settings block (GET /api/settings projection `tidal` — schema keys only):
`{country (default "GB"), auth_url, api_url, login_url, redirect_uri
(blank = built-in defaults / the loopback redirect below)}`.
`RIKO_TIDAL_AUTH_URL` / `RIKO_TIDAL_API_URL` / `RIKO_TIDAL_LOGIN_URL`
override the three hosts (tests point them at the in-repo fake server).
PUT accepts the same keys; `country` must be two letters (422 otherwise);
anything named like a secret in the PUT body is ignored. Reset drops
settings but keeps the tokens (logout drops those). `GET /api/settings`
also carries `tidal_source` and the full `tidal_status` object below.

Login is Authorization Code + PKCE against `https://login.tidal.com/authorize`
(docs/SPOTIFY_NOTES.md rules: S256, single-use state handshake, the verifier
never leaves the hub, loopback redirect, paste-back fallback). **Owner
one-time (TIDAL developer dashboard): register the redirect URI
`http://127.0.0.1:8912/callback`** (exact match; 8912 = the TIDAL sibling of
Spotify's 8911 — the hub is headless on eve, so either the desktop app's
loopback listener or the Settings-page paste-back finishes the login).
Scopes (from the spec's `Authorization_Code_PKCE` scheme): `user.read
playlists.read collection.read entitlements.read playback search.read`.

```bash
curl -s -H "$AUTH" "$HUB/api/tidal/status"
# {"configured":true,"connected":true,"connected_as":"owner person",
#  "country":"GB","missing_scopes":[],"token_expires_at":1762400000.0,
#  "client_token_cached":true,"quota_backoff_s":0,
#  "default_redirect_uri":"http://127.0.0.1:8912/callback",
#  "scopes":["user.read","playlists.read","collection.read",
#            "entitlements.read","playback","search.read"]}
# booleans/expiry only — a token string NEVER appears in any GET.
# connected_as comes from GET /users/{id} (user.read) when the token
# response carried the user id; "" is honest when it did not.

curl -s -H "$AUTH" -X POST "$HUB/api/tidal/login" -d '{}'
# {"url":"https://login.tidal.com/authorize?…","state":"…",
#  "redirect_uri":"http://127.0.0.1:8912/callback","expires_in":600}
# optional body {"redirect_uri":"http://127.0.0.1:8912/callback"}
# overrides the configured one (a client's own listener). 409 not configured.

curl -s -H "$AUTH" -X POST "$HUB/api/tidal/callback" -d \
  '{"code":"…","state":"…","redirect_uri":"http://127.0.0.1:8912/callback"}'
# from a loopback listener; OR the Settings-page paste-back:
#   {"paste":"http://127.0.0.1:8912/callback?code=…&state=…"}
# (a bare code or bare query string also parse). State mismatch or a
# handshake older than 10 min → 400 before any token exchange. Returns the
# status object.

curl -s -H "$AUTH" -X POST "$HUB/api/tidal/logout"
# drop the user tokens; catalogue search keeps working (client credentials).

curl -s -H "$AUTH" "$HUB/api/tidal/search?q=…&kind=track"
# {"results":[{"kind":"track","id":"251380837","title":"I'M THAT GIRL",
#   "artists":"Beyoncé","album":"RENAISSANCE","duration_s":208,
#   "explicit":true,"url":"https://tidal.com/tracks/251380837"}, …≤5]}
# kind: track|album|playlist|artist (default track). Rows are the compact
# mapping of the real JSON:API payloads (search hits carry no artist names,
# so the returned rows are enriched with the by-id read). 409 not
# configured, 429 inside a TIDAL quota back-off (Retry-After honoured, the
# hub holds every catalog call back until the window passes), **502** with
# a plain message when TIDAL faults on the hub's own request (unexpected
# 4xx such as a header rejection, or 5xx: "TIDAL is unavailable
# right now…"). 400/422 are reserved for the caller's own bad input
# (unknown kind, missing q, a TIDAL 404 for an id that does not exist).
```

`url` is the sharing link `https://tidal.com/<kind-plural>/<id>` (playlist
ids are UUIDs). Spoken results never read URLs aloud — the link rides in
the JSON only (same convention as the spotify_* tools).

### TIDAL tools (hub side)

- `tidal_search(query, kind?)` — risk `read`; returns `{results, line}`.
- `tidal_play(query_or_id, kind?, device?)` — risk `act`; a bare digits id
  resolves as track/album/artist, a UUID as playlist; anything else takes
  the best search hit (alternatives are named in the result). `device` is
  what the owner NAMED for playback ("my PC", "the Show") — pass it
  through verbatim; the matching registered player wins over the automatic
  choice. Both tools are LISTED while tools are on but only **OFFERED
  while configured** (availability = the .env credentials, like the
  spotify_* tools).

### Music Assistant (docs/MUSIC_ASSISTANT.md round MA1)

The Show plays TIDAL through **Music Assistant** (the Home Assistant add-on
with its TIDAL provider) instead of the TIDAL app. The hub drives it
through Home Assistant's `music_assistant.*` actions with the HA pair it
already holds (`RIKO_HA_URL` / `RIKO_HA_TOKEN`; nothing new in `.env`).

**Registration field.** A client that hosts an MA player adds to its
`POST /api/clients/{client_id}/register` body:

```json
"music_player": {"kind": "sendspin", "name": "Riko Show"}
```

`kind` must be `sendspin`, `name` 1–64 chars (the player's name as Music
Assistant shows it). The hub remembers the name per client id (persisted,
kept when the client goes offline or deletes itself, so "play X on the
Show" still works while the Show app is closed); a registration without a
valid `music_player` forgets it.

**`tidal_play` routing.** Target choice (round MA1b order): the device
the request NAMED (`device`), then the asking client, then the most
recently active, then the first — over the clients with
`tidal_play_local` AND the clients with a `music_player` (for a NAMED
device also remembered offline ones). A named device that matches no
client falls through to the asking client. When the chosen client has a
`music_player`:

- MA available (HA configured and `music_assistant` in HA's
  `GET /api/config` components, cached 60 s) → the MA player whose
  `friendly_name` equals the registered name (case/space-insensitive) gets
  `POST /api/services/music_assistant/play_media` with exactly
  `{"entity_id", "media_id": "tidal://<kind>/<id>", "media_type": <kind>,
  "enqueue": "replace"}`. The `tidal://` URI form is pinned from the MA
  server source (tag 2.10.15, `music_assistant/helpers/uri.py`
  `parse_uri`); the hub's own `https://tidal.com/tracks/<id>` link would
  parse as a plain stream URL there. Artists play as the artist's tracks
  (no `radio_mode`, deprecated in 2.10.15).
- The result VERIFIES the effect: the player's state is read ~2 s later.
  `playing:true` + "Playing “<title>” … on <player>." only when the state
  is `playing` and the title (album name / artist for those kinds)
  matches; otherwise `playing:false` + "Sent to Music Assistant, not
  confirmed playing yet (…)". Extra result fields: `via:
  "music_assistant"`, `media_id`, `player` (entity id), `device` (player
  name), `search` (`tidal` or `ma_search`).
- The player is `unavailable` in HA (the Show app's player isn't
  connected) → nothing is sent (HA answers `play_media` on such a player
  with `200 []` and plays nothing) and the line is "Riko Show is offline
  in Music Assistant right now (the Show app isn't connected)." with
  `playing:false, player_online:false`.
- **Round MA1d: Music Assistant searches FIRST** (docs/MUSIC_ASSISTANT.md
  "Round MA1d"). A playlist request (`kind=playlist` or the word
  "playlist") → `music_assistant.get_library` `?return_response` with
  `{config_entry_id, media_type: "playlist", search: <name>, limit: 5}`
  (answer `service_response.items`; exact normalised name first) and its
  `library://playlist/<n>` uri verbatim (line: "your playlist “Anime”",
  `library: true`, `search: "ma_library"`); else MA's catalogue search for
  playlists. Tracks/albums/artists → `music_assistant.search` `{…, limit:
  5}` + `artist` when the query reads "X by Y" (or `artist` was given),
  best match by title + artist (`search: "ma_search"`). No confident
  match → the TIDAL catalogue below (`search: "tidal"`); exact TIDAL ids
  go straight there. Catalogue unavailable after that → MA's top hit.
- `tidal_play` optional `shuffle` (bool), `repeat` (`off|all|one`),
  `artist`. For an MA target: `media_player.shuffle_set {entity_id,
  shuffle: true}` / `media_player.repeat_set {entity_id, repeat}` BEFORE
  `play_media`; the result's `shuffle` (bool) / `repeat` come from the
  entity's attributes after the settle and the line says ", shuffled" /
  ", repeat <mode>" only when verified ("(shuffle not confirmed)"
  otherwise). The owner's own words asking for shuffle (`user_text`:
  shuffle/shuffled/"on random", not negated) apply it even when the model
  didn't pass `shuffle`.
- TIDAL catalogue unavailable (not configured / upstream / quota) → the
  fallback is `music_assistant.search` (`?return_response`, body
  `{config_entry_id, name, media_type: [<kind>], limit}`) and its first
  hit's `uri`. The config entry comes from
  `GET /api/config/config_entries/entry?domain=music_assistant` (a
  `loaded` entry first; fallback the `config_entry_id(<entity>)`
  template). The answer's `service_response` has plural lists
  (`artists`, `albums`, `tracks`, `playlists`, `radio`); item URIs carry
  the provider INSTANCE (`tidal--<instance>://track/<id>`) and are passed
  to `play_media` verbatim. "TIDAL found nothing" stays a plain error, no
  fallback.
- No MA player with that name → "Music Assistant doesn't see the Show's
  player yet — check Settings → Players in Music Assistant."
- MA not available → "Music Assistant isn't set up in Home Assistant yet,
  so the Show can't play TIDAL." + the item and its `link` (a client that
  ALSO registered `tidal_play_local` falls back to that hand-off instead).

Clients with only `tidal_play_local` (the desktop's TIDAL Hi-Fi) are
unchanged, and with no `music_player` client registered at all the hub
makes no Home Assistant call. `tidal_play` is also offered when TIDAL has
no credentials but an MA player client exists and MA was last seen
available.

**Shuffle / repeat (round MA1d).** `spotify_control` `action: "shuffle"`
(value true/false, missing = on) and `action: "repeat"` (value
off/all/one, missing = all) on the same MA target as below — a NAMED Show
in any available state, or the asking client's playing/paused player —
go to `media_player.shuffle_set` / `repeat_set` and are verified from the
re-read `shuffle`/`repeat` attributes ("Shuffle is on on Riko Show.",
"Repeat this track is on for Riko Show."). `repeat` with no MA target
answers a plain line (no Spotify repeat action).

**Pause / resume / next / previous / volume.** `spotify_control` takes
an optional `device` (the same device words as `tidal_play`). The target
is the NAMED device's `music_player` client (remembered offline ones
too), else — with no `device` — the asking client. If that client's MA
player is `playing`/`paused`, the action goes to that entity through HA
`media_player.media_pause` / `media_play` / `media_next_track` /
`media_previous_track` / `volume_set` (`volume_level` = value/100) and
the line is verified from the re-read state (e.g. "Paused Riko Show.").
A NAMED player that is `unavailable` gets the offline line above and
nothing is sent. Otherwise (no MA target, a named non-MA device such as
the PC, an idle player, or the asking client's own player unavailable)
Spotify handles it exactly as before.

**Wrong-tool redirect (round MA1c).** The Show is not a Spotify Connect
device, so the hub backs an explicit request when the model reaches for
Spotify anyway:

- `spotify_play` with a `device` whose EVERY significant word appears in
  a `music_player` client's id / name / MA player name ("the Show", "Echo
  Show", "Riko Show"; filler words like "the/my/on" are ignored) is
  redirected BEFORE any Spotify device lookup: the same `query`/`kind`
  goes through the TIDAL catalogue + `play_media` on that client's player
  (the `tidal_play` MA flow above, offline/unconfirmed lines included).
  The line names the player and the path: "Playing “Chill Buster” by DJ
  Cutman on Riko Show (TIDAL via Music Assistant)."; the result also
  carries `redirected_from: "spotify"`. Only literal words count here
  (no phone/speaker→android expansion), and the Spotify Settings device
  name (`device_name`, default "Riko") never matches, so real Connect
  devices ("Living Room Echo", "Riko") stay on Spotify.
- Spotify answers "no Spotify Connect device named …" (`SpotifyNoDevice`)
  → a looser match (ANY word, show↔echo) against the `music_player`
  clients, then any MA player whose name carries every word, redirects
  instead of failing. With no match the Spotify error stands.
- No `device`, and the turn comes FROM a client that registered a
  `music_player` whose entity is usable → the same redirect to that
  client's player (round MA6a: whatever `prefs.music_default` says, and
  also when the owner said "Spotify" — then Spotify items are preferred;
  the hub reads the turn's own user text, passed to the tools as
  `user_text`, and the tool's `query`, where a Spotify URI/link counts as
  naming Spotify).
- `spotify_control` with a named device resolves the same way (every
  word; the looser match only when no online Spotify device has that
  name). A named MA player never falls through to Spotify: nothing to act
  on → "Nothing to pause on Riko Show right now (Music Assistant player is
  idle)."; `volume`, `shuffle` and `repeat` also work on an idle player;
  seek says it isn't available there.
- `spotify_transfer` to such a device can't move a Spotify stream: the hub
  plays Spotify's current track (title + artists) from TIDAL on that
  player and pauses Spotify only once the player confirms it ("… on Riko
  Show (TIDAL via Music Assistant). Spotify paused."); nothing playing on
  Spotify → a plain line.

**Token safety.** Only relative `/api/...` paths on `RIKO_HA_URL`'s own
origin are requested, redirects are never followed (a 3xx is an error),
URIs or artwork in HA answers are never fetched, and the token never
appears in a result, log line or error.

**The PC as a Music Assistant player (round MA4,** docs/MUSIC_ASSISTANT.md
"Round MA4"). The desktop registers the Music Assistant desktop
companion's Sendspin player as its `music_player` (same field as above,
e.g. `{"kind": "sendspin", "name": "Desk PC"}`) while the companion runs
with `sendspin_enabled`, re-checked every 30 s; a registration without it
(companion stopped, player off, `desktop.music.music_assistant: false`)
forgets it. A remembered client whose registration `kind` is `desktop` is
"the PC":

- `tidal_play` for a client with BOTH a `music_player` and
  `tidal_play_local` plays through Music Assistant (the flow above) while
  the HA entity is usable. When nothing could be sent — HA unreachable,
  `music_assistant` not in HA, no entity with that name, or the entity is
  `unavailable` — the same request is handed to `tidal_play_local` (TIDAL
  Hi-Fi) instead; that result carries `via: "tidal_hifi"`,
  `fallback_from: "music_assistant"` and the line "Playing “Halo” by
  Beyoncé on Riko desktop with TIDAL Hi-Fi (Music Assistant couldn't use
  the PC's player: …)". An MA answer after something was sent (e.g.
  "not confirmed playing yet", "Music Assistant found nothing") stands.
- Device words "PC", "computer", "desktop", "laptop" ("my PC", "this
  computer") name the PC's player from ANY client, including the Show;
  its MA player name ("Desk PC") names it too. The offline line reads
  "… (the Music Assistant companion on the PC isn't connected)."
- Wrong-tool redirect: `spotify_play` / `spotify_transfer` naming the PC
  (or its player name) go to its MA player while the entity is usable —
  round MA6a: also when the owner names Spotify (Spotify items preferred,
  below). With the entity unusable nothing is sent: "… is offline in Music
  Assistant right now (the Music Assistant companion on the PC isn't
  connected)." (or "The PC's Music Assistant player isn't usable right
  now, so nothing was sent — the PC has no Spotify Connect player of its
  own any more."). `spotify_control` naming the PC always acts on its MA
  player (idle → "Nothing to pause on Desk PC right now …").

**Spotify through Music Assistant (round MA6a,** docs/MUSIC_ASSISTANT.md
"MA6"). Music Assistant has a Spotify provider next to TIDAL; its search
mixes both (`spotify--<inst>://track/..` can come before
`tidal--<inst>://track/..`). The desktop's own Spotify player (Soloist /
spotifyd, Connect name "Riko") is retired.

- **Provider preference.** Among equally good MA matches (`pick_hit`
  score ties; MA's own order breaks the rest) TIDAL wins, then Spotify,
  then any other provider. When the owner names Spotify — the word in the
  turn's `user_text` or the query, or a Spotify URI/open.spotify.com link —
  Spotify items win instead. A `spotify_*` call with no owner words at all
  (an API caller) prefers Spotify; a chat turn whose words don't say
  Spotify keeps TIDAL (the model often reaches for `spotify_play` on a
  plain "play X"). A better match (asked-for artist, exact title) still
  beats the preferred provider. Library playlists (`library://playlist/
  <n>`) are provider-neutral: the exact name wins first; two playlists with
  the same name go to the preferred provider, read from
  `provider_mappings` when MA sends them, else from the cover's CDN host
  (`resources.tidal.com` vs `*.scdn.co`), else neutral. With Spotify
  preferred and no confident match, MA's top Spotify hit plays (the TIDAL
  developer catalogue isn't asked). A Spotify link plays directly as
  `spotify://<kind>/<id>`. Results carry `provider` (`tidal` /
  `spotify` / …); redirected `spotify_*` lines say "(TIDAL via Music
  Assistant)" or "(Spotify via Music Assistant)" after what actually
  played.
- **Routing.** `spotify_play` / `spotify_control` / `spotify_transfer`
  aimed at ANY Music Assistant player go through MA: a registered client
  (the Show, the PC — words as above) or any MA player whose name carries
  every word of `device` (e.g. a TV stick nobody registered), checked
  before Spotify's device lookup. `spotify_transfer` to an MA player plays
  Spotify's current track there from MA's Spotify provider first and
  pauses Spotify once confirmed. A `spotify_play` with NO device from a
  client whose registered MA player is usable plays on that player,
  whatever its `prefs.music_default` says.
- **Spotify Connect devices** (the Echos, a phone) keep the Spotify Web
  API exactly as before. A device still literally named after Settings
  `device_name` ("Riko") stays on Spotify. With no device and no usable
  MA player, the Web API uses the Settings device when it is online, else
  the ACTIVE Connect device.
- **`music_default`.** Clients may keep sending `prefs.music_default`
  (`tidal` | `spotify`); for a client with a registered MA player (MA up)
  both collapse to Music Assistant and the volatile prompt line reads
  "This device plays music through Music Assistant (TIDAL by default):
  … when they name Spotify, spotify_play plays it here through Music
  Assistant too."

#### GET /api/music-assistant/client-player

Round MA4, read-only, behind the hub key: `?client_id=<id>` → the state of
the Music Assistant player that client REGISTERED (the desktop uses it to
decide ducking, the dance and the ticker — never the companion's MPRIS,
which mirrors whatever queue the companion controls).

```json
{"client_id": "pc-1", "registered": true, "player": "Desk PC",
 "known": true, "available": true, "entity_id": "media_player.desk_pc",
 "state": "playing", "playing": true, "title": "Halo",
 "artist": "Beyoncé", "album": "I AM... SASHA FIERCE"}
```

`registered: false` (everything else empty) when the client has no
remembered player. `known: false` when HA/MA could not answer (HA down,
integration missing) — callers must treat that as "not playing". A
`known: true` answer with an empty `entity_id` means MA has no player of
that name. Cached ~1.5 s per player hub-side (entity id resolution 60 s),
so a desktop polling every 2–5 s costs about one `GET /api/states/<id>`.

#### GET /api/music-assistant/status

Read-only, behind the hub key. `200`:

```json
{"configured": true, "available": true,
 "players": [{"entity_id": "media_player.riko_show", "name": "Riko Show",
              "state": "idle"}]}
```

`configured` = HA URL + token set; `available` = the `music_assistant`
integration is loaded in HA (re-checked on every status call); `players`
= the integration's `media_player` entities, unavailable ones included
(`{{ integration_entities('music_assistant') | select('match',
'media_player\.') | list | tojson }}` through `POST /api/template`,
accepted as a JSON list, JSON text or — last resort — a Python-repr
string, which is what a plain `| list` renders; fallback: media players
carrying MA's `mass_player_type` attribute, which an unavailable player
lacks), `[]` when unavailable. Names are trimmed (real friendly names can
end in a space). Never
an error status: an unreachable HA reads `available: false`. The web
TIDAL card shows it as one line ("Music Assistant: not installed" /
"Music Assistant: ready — players: …").

### Music Assistant panel (docs/MUSIC_ASSISTANT.md round MA3)

The Show's Playlists page and output picker. Every route is behind the hub
key; errors are `{"detail": <line>, "line": <line>}` (same text), with
`409` = HA/MA not configured/installed, the client has no MA player, or
the player is offline; `404` = not in the allowlist (unlisted playlist,
non-MA entity, no artwork); `502` = HA/MA or the image host failed.

**Allowlists (data AND proxy routes).** A playlist id/uri must be in the
current favourites or library listing; an entity must be one of MA's
`media_player` entities (`GET /api/music-assistant/status` list). The HA
token goes only to `RIKO_HA_URL`'s origin with relative `/api/...` paths;
the TIDAL CDN (`https://resources.tidal.com/`) is fetched with NO token,
cookies or env proxies; any other host is never contacted. No redirects
are followed, image answers are capped at 2 MB and must be
`image/jpeg|png|webp|gif` (SVG refused).

#### GET /api/music-assistant/playlists?favorite=1

`music_assistant.get_library {config_entry_id, media_type: "playlist",
favorite: true, limit: 50}`, cached ~2 min (`favorite=0`: the whole
library, limit 100). `id` is the library number of
`library://playlist/<n>` (else `h` + 10 hex of the uri). `has_image` is
true only for a TIDAL-CDN or relative-HA cover.

```json
{"playlists": [{"id": "13", "uri": "library://playlist/13",
                "name": "Anime", "has_image": true}]}
```

#### GET /api/music-assistant/playlists/{id}/image

The cover of a playlist in the CURRENT cached list (else `404`). The CDN
is asked for `/320x320.jpg` instead of `/1080x1080.jpg` (falls back to the
original on 404). `200` image bytes, `Cache-Control: private,
max-age=600`; the hub caches covers ~10 min.

#### POST /api/music-assistant/play

`{"playlist_id": "13" | "uri": "library://playlist/13", "shuffle": true,
"client_id": "show-1"}`. Target = the client's remembered MA player
(`client_id` may be omitted only when exactly one client registered an MA
player). `shuffle` true/false → `media_player.shuffle_set` BEFORE
`music_assistant.play_media {entity_id, media_id: <uri>, media_type:
"playlist", enqueue: "replace"}`; omitted = the player's shuffle is left
alone. Verified ~2 s later. `200`:

```json
{"ok": true, "playing": true,
 "line": "Playing your playlist “Anime” on Riko Show, shuffled.",
 "entity_id": "media_player.riko_show", "player": "Riko Show",
 "playlist_id": "13", "uri": "library://playlist/13", "shuffle": true}
```

`shuffle` = verified from the entity (`null` when not sent); unconfirmed →
`ok: false`, "Sent to Music Assistant, not confirmed playing yet (your
playlist “Anime” on Riko Show)." Unlisted uri/id → `404` "That playlist is
not in your Music Assistant favourites or library." (nothing sent).

#### GET /api/music-assistant/players?client_id=show-1

```json
{"players": [{"entity_id": "media_player.riko_show", "name": "Riko Show",
              "state": "playing", "title": "Gurenge", "artist": "LiSA",
              "album": "Gurenge", "has_art": true, "shuffle": true,
              "repeat": "off", "volume": 12, "position_s": 61.5,
              "position_updated_at": "2026-12-03T10:00:00.000000+00:00",
              "duration_s": 254.0}],
 "active": "media_player.riko_show"}
```

`volume` 0–100 (`null` when HA has none). Round DB1: `position_s` is HA's
`media_position` AT `position_updated_at` (extrapolate by wall-clock time
while `state` is `playing`), `duration_s` = `media_duration`; each is
`null` when HA has none (lyrics timing for remote players). `active` = the MA player this
client last started a playlist on or moved the queue to (persisted;
`null` when none or no longer an MA player).

#### GET /api/music-assistant/players/{entity_id}/art

Now-playing art of an MA player only. Source order:
`entity_picture_local` (relative `/api/media_player_proxy/...`, fetched
from HA with the token), a relative `entity_picture`, then an absolute
`entity_picture` only when it is on MA's own advertised origin (fetched
WITHOUT the token; unknown by default, so such URLs are not fetched).
`200` image bytes (`max-age=60`), else `404`.

#### POST /api/music-assistant/transfer

`{"to_entity_id": "media_player.tv", "from_entity_id"?: …, "client_id"?:
"show-1"}` → `music_assistant.transfer_queue {entity_id: <to>,
source_player: <from>}`. Default source: the client's `active` player,
then its own registered player (when playing/paused), then the first MA
player that is playing (`409` "Nothing is playing in Music Assistant to
move." if none). `200`:

```json
{"ok": true, "line": "Moved the music from Riko Show to TV.",
 "entity_id": "media_player.tv", "from_entity_id": "media_player.riko_show"}
```

`ok` = the target reads `playing` ~2 s later. The client's `active`
becomes the target.

#### POST /api/music-assistant/control

`{"entity_id": "media_player.riko_show", "action": "play|pause|toggle|next|
previous|shuffle|repeat|volume", "value"?: …}` on MA players only.
`shuffle`: true/false, omitted = toggle; `repeat`: off/all/one, omitted =
cycle off→all→one; `volume`: 0–100 (required). `200`:

```json
{"ok": true, "line": "Paused Riko Show.",
 "player": {"entity_id": "media_player.riko_show", "name": "Riko Show",
            "state": "paused", "...": "same shape as /players"}}
```

`ok` is the verified effect (state/attribute re-read ~1 s later).

### `tidal_play_local` — client tool contract (round T2, the Android Show; round T3, the desktop's TIDAL Hi-Fi)

An app that CAN play TIDAL registers, over the *Client tool channel*
(see below), a tool named exactly **`tidal_play_local`** (so the model-
facing name is `android__tidal_play_local` on the Show and
`desktop__tidal_play_local` on the PC), risk `act`, description e.g.
"Open this TIDAL item in the TIDAL app on this device", parameters — the
five fields the hub sends, all strings:

```json
{"type":"object","properties":{
  "kind":  {"type":"string","enum":["track","album","playlist","artist"]},
  "id":    {"type":"string","description":"TIDAL id (digits or playlist UUID)"},
  "url":   {"type":"string","description":"https://tidal.com/<kind>/<id> sharing link"},
  "title": {"type":"string"},
  "artist":{"type":"string","description":"artist names, comma separated (may be empty)"}}}
```

Registration SHOULD carry `permission_default: "always"` for
`tidal_play_local` (starting music the owner just asked for is not a
surprise; an owner-set permission still wins — otherwise the call asks the
device for approval first). `tidal_play` dispatches `{kind,id,url,title,
artist}` to ONE online client and waits for the result. **Which client
plays (round T3, reordered in MA1b):** a device the request NAMED
(`device` argument, "my PC" / "the Show"), else the client the turn came
from (the chat request's source/client tag, matched against client_id /
kind / name), else the most recently active client, else the first
registration — and the result's `line` names the device that played. Outcomes the model sees
(spoken line never contains a URL):

- nobody registered it → `playing:false, player_online:false` + "No TIDAL
  player is online (the Echo Show app plays TIDAL)" + the `link` field;
- the client answered ok → `playing:true, player_online:true` (+ the
  device name in `player`/`device`);
- the client refused/failed/timed out → `playing:false,
  player_online:true` + the plain error.

The client plays by handing `url`/`id` to the installed TIDAL app
(deep link or media-session `playFromMediaId` — T2 picks the mechanism on
device); transport and now-playing come from the Show's media session, not
from these tools.

**The desktop's TIDAL Hi-Fi (round T3, `riko/music/tidal_hifi.py`):**
registered only when TIDAL Hi-Fi is installed (its `.desktop` entry
exists; `desktop.tidal_hifi.enabled: false` hides it). The client plays
by-id over the app's own local API (`POST /player/play/<kind>/<id>`,
spec = its swagger at tag 9.0.1; host/port come from the app's own config,
a `desktop.tidal_hifi` host/port override wins); a closed app is launched
through the safe `.desktop` launcher and waited for ≤ 15 s. The result
VERIFIES the effect — it reads `GET /current` ~2 s later and only then
says "Playing …" in one plain line; `kind:"artist"` is a plain refusal
carrying its link. While she speaks the app ducks under her voice (its
MPRIS Volume is read-write and bridged to the web player; the API's
`PUT /player/volume` is the fallback when MPRIS is off), restoring the
exact prior level.

## Touch reactions (docs/TOUCH.md)

The owner's mouse touches her on the desktop. The PAGE recognises the
gesture and reacts instantly on its own; the desktop forwards it here and
plays whatever she decides to say exactly like a chat reply. The hub owns
the policy (`Settings ▸ Touch` / tray *Touch reactions*).

### POST /api/touch → touch reply

```json
{"persona": "riko", "part": "head", "kind": "pat", "hold_ms": null, "sitting": false}
```

`kind` ∈ `pat | poke | tickle | grab | hold | release | action | sit | stand`
(anything else → `400 {"detail": "unknown touch kind: …"}`); `part` is the
body part the page hit-tested (optional text, ≤ 32 chars); `hold_ms` matters
for `hold`/`release`; `sitting` is passed through into the stored meta. The
body must be a JSON object. Unknown/absent `persona` → the active one; no
such persona → `404 {"detail": "no persona '<id>'"}`. Same bearer-key auth as
everything else.

```json
{"ok": true, "reacted": true, "spoke": true, "text": "Senpai! Careful with the hair!",
 "emotion": "happy", "actions": [], "audio_url": "/api/messages/77/audio",
 "audio_stream_url": "/api/messages/77/audio/stream", "reason": "llm", "detail": "llm", "state_version": 42}
```

- **Fast, no LLM** (`reacted: false`, < 50 ms) whenever she stays silent:
  `reason` is `off` (mode off), `cooldown`, `quiet` (kind not spoken in
  quiet mode), `busy` (she is mid-turn for this persona — never queued),
  or `limit` (10-minute cap) / `silent_kind` (grab/action/sit/stand in
  chatty). `detail` always carries the internal reason verbatim.
- **Spoken** (`reacted: true, reason: "llm"`): ONE short in-character
  sentence from the persona prompt + a single touch-context line — no tools
  offered, small `max_tokens`; emotion tags (`hub/emotion.py`) and action
  tags (`hub/body.py`) parse as in chat, TTS like any reply
  (`audio_url` + `audio_stream_url` when hub TTS is on; both `null` on
  every silent/fast path).
- **History, always:** the trigger is stored as a grey **system note**
  (`source: "touch"`, `meta.touch.note: true`, e.g. `owner touched: patted
  her head (quiet)`) — never a fake user message — followed by her spoken
  reaction or, when silent, a short `meta.touch.silent: true` assistant
  line. The rate limit counts SPOKEN reactions only:
  last-spoken vs `cooldown_s`, and spoken-in-600 s vs `max_per_10min`.
- LLM failure is silent and honest: `reacted: false, reason: "llm_error"`.

```bash
curl -s -H "$AUTH" -X POST "$HUB/api/touch" -d '{"kind":"pat","part":"head"}' -H 'content-type: application/json'
```

Desktop seams (viewer `POST /control/<cmd>`, docs/TOUCH.md): `bbox` carries
`parts` + `hips_y` (+ `hit_extra` — the song-ticker button's rect — and
`hit_extras`, ALL interactive islands outside her limbs: the ticker button
AND, while a bubble is up, the speech bubble riding the permanent headroom
band; each becomes an extra rect in the roam click-through mask and is
exempt in the press arbiter, and the Qt window mask keeps the empty band
click-through — the window itself never moves while she talks: the band is
`desktop.bubble_headroom` px added on top of her body frame at every size,
from launch (docs/TOUCH.md "Speech bubble headroom"; the old
`/control/bubble-room` grow-on-talk seam is deleted); `/control/touch`
`{part, kind, x, y, hold_ms}` forwards here off every UI thread;
`/control/sit-state` `{sitting}` reports the page finished blending.
`/control/music-control` `{action}` and `/control/music-state` `{}` drive the
song ticker through the hub (the Spotify round trip waits on the viewer HTTP
thread, never Qt); both answer with `{ok, now_playing}` so the page can
reconcile its optimistic play/pause flip. Desktop → page bridge commands:
`sit:<edge_y_css_px>` (re-sent when the edge moves ≥ 4 px), `stand`,
`touch-mode:<off|quiet|chatty>`, `music:state {json}` (the hub's now_playing,
forwarded from the events long-poll + seeded once at start,
docs/SPOTIFY_NOTES.md), `music:ticker:{0,1}` (tray Music ▸ Show song ticker).

## Read aloud (docs/READ_ALOUD.md)

Reading a document aloud is a **desktop** feature (the files live on the
PC); the hub keeps the **bookmarks**, the **uploads**, the web *Reading*
section, the `reading_list` tool, the intent pre-acts, and synthesizes each
spoken chunk (`POST /api/tts` with `speed`). The hub never holds a book in
memory and never sees the book's text in the transcript.

### The bookmark object (owner-wide, not per-persona)

```json
{
  "doc_key": "9f2c…(32 lowercase hex)",  // first 32 hex of sha256 over the raw file bytes
  "title": "Dune",
  "source": {"kind": "file", "path": "/home/user/Books/dune.epub"},
  "format": "epub",                     // txt md epub docx odt rtf html pdf doc
  "size_bytes": 812345,
  "chapters_total": 24,
  "chapter_index": 2,                   // 0-based
  "chapter_title": "The Spice",
  "paragraph_index": 14,                // 0-based within the chapter
  "sentence_index": 1,                  // 0-based within the paragraph
  "progress": 0.137,                    // 0..1, client-computed
  "status": "paused",                   // reading | paused | stopped | finished
  "persona": "riko",                    // last persona that read it (informational)
  "created_at": "2026-11-18T10:00:00Z", "updated_at": "…", "last_read_at": "…"
}
```

`source.kind` is `file` (`path`), `obsidian` (vault-relative `path`),
`kate` (`path` of the file open in the editor) or `upload`
(`{kind, upload_id, filename}`). Timestamps are hub-set: `PUT` bodies carry
the fields above **minus timestamps**, optionally plus
`"announce": "start" | "resume"`. All types/ranges validate → `422`
(unknown keys included, so a client typo cannot hide a real field).

### Routes

| route | behaviour |
|---|---|
| `GET /api/reading` | `{bookmarks: [...]}` newest `last_read_at` first; `?status=reading\|paused\|stopped\|finished` (anything else → `422`) |
| `GET /api/reading/{doc_key}` | the bookmark or `404`; malformed doc_key → `422` |
| `PUT /api/reading/{doc_key}` | upsert, returns the stored bookmark; `created_at` survives updates, `last_read_at` bumps when the new `status` is `reading`. With `announce` (needs an existing `persona`, else `422`) appends ONE grey history row (below). Publishes `reading_changed {doc_key, op:"saved"}` |
| `DELETE /api/reading/{doc_key}` | `204` (`404` if unknown); publishes `reading_changed {doc_key, op:"deleted"}` |
| `POST /api/reading/{doc_key}/resume` | `{delivered: bool, reason?}` — when a registered **online** client offers `read_aloud`: publishes `reading_resume {doc_key, title, source}`, marks `last_read_at`, `{delivered: true}`; otherwise `{"delivered": false, "reason": "no desktop online"}` |
| `POST /api/reading/uploads` | multipart field `file`; **streamed to disk** under `<data>/reading_uploads/` in 1 MiB chunks (never `await file.read()` of the whole thing), hashed sha256 on the way; extension must be a supported format else `415`; above settings `reading.max_upload_mb` (default 512) → `413` (the partial `.part` file is removed). → `201 {id, filename, format, size_bytes, sha256, created_at}` with `id` like `u_1a2b3c4d5e6f` |
| `GET /api/reading/uploads` | `{uploads: [...]}` newest first |
| `GET /api/reading/uploads/{id}` | streams the file (`404` if the row or file is gone) |
| `DELETE /api/reading/uploads/{id}` | `204`, removes row + file |
| `POST /api/reading/uploads/{id}/read` | optional body `{chapter?: int ≥ 0}` (bad → `422`); online `read_aloud` client → publishes `reading_start {upload_id, filename, format, chapter?}` → `{delivered: true}`; otherwise `delivered:false, reason:"no desktop online"` |

### The announce history row

`PUT` with `announce` appends exactly ONE message to `persona`'s chat,
rendered grey like the touch note: `role: "system"`, `source: "reading"`,
`content` = `Reading *Dune*, chapter 3 (The Spice).` (start) or
`Carrying on with *Dune*, chapter 3.` (resume — chapter numbers 1-based in
the text, the bookmark keeps 0-based indexes), `meta.reading = {doc_key,
title, chapter_index, chapter_title, op}`. It is the only reading trace in
the transcript: reading **never** writes long-term memory facts and the LLM
never sees the book's text — only this one line rides into the context
window (so "what were we reading?" works from history).

### Hub tool + pre-acts

- `reading_list()` (hub tool, `read` / permission ALWAYS): in-progress
  bookmarks (`status ≠ finished`, newest first, ≤ 10) as
  `{message, items: [{title, chapter, chapters_total, progress_pct, last_read}]}`
  with a one-line `message` ("You're 14% into Dune (chapter 3 of 24), last
  read yesterday."). It reads the hub store only — never wakes a desktop.
- **Reading pre-act** (hub/server.py `run_chat_turn`, like the workspace
  pre-act): `hub/intents.py` conservatively matches imperative reading
  CONTROLS (pause / stop / resume·continue reading / skip·back a paragraph /
  next·previous chapter / "go to chapter N" / "where are we in the book")
  and STARTS ("read me X", "read out X", "read aloud X", "read <path>",
  "read the file in Kate", "carry on with my book", "continue reading X",
  with Whisper normalisation: fillers, vocatives, trailing "please/now",
  number words "chapter three"). When an online client registered the
  desktop tools, the hub runs the call itself through the client-tool
  channel (logged `auto`, chip `desktop__read_aloud` /
  `desktop__reading_control`; args per docs/READ_ALOUD.md: start =
  `{query?, path?, source?, chapter?, from_start?}`, control =
  `{action, chapter?}`) and injects the tool's `message` into the system
  prompt so her reply is ONE honest short line. Mentions ("I read a book
  yesterday") and questions ("what are you reading?") never pre-act — the
  second is a `reading_list`/`reading_status` read. **Timer-fired turns
  never pre-act** (docs/TIMERS.md chain guard). The claim vocabulary
  ("starting chapter three", "picking up where we left off", "pausing the
  book", "I'll read it to you") is wired into the claimed/promised-action
  guards (docs/API.md *Claimed-action guard* machinery, same nudge/retry).
- **Reading-status pre-fetch** (honesty, docs/READ_ALOUD.md): state
  QUESTIONS — "have you read it out?", "are you reading (it)?", "is it
  reading?", "did you finish?", "what are you reading?" — are READS. When
  an online client registered `reading_status`, the hub calls it itself
  (read-only, logged `auto (hub pre-act)`, chip `desktop__reading_status`,
  rides `tools_used` with `auto: true`) and injects its payload as the
  truth the reply must match; a failed read injects "say you cannot see
  the reading state". Offline desktop: fall back to the hub's newest
  bookmark, but only inside the control-window age
  (`hub/reading.within_control_window`); no fresh state → no injection.
  The claim vocabulary gained ACTIVE-reading claims ("it's reading right
  now", "reading it now", "I'm still reading it"): such a reply on a turn
  that ran no successful `read_aloud`/`reading_control` while the live
  state is not `reading` gets one guard retry with the state nudge.
  Timer-fired turns never pre-fetch.
- The desktop's `read_aloud` only marks a document `finished` (and
  `progress: 1.0`) after the page reported every chunk played to its end
  (viewer `/done {reason:"ended", clip}` contract, docs/READ_ALOUD.md
  *Play reports*); a failed play leaves the bookmark `paused` mid-sentence,
  so a bookmark's status/progress is honest state for these answers.

### Events

- `reading_changed {doc_key, op}` — `op` = `saved` / `deleted`; refresh any
  cached bookmark list.
- `reading_resume {doc_key, title, source}` — the desktop re-resolves the
  source and resumes narration.
- `reading_start {upload_id, filename, format, chapter?}` — the desktop
  streams the upload down (`GET /api/reading/uploads/{id}`) and reads it.

```bash
DOC=9f2c0000000000000000000000000000     # 32 lowercase hex
curl -s -H "$AUTH" -X PUT "$HUB/api/reading/$DOC" \
  -H 'content-type: application/json' \
  -d '{"title":"Dune","source":{"kind":"file","path":"/home/user/Books/dune.epub"},
       "format":"epub","chapters_total":24,"chapter_index":2,
       "chapter_title":"The Spice","progress":0.137,"status":"paused",
       "persona":"riko","announce":"start"}'
```

## Custom animations (docs/SELF_ANIMATION.md)

Persona-owned, hub-validated keyframe animations, **scoped to one VRM
model**: `model_sha256` is the sha256 of the persona's stored avatar bytes
— the very file `GET /api/personas/{id}/avatar` serves — and personas
without an uploaded avatar use `'default'`. Swapping the avatar does not
delete anything: the old rows simply belong to another model (list them
with `?model=all`; the `adapt_animation` tool copies one over, re-clamped).

```bash
curl -s -H "$AUTH" "$HUB/api/personas/riko/animations"
# {"model_sha256":"9f2c…","animations":[{"id":3,"persona_id":"riko",
#   "name":"victory_dance","description":"both fists up, little hop",
#   "duration_s":2.4,"loop":false,"ease":"smooth","status":"draft",
#   "keyframes":[{"t":0.0,"bones":{},"expression":{}}, …],"created_at":"…",
#   "model_sha256":"9f2c…","updated_at":"…"}]}
#   ?model=all → every model; ?model=<sha|default> → that one;
#   ?status=kept|draft filters (default: all). Default scope = current model.

curl -s -H "$AUTH" -X POST "$HUB/api/personas/riko/animations" -d '{
  "name":"victory_dance","description":"both fists up, little hop",
  "duration_s":2.4,"loop":false,"ease":"smooth",
  "keyframes":[{"t":0.0,"bones":{},"expression":{}},
               {"t":0.6,"bones":{"leftUpperArm":[0,0,70]},"expression":{"happy":0.8},
                "hips_y":0.04},
               {"t":2.4,"bones":{},"expression":{}}]}'
# 201 {"animation":{…,"status":"draft"},"clamped":["spine.x 90 clamped to 15"]}
#   out-of-range bone angles CLAMP (the notes list every clamp); structural
#   errors → 422 {"detail":"animation_error: <what to fix>"}; duplicate name
#   on this model → 409; reserved/built-in gesture names rejected. Saved as
#   draft unless settings.animations.auto_keep → kept.

curl -s -H "$AUTH" -X PUT "$HUB/api/personas/riko/animations/victory_dance" \
  -d '{"status":"kept"}'                          # Keep (or {"name":…}, {"description":…})
#   only name/description/status are editable (unknown keys → 422); a new
#   name must match ^[a-z][a-z0-9_]{1,31}$ and not be a reserved gesture/
#   action name; collision on this model → 409. ?model=<sha> targets another
#   model's row.
curl -s -H "$AUTH" -X DELETE "$HUB/api/personas/riko/animations/victory_dance"   # 204 / 404
curl -s -H "$AUTH" -X POST "$HUB/api/personas/riko/animations/victory_dance/preview"
# {"ok":true,"persona_id":"riko","name":"victory_dance","model_sha256":"9f2c…"}
#   publishes an `action` event through the SAME channel chat replies use:
#   actions:[{"name":"victory_dance","at":0.0,"type":"gesture",
#             "custom":true,"preview":true}]
```

In replies, `[act:victory_dance]` resolves only against the persona's
**kept** animations on the **current model** (docs/BODY.md tags, hub/body
.py): the action entry gains `type:"gesture", custom:true` and rides
`turn_finished.actions`. `create_animation` makes the turn itself carry the
preview play action above. The five craft tools are listed under *Tools*;
the web page has an **Animations** tab (Preview / Keep / Rename / Delete).
Every change publishes `animations_changed`; a persona delete drops all of
its animation rows (generated clips included — their files on disk go too).

### Generated animations — VRMA clips (docs/SELF_ANIMATION.md Round M2)

When the motion service is configured (env `RIKO_MOTION_URL` +
`RIKO_MOTION_KEY`, see *Motion service* below), she can also **generate**
real full-body motion from a text description. A generated row is a
different **kind**: `kind:"vrma"`, `source:"motion"`, **no model hash** —
the clip retargets to ANY avatar, so it lists (and plays) on every model
of the persona, and `model_sha256` reads `null`:

```bash
curl -s -H "$AUTH" "$HUB/api/personas/riko/animations?model=any-sha-here"
# {"model_sha256":"…","animations":[{…,
#   "name":"gen_wave","description":"waves hello with the right hand",
#   "duration_s":2.0,"loop":false,"kind":"vrma","source":"motion",
#   "model_sha256":null,"status":"draft","keyframes":[]}, …]}
#   every model-scoped listing includes the vrma rows.

curl -s -H "$AUTH" "$HUB/api/personas/riko/animations/gen_wave/vrma" \
  --output gen_wave.vrma
# the stored binary glTF (.vrma) bytes; 404 for keyframe rows or a missing
# file. The bytes live on disk under the hub data dir (animations/), never
# in the DB row; the desktop downloads and caches by persona/name.

curl -s -H "$AUTH" -X POST "$HUB/api/personas/riko/animations/gen_wave/preview"
# publishes actions:[{"name":"gen_wave","at":0.0,"type":"gesture",
#                     "custom":true,"preview":true,
#                     "vrma_url":"/api/personas/riko/animations/gen_wave/vrma",
#                     "duration_s":2.0,"loop":false}]
#   a vrma preview carries vrma_url/duration_s/loop instead of an inline
#   `animation` doc: the client fetches the clip (cached) before playing.
#   The chat-turn generate_animation preview action has the SAME shape.
```

Names are unique per persona **across both kinds** (a `vrma` row blocks a
keyframe row of the same name on any model and vice versa). PUT/DELETE and
the keep/delete/list tools address vrma rows by name exactly like keyframe
rows; `adapt_animation` on a generated clip answers that it **already works
on every model** (nothing to copy). The web page's Animations tab tags such
rows **generated · every model**. The hub-side prompt rewrite is
deterministic ("waves hello" → "a person waves hello", ≤30 words, names
stripped); the motion service itself (MoMask → VRMA, repo `motion/`) speaks
`POST /generate {text, seconds, seed?, loop?}` → `{fps, frames, seconds,
ms, vrma_b64}` with bearer auth, and refuses with `503 gpu busy` — which
she reports as "try again shortly".

**Whole-body turn moves (docs/SELF_ANIMATION.md Round M3):** requests for
spin/twirl/turn-around/dance/walk-style moves are matched deterministically
(including a short "yes please!" that confirms a move ask from the previous
user turn) and pre-select `generate_animation` via a system hint carrying
the owner's words. Keyframes **cannot** turn the whole body (no root-yaw
channel; hips Y clamps to ±60°), so `create_animation` with a turn-shaped
name/description is *redirected* to `generate_animation` while the service
is healthy (result says `redirected_from` + `kind:"vrma"`) and fails with a
plain tool error naming `generate_animation` while it is down; keyframe
lint adds the same hint. Turn descriptions are generated from a **screened
prompt+seed** pinned in `hub/animations.py` (`TURN_MOVE_PROMPT/SEED/
SECONDS`, screened over a live prompt×seed sweep; MoMask is deterministic
per seed) because the raw rewrite only half-turns on most seeds. A reply
that narrates a spin/twirl (`*does the little spin…*`, "I just spun
around") while no turning clip ran this turn is re-run once by the claim
guard — even when a keyframe tool was called.

## Voice & audio (docs/VOICE.md)

The **hub is the only component that talks to Breeze-TTS-2** (the GPU-side
TTS server). Clients never speak TTS dialect: they fetch the hub's audio
URLs and always receive properly-headed 24 kHz mono WAV bytes. Breeze
speaks **English and Chinese only**; its weights are **non-commercial**.

**Fetch rule:** when `audio_url` comes back non-null, `GET` it once (with
the hub key), cache the bytes keyed by the URL, and play locally. The first
fetch of a URL blocks while the hub synthesises once (can take seconds on
GPU contention — do it off the UI thread); every later fetch is a cached
file read. Include `?v=<voice_version>` when you have it — the hub ignores
the value but you get free cache-busting when her voice changes. `409`
means this persona's voice is `off`; `503` means hub-wide TTS is off and
nothing was synthesised.

### GET /api/messages/{id}/audio

The WAV of one **assistant** message in its persona's voice. `404` for user
messages / unknown ids. It speaks the message's `speech` text, never its raw
`content` (see *POST /api/chat → ChatResult*): no spoken URLs, markdown or
emoji. Cache key server-side is `(message_id, voice_version, emotion,
speech-rules version)`: editing the persona voice — or the hub upgrading its
speech rules — re-synthesises on the next fetch; old replies keep their old
audio until asked again. The stored emotion adds a matching delivery hint to
the synthesis (see *Emotion tags*) — the tag itself is never spoken.

### GET /api/messages/{id}/audio/stream

The same audio as `GET /api/messages/{id}/audio`, **forwarded while Breeze
is still generating it** (docs/VOICE_STREAM.md, round VS1) — this is what a
result's `audio_stream_url` points at. Same hub-key auth, same cache key,
spoken text and emotion hint, same errors: `404` unknown id / user message /
persona gone, `409` voice `off` or nothing speakable, `503` TTS off /
unconfigured / Breeze unreachable or busy, `502` any other Breeze failure
before the first audio byte. Breeze `409` (busy) is retried with backoff
and a clone `404` re-registers the voice once, exactly as for `/audio`.

- **Cache hit** → the cached WAV as a normal file response
  (`X-Riko-Audio-Source: cache`, `Content-Length` set,
  `X-Riko-Audio-Estimate-S` = the file's EXACT duration).
- **Cache miss** → `200`, `Content-Type: audio/wav`, chunked transfer (no
  `Content-Length`), `X-Riko-Audio-Source: stream`, `Cache-Control:
  no-store`, `X-Riko-Audio-Estimate-S: <float seconds>` (spoken chars ÷
  16.5, min 0.5 — calibrated on a 253-char reply that played 15.0–15.6 s).
  The body is Breeze's own progressive WAV, byte for byte: a 44-byte RIFF
  header whose RIFF and `data` size fields are `0xFFFFFFFF` (unknown
  length), then **s16le mono 24 kHz PCM** as it is generated (a tiny first
  chunk, then roughly every 2 s of audio). Do not trust the header sizes;
  the real duration is (body bytes − 44) ÷ 48000 s once the body ends.
- **Truncated body = error.** When Breeze fails after audio has started,
  the hub aborts the connection without the terminating chunk; clients must
  treat a body that does not end cleanly as a failed clip, never as a short
  one. Nothing is cached in that case.
- **Tee + cache:** on a clean end the hub re-encodes the streamed bytes
  exactly as `/audio` does and writes the same cache file, so a later
  `/audio` (Show, web page, replays, a desktop fallback) is a cache hit and
  is never synthesised twice. A client that disconnects mid-stream does not
  stop the hub: it keeps reading Breeze to the end and still writes the
  cache.
- **Single flight per cache key:** one Breeze request per clip. A
  `GET …/audio` arriving while a stream (or another `/audio`) is making the
  same clip waits for it (bounded by the TTS timeout, then `503`) and serves
  the finished file; a second `GET …/audio/stream` JOINS the in-flight one
  (gets the buffered bytes from the header on, then live); a stream request
  arriving while a plain `/audio` synthesises waits and gets the file
  (`X-Riko-Audio-Source: cache`).

### GET /api/personas/{id}/greeting/audio

Same, for the greeting (`?v=` informational). This is what a switch's
`audio_url` points at.

### POST /api/tts

One-shot WAV for a line that is not in any transcript (client-side
narration): body `{"text": "…", "persona": optional id, "emotion": optional
one of the emotion ids, "speed": optional 0.5–2.0}`, ≤ **5000 characters**
of raw text (`422`), never cached, `Content-Type: audio/wav`. The text goes
through the same spoken-text cleaner as chat audio (including the 2500-
character spoken cap), so posting a raw reply (markdown and all) still
speaks clean words; nothing speakable after cleaning → `422`. The `emotion`
only steers delivery (same hint as below); unknown emotion → `422`.
`speed` (docs/READ_ALOUD.md, the narrator's rate control) is a pitch-
preserving time-stretch of the finished WAV — the hub image has no ffmpeg,
so it runs a numpy WSOLA; the pitch survives, the duration scales by
`1/speed`. `speed: 1.0` (or omitted) returns the bytes unchanged;
out-of-range or non-numeric → `422`.

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"text":"Hmph!","persona":"asuka"}' $HUB/api/tts -o line.wav
```

### GET /api/tts/status

`{"enabled": bool, "reachable": bool, "base_url": "…", "voices": n}` — the
web page's red/green dot. Cheap; `reachable` costs one breeze `/health`.

### PUT /api/personas/{id}/voice

Partial body over `{mode, description, style, ref_text, seed, cfg_scale}` —
`has_reference` is read-only, other unknown fields `422`. `mode`:
`design` (speak from `description` + fixed `seed`), `clone` (needs a stored
reference clip, else `422`), `off` (this persona never gets audio). Only a
**real change** bumps `voice_version` and `state.version`. `cfg_scale`:
number in `(0, 10]` or `null` = breeze default.

### PUT /api/personas/{id}/voice/reference

Multipart `file` + form field `ref_text` (**the clip's exact transcript**,
required). wav/flac/ogg (mp3 when the hub's libsndfile supports it),
**3–30 s**, ≤ 20 MB — downmixed to mono WAV and stored permanently as the
persona's voice source. The hub registers it on breeze **before** touching
anything: a breeze error leaves the persona exactly as it was. On success
the Persona comes back with `voice.mode: "clone"`, the new `ref_text`, and
`voice_version` +1.

```bash
curl -s -X PUT -H "$AUTH" -F 'file=@clip.wav' -F 'ref_text=Exactly what she says.' \
  $HUB/api/personas/asuka/voice/reference
```

`GET` the same path downloads the stored clip (`404` when none); `DELETE`
drops it and returns the persona to `design` mode (`voice_version` +1).

### POST /api/personas/{id}/voice/preview

`{"text": optional, "voice": optional}` — one uncached WAV in this persona's
voice (default text: the greeting). Works even when `mode` is `off`, so you
can audition before enabling.

The optional `voice` override — `{mode, description, style, ref_text, seed,
cfg_scale}`, any subset — is applied on top of the stored voice for **this
one synthesis only**: validated exactly like `PUT /voice` (bad values →
`422`), then thrown away. Nothing is stored, `voice_version`/`state.version`
do not move, and the WAV is not cached. That is how the web page's Preview
plays what you are currently editing, before you press Save. A `clone` mode
(effective after the override) with no stored reference clip → `422`.

```bash
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"text":"Try me first.","voice":{"mode":"design","description":"A gruff captain.","seed":4242}}' \
  $HUB/api/personas/riko/voice/preview -o try.wav
```

Other errors are like `/api/tts` (`503` TTS off/unreachable, `502` breeze
failed).

### POST /api/personas/{id}/voice/lock

`{"text": optional}` — **freeze a designed voice**: the hub says `text`
(default the greeting) once in the current design, stores that take as the
reference clip (`ref_text` = the text), registers it, and switches the
persona to `clone`. `409` unless `mode` is `design`. Do this once per
persona when the user is happy with the voice — clones are what survive
breeze restarts (the hub re-registers from the stored clip on demand).

**Breeze hiccups are the hub's problem, not yours:** a voice that vanished
from breeze (restart) is silently re-registered from the stored clip and
retried once; "all slots busy" (409 from breeze) is retried with backoff.
Persistent failures surface as `502 {"detail": …}` on audio routes, and an
unreachable breeze as `503`.

### Voice cache

Cached WAVs live hub-side under `data/audio/` capped at 500 MB (oldest
evicted). Deleting a persona or clearing its history deletes its cached
audio and stored clip with it.

## Switching semantics (what `POST /api/chat` intercepts)

Before touching the LLM the hub normalises `text`: lower-case, trim, strip
trailing `.!?,`. The message is a **switch command** when either:

1. it equals a persona's `keyword`, `name` (lower-cased) or `id` exactly —
   `"Asuka!"` → `asuka`; or
2. it matches `^(<switch phrase>)\s+(.+)$` and group 2 (normalised the same
   way) equals a persona's keyword/name/id — `"switch to asuka"`,
   `"I want to talk to Asuka?"`.

Switch phrases are configurable (`PUT /api/settings`, `switch_phrases`; an
empty list resets them to the defaults — they cannot be switched off). On a
switch nothing is written to history, so persona changes are invisible in the
transcript; each persona has its own isolated memory. Anything else is a
normal chat turn — `"asuka is loud, but tell me a joke"` does **not** switch.
Switching to the already active persona still returns `switched: true` (so a
client can replay the greeting) but leaves `state.version` alone.

## Error codes

| code | meaning | body |
|---|---|---|
| `400` | malformed JSON body, bad query params, bad avatar/reference file or size, missing `ref_text` | `{"detail": "…"}` |
| `401` | missing/wrong hub key | `{"detail": "invalid api key"}` |
| `404` | unknown persona id/keyword, unknown message id, missing reference clip | `{"detail": "…"}` |
| `409` | persona slug exists / delete of last persona / voice lock on a non-design voice / audio for a persona with `voice.mode: "off"` | `{"detail": "…"}` |
| `422` | validation (empty name, bad import rows, non-object extra_body, empty `text`, over-long `/api/tts` text, over-long persona `appearance`, bad voice/tts field values, bad client registration incl. malformed `body`) | `{"detail": "…"}` (FastAPI may return its own validation shape) |
| `502` | LLM call failed — **nothing was stored**, safe to retry. Also: breeze synthesis/registration failed | `{"detail": "<ExceptionType>: <reason>"}` |
| `503` | no `llm.base_url` configured; or TTS off/unreachable on an audio route | `{"detail": "LLM not configured"}` / `{"detail": "TTS …"}` |

## Emotion tags

When a persona has `emotes: true` the hub adds one line to the system prompt:
the reply must open with exactly one tag from a **fixed set** —
`neutral, happy, teasing, annoyed, sad, surprised, thinking, embarrassed` —
e.g. `[teasing] Sure thing, senpai.` The hub then:

* **strips the tag** — `reply` / stored `content` / spoken audio never
  contain it (parentheses `(teasing)` are tolerated too);
* reports the parsed id as `emotion` in the ChatResult and on the stored
  Message (missing or unknown tag → `neutral`; `emotes: false` → always
  `neutral` and no prompt line);
* gives Breeze a matching *delivery hint* in `instructions` (e.g. "with a
  playful, teasing lilt") — the emotion changes the voice, not the words;
  the audio cache key includes the emotion.

**Client job:** map `emotion` → your VRM expression blendshapes. It is plain
metadata — you never parse the text, and old clients that ignore it keep
working. The set matches StoryLine's emotion vocabulary, so a client can
share its expression table.

## Body actions (embodiment, docs/BODY.md)

When an **embodied client** (the desktop avatar) is online it registers the
gestures it can actually play (see *Client tool channel*, step 1: the
optional `body` object). The hub keeps each online client's body; the
**body set** is the union of the online clients' `actions` and is **empty
when no embodied client is online** — a client going offline removes its
actions from the set immediately. `GET /api/tools` reports the current set as
`body_actions`.

**Prompt.** When the body set is non-empty *and* the persona has
`embodied: true`, the system prompt gains a short block naming the actual
actions ("You have a 3D body… Available actions: wave, think, nod, …"), so
the model pepper its reply with action tags. When the current user message
explicitly asks her body for one of those actions, the block also gains a
one-line nudge (`The user just asked you to wave: include [wave] in your
reply.`). The persona's `appearance` line (`Your appearance: …`) is appended
whenever `appearance` is non-empty — body online or not.

**Parsing (what the hub accepts).** Applied to the final reply *after*
emotion-tag stripping; names are matched case-insensitively, hyphens and
spaces fold to `_`:

| model writes | in body set | not in body set |
|---|---|---|
| `[wave]` anywhere in the reply | action `wave` | known gesture name → **stripped + logged as ignored**; otherwise left in the text untouched (`[sad]`, `[note]`, `[Stardust](url)` survive) |
| `[action:spin]` / `[action-spin]` | action `spin` | **always stripped**, logged as ignored (an explicit request the body can't do) |
| `*waves*` `*nods*` `*thinks*` `*shakes head*` `*stretches*` `*looks around*` `*laughs*` `*pouts*` `*touches hair*` | mapped via the verb table (`waves → wave`, …) and stripped | stripped + logged as ignored |
| `*smiles*` (not in the verb table) | left alone (prose emphasis survives) | |

Clean text: no tags/asterisk actions remain in stored or spoken text
(spaces/punctuation collapsed; Breeze audio is built from the clean text).
**Limits:** at most 3 actions per reply (extras dropped), adjacent
duplicates merged.

**Asked-for fallback (docs/BODY.md §3).** Whether the model emits tags is
stochastic (worse at high temperature), so the hub also inspects the **user's
message**: if it explicitly asks her body for an action of the current body
set — conservative imperative/request forms like "wave at me!", "can you
nod?", "give me a wave", "show me your thinking pose", "touch your hair"
(mentions do **not** count: "I waved at my friend", "what do you think?",
"wave function", "don't wave") — then:
* if the reply's `actions` already contain it, that action object gains
  **`"asked": true`**;
* if they don't, `{"name": ..., "at": 0.0, "asked": true}` is **added at the
  start of the reply** (within the 3-action cap).
The fallback never runs for a non-embodied persona, with no embodied client
online, or for a gesture outside the body set. `asked` is an **additive
field** — present only when `true`; action objects otherwise keep their
shape, so old clients ignore it. Embodied clients should treat
`asked: true` as the docs/BODY.md §5 "asked for" class: always play it,
bypassing cooldowns (this replaces client-side verb matching of the user's
text).

**Timing.** Each action carries `at`, the 0..1 fraction of the *cleaned*
reply's length where the tag appeared (`0` = before the first word). Clients
play it at `at * speech duration` — the hub does not know your audio length.

**Where actions show up:** `ChatResult.actions` (always present, `[]` when
none), `Message.actions` on stored assistant messages, `turn_finished`
events, and switch greetings (`[{"name": "wave", "at": 0.0}]` when the
persona is embodied and the body set has `wave`). On tool-loop turns actions
come from the **final** reply only. Like emotions, this is plain metadata:
`reply`/`content` never contain the raw tags and old clients that ignore
`actions` keep working.

**Client job (embodied clients):** play each action against the speech
(docs/BODY.md §5); ignore unknown names with a console note.

## Tools

The hub runs an OpenAI function-calling loop inside `POST /api/chat`: the
model may call tools, the hub executes them and feeds the results back, and
only the final text answer is stored/spoken. Stored history keeps only your
message + the final reply + a compact `tools_used` list; the full trace goes
to the tool log. Tool/web results are wrapped as **untrusted data** (the
model is told they are not instructions), **shaped per tool** before it
enters the conversation (`hub/tool_output.py`: `web_search` keeps
title/url/snippet ≤ 200 chars; `fetch_page` keeps readable text only; MCP/HA
results additionally drop ids, timestamps and schema echoes; unknown tools
get the generic compactor — null/empty fields dropped, whitespace collapsed,
compact JSON separators), then capped at `max_result_chars` (default
**2000**; `fetch_page` rides its own `fetch_page_max_chars`, default 4000)
with the note `[Output truncated at N chars. Call again with a narrower
query for specific parts.]`. Compaction happens **once, at insert time**:
messages already sent inside the turn are never re-edited (prompt-cache
rule), and while the in-turn message list exceeds `turn_budget_chars`
(default 24000) each NEXT inserted result rides a quarter cap instead of
earlier results being shortened. Stored history keeps no tool messages at
all (pinned by `tests/test_hub_tool_output.py`).

Built-in hub tools:

| tool | what it does |
|---|---|
| `web_search` | SearXNG JSON search → `{results: [{title, url, content}]}`. Needs a `searxng_url` setting/env (`RIKO_SEARXNG_URL`); **not offered** when unset |
| `fetch_page` | GET a URL, extract readable text (title + paragraphs/heads/lists, ≤ 20 000 chars, ≤ 10 MB, ≤ 20 s). Refuses loopback/private IPs unless `allow_private_fetch` |
| `get_time` | hub clock as ISO-8601 with UTC offset |
| `research` | multi-step web research (docs/CONTEXT_BUDGET.md CB2): runs `web_search` + `fetch_page` in a FRESH message list (no persona, no history, same settings as the turn) on its own step/time budget, returns only a ≤ 1500-char summary + source URLs; raw pages never enter the conversation. Needs a `searxng_url`; **not offered** when unset |
| `create_animation` / `keep_animation` / `delete_animation` / `list_animations` / `adapt_animation` | custom animation craft (see *Custom animations* below); `delete_animation` defaults to `ask` |
| `generate_animation` | text-to-motion generation (Round M2, docs/SELF_ANIMATION.md): saves a model-independent VRMA draft via the motion service and carries its preview. Offered ONLY while `RIKO_MOTION_URL`+`RIKO_MOTION_KEY` are set and the service's cached `/health` is ok (re-checked at most every 60 s); PREFERRED over `create_animation` for "make up / invent / generate a move" asks AND for whole-body turn/travel moves (spin, twirl, turn around, dance, walk — Round M3; a turn-shaped `create_animation` doc is redirected here) |
| `spotify_play` / `spotify_control` / `spotify_now_playing` / `spotify_devices` / `spotify_transfer` / `spotify_like_current` / `spotify_playlists` | music over the Spotify Web API (see *Spotify* above); **not offered** until Spotify is configured, always listed for permissions |
| `reading_list` | in-progress read-aloud bookmarks → `{message, items:[…]}` (see *Read aloud* above); reads the hub store only, never wakes a desktop |

Permissions per tool name, effective policy (`GET /api/tools` shows all of
it): an explicit `settings.tools.permissions[name]` wins (`always` / `ask` /
`never`); otherwise hub tools are `always`, client tools default from their
declared `risk` (`read` → `always`, `act` / `danger` → `ask`). `never` tools
are never offered; `ask` waits for a human yes/no over the client-tool
channel (see below) — up to 120 s, then treated as *not approved*.

Function-calling health: `GET /api/tools/status` →
`{"function_calling": "ok" | "rejected" | "unknown"}`. If the model server
400s the `tools` parameter itself the hub falls back to plain one-shot
answers and marks `rejected` until a later turn works again.

```bash
curl -s -H "$AUTH" $HUB/api/tools
# {"tools":[{"name":"web_search","source":"hub","risk":"read","permission":"always","available":true,"description":"…"}, …],
#  "settings":{…merged tools block…},"function_calling":"ok",
#  "body_actions":["wave","think","nod",…]}   // online body set (see *Body actions*)

curl -s -H "$AUTH" "$HUB/api/tools/log?limit=50"
# {"entries":[{"id":9,"created_at":"…","persona":"riko","tool":"web_search",
#   "source":"hub","arguments":"{\"query\": \"tokyo weather\"}","ok":true,
#   "error":"","ms":812,"approval":""}, …]}
# entries also carry source:"client" rows; approval is "", "approved",
# "denied" or "not approved" for gated calls
```

## MCP servers (the hub as an MCP client)

The hub can connect to external **MCP servers** and offer their tools to the
model next to the built-in ones. Configure them in **Settings > MCP** on the
web page (rows save immediately) or over the API. The MCP SDK is imported
lazily: without the `mcp` package installed the hub still boots and runs, and
every configured server reports `state: "unavailable"` with error
`"mcp package not installed"`.

Server shape (in `settings.mcp.servers`; the whole list is replaced on every
`PUT`, values of `env`/`headers` are **write-only** — with one exception, the
`${NAME}` placeholders below):

```json
{"name": "time",                     // [a-z0-9_-]{1,32}, unique
 "transport": "stdio",               // or "http" (streamable-HTTP)
 "command": "uvx", "args": ["mcp-server-time"],   // stdio only
 "env": {"TZ": "Asia/Tokyo"},        // stdio only; extra env for the child
 "url": "http://127.0.0.1:8931/mcp", // http only (http/https)
 "headers": {"X-Key": "***"},   // http only; extra request headers
 "enabled": true,
 "default_permission": "always",     // optional soft default for this server's
                                     // tools: always|ask|never (empty = per
                                     // tool risk); beaten by tool_permissions
                                     // and the global tools.permissions map
 "expose": "meta",                   // optional tool OFFER mode: raw|meta
                                     // (empty = default — `meta` for
                                     // homeassistant, `raw` for every other
                                     // server; see "Tool exposure mode")
 "gating": "relevant",               // optional OFFER gating: always|relevant|
                                     // never (empty = default — `relevant` for
                                     // proxmox/opnsense/linux, `always` for
                                     // homeassistant and unknown servers; see
                                     // "Tool-pack gating")
 "tool_permissions": {"delete_file": "never"},     // per *server-side* tool name,
                                                   // always|ask|never; beats the
                                                   // global tools.permissions map
 "timeout": 60}                      // per-call seconds, ≥ 1
```

**`${NAME}` placeholders in `env`/`headers` values** are secrets-by-
reference: at connect time the hub expands `${NAME}` from its own process
environment (names must match `^[A-Z][A-Z0-9_]{0,63}$`; anything else stays
literal). A missing variable puts the server in
`state: "error"` with `error: "missing env NAME"` — names only, never a
value — and the rest of the hub keeps running. The expanded value is never
stored, logged or returned: `GET /api/settings` keeps exactly what you saved.
A value that is pure literal text + placeholders (e.g.
`Bearer ${RIKO_HA_TOKEN}`) is **not masked** on reads, because the raw
template holds no secret; a value with any real characters in it masks as
the usual write-only bool. This is how the Home Assistant token stays in
`~/AI/Docker/riko-hub/.env` and out of the database and the web page.

How the tools join the loop:

- Model-facing name is **`mcp_<server>__<tool>`** (sanitized to
  `[A-Za-z0-9_-]{1,64}`), e.g. `mcp_time__get_current_time`. Home
  Assistant's own domain prefixes survive: `intent__HassTurnOn` becomes
  `mcp_homeassistant__intent__HassTurnOn`.
- Risk comes from the server's tool annotations: `readOnlyHint` → `read`
  (offered `always`), `destructiveHint` → `danger`, otherwise `act`. The
  permission ladder per tool: `tool_permissions` override → saved global
  `tools.permissions` → the server's `default_permission` → risk default
  (`always` for `read`, else `ask`). `never` hides the tool entirely. `ask`
  approvals ride the same `__approval__` client channel as client tools.
- **Prompts travel too**: on (re)connect the hub fetches each ready server's
  MCP Prompts that need no arguments (`list_prompts`/`get_prompt`) and
  appends them to the system prompt as `Instructions from <server>:` blocks
  (≤ 1500 chars per server, ≤ 3000 total). Servers without prompt support,
  or with only templated prompts, are silently skipped. Resources are not
  auto-read — live-state tools cover that.
- Calls appear in `/api/tools`, `/api/tools/log` (`source: "mcp"`) and the
  events stream (`tool_started` with label `using <server>: <tool>`, or a
  readable phrase for Home Assistant tools, e.g. `turning on Kitchen light`
  from `intent__HassTurnOn` args `name`/`area`, `checking the house` for
  `GetLiveContext`); results are capped at `max_result_chars` and wrapped as
  untrusted like everything else. `tools.enabled: false` turns MCP tools off
  too.
- Lifecycle: connecting happens on a dedicated MCP event loop; a dead or
  silent server is retried with exponential backoff, the tool list refreshes
  on (re)connect and on `notifications/tools/list_changed` when supported,
  and a bad per-call outcome never kills the turn — the model just gets an
  error payload.

```bash
curl -s -X PUT -H "$AUTH" -H 'Content-Type: application/json' -d '{
  "mcp": {"servers": [
    {"name": "time", "transport": "stdio", "enabled": true,
     "command": "uvx", "args": ["mcp-server-time"]}]}}' $HUB/api/settings

curl -s -H "$AUTH" $HUB/api/mcp/status
# [{"name":"time","transport":"stdio","state":"ready","error":"",
#   "tools":1,"gating":"always","expose":"raw","last_ok":"2026-11-03T18:30:00Z"}]
# state: starting | ready | error | disabled | unavailable; error carries the
# last failure; gating is the effective offer gating (see "Tool-pack gating");
# expose the effective tool offer mode (see "Tool exposure mode"); last_ok is
# the time the server last listed its tools

curl -s -X POST -H "$AUTH" $HUB/api/mcp/time/restart   # force reconnect
# {"ok":true}   ·   404 unknown name   ·   409 disabled
```

A failed `PUT`/startup sync publishes an `mcp_error` event and (for a PUT)
answers `422` — a broken server never bricks chat. In Docker, stdio servers
run **inside the hub container**: `uvx` and `npx` are installed there and
their caches are writable under `/data` (see `hub/README.md`); an http server
pointing at the host needs a host-reachable URL.

#### Tool-pack gating (`mcp.<server>.gating`)

Owner decision: *"she should only get those tools when my message is about
them, but keep home assistant."* Measured live, every turn offered ~118 tool
schemas (~18.6k tokens) of which the homelab packs — 31 proxmox + 40
opnsense schemas — were ~11k, spent on turns about lamps. The hub therefore
decides **per chat turn** which MCP packs are *offered* (this is not a
permission: `gating` never approves a call, `default_permission`/
`tool_permissions` still decide that):

* `always` — offered every turn. Default for **homeassistant** and for every
  unknown/new server, exactly so existing setups keep their behaviour.
* `relevant` — default for the homelab admin packs (`proxmox`, `opnsense`,
  `linux`): offered only when the turn is about the pack.
* `never` — the pack is dropped from every turn (orthogonal to permissions).
  Blank/absent = the per-server default above; an explicit value always
  wins. `GET /api/mcp/status` rows carry the effective `gating` per server.

Relevance is deterministic and cheap — **no extra LLM call** (`hub/tool_gate.py`):
keyword/phrase match on the newest user message **plus the last 2 user
messages** (follow-ups like "and restart it" ride the window), against a
per-pack trigger vocab (server names, VM/LXC/node/backup/snapshot/storage
for proxmox; firewall/router/DHCP/DNS/VLAN/port-forward/WAN/LAN for
opnsense; systemd/nginx/cron for linux), plus the pack's own distinctive
tool-name tokens and the hub's homelab host aliases (a message naming a
known machine counts as about its admin pack). **Sticky**: once a pack
matched, it stays offered for the next 4 turns or 10 minutes (whichever ends
first) so a multi-turn admin session keeps its tools mid-session.

Round LAT2 tightened two things after the live incident "I was actually
asking what the time was." opened proxmox with `keyword:time` (harvested
from the tool name `get_node_time`) and then rode stickiness for 4 turns:

* **generic words never identify a pack** — tool-name tokens are harvested
  only when distinctive (length ≥ 5, off the generic-English/CLI stoplist:
  time, date, status, list, get, set, run, …); the trigger vocab, server
  name and host aliases are the *strong* half;
* **only a strong hit starts the sticky window** — a harvested tool-name
  hit offers the pack for that single turn with reason `toolname:<tok>` and
  never records stickiness.

**Hub built-in groups are gated too** (same gate, same sticky window, keys
`hub:music`, `hub:reading`, `hub:animation`, `hub:web`): the measured ALWAYS
set was still ~4.2k tokens of hub schemas every turn. Core hub tools
(`HUB_CORE_TOOLS`: get_time, weather, remember, recall, forget_fact, timer,
list_timers, cancel_timer) plus the client's persona/expression/desktop
tools are offered every turn; a niche group joins only when the message
carries its vocab (play/song/spotify/…; read/book/chapter/…; dance/wave/…;
search/google/news/…). **Client tools are never gated** — say/emote/
expression, desktop_*, read_aloud and the music handoffs are offered every
turn (pre-acts like "Pause." while reading, or a fired timer starting music,
carry no trigger vocab). Unknown hub tools stay core.

Consequences worth knowing:

* a model that calls a gated-out tool anyway gets the normal unknown-tool
  error (`unknown tool '<name>' (not offered this turn)`) — never a silent
  execution, never a crash;
* the stable-prefix ordering from *Prompt cache layout* is kept, and LAT2
  made it a hard rule: the tools array leads with the ALWAYS set — core hub
  tools in `HUB_CORE_TOOLS` order, always packs, gated groups/packs **at
  the end** — and online **client** tools ride the very END of the array
  (HA1: they are the only per-source scope in the offer, so keeping them
  out of the array's leading bytes lets a source-less prewarm still share
  the whole core prefix with the scoped real turn, and the same
  source/client still yields a byte-identical array); **`POST
  /api/chat/prewarm` sends the always-set for its `source`** (no user text
  to judge) and after a matched turn it *reads* the sticky window without
  consuming it, so for the same `source` the prewarm's tools array is
  **identical** to the next real turn's, and for a source-less prewarm it
  is a **leading slice plus the other devices' client-tool tail**;
* `GET /api/prompt/breakdown` reports the decision: `mcp_gating.packs[]` =
  `{server, offered, reason}` for both MCP packs and `hub:<group>` rows
  (`reason` is the trigger — `keyword:backup`, `toolname:rulesets`,
  `sticky: matched 1 turn(s) ago (3 left)`, `gating: always`, …). Add
  `&text=<message>` to see which packs a hypothetical turn would bring in;
  without `text` the base set is reported. LAT2 also made the breakdown
  report the **real** turn: `window` (the M2 history window actually sent,
  incl. summary), `recall` (the recall block size + fact/episode ids used)
  and `tools.by_pack` split into `hub:core`, `hub:<group>`,
  `client:<kind>[:group]` and `mcp:<server>`. HA1 finished the job:
  `history.count/chars` now ARE the real window (a live breakdown used to
  say `history.count: 200` = the raw store fetch while the turn sent
  16+summary); the raw fetch moved to `history.raw_store_slice` and the
  rolling summary is `history.summary_chars`.

```bash
curl -s -H "$AUTH" "$HUB/api/prompt/breakdown?text=how%20is%20the%20proxmox%20backup" \
  | jq '.mcp_gating.packs'
# [{"server":"homeassistant","offered":true,"reason":"gating: always"},
#  {"server":"proxmox","offered":true,"reason":"keyword:proxmox"},
#  {"server":"opnsense","offered":false,
#   "reason":"gating: relevant — no homelab keyword in the last 3 user messages and not sticky"}]
```

#### Tool exposure mode (`mcp.<server>.expose`) — HA1

`gating` decides *whether* a pack rides a turn; `expose` decides *what
shape* the pack has when it does. Two modes:

* `raw` (default for every server except `homeassistant`) — the server's
  tools are offered one-for-one as `mcp_<server>__<tool>`, exactly as the
  MCP `tools/list` returns them.
* `meta` (default for `homeassistant`) — the raw schemas are NOT offered.
  Instead the hub offers ~5 compact meta-tools (`hub/ha_meta.py`) that
  dispatch onto the SAME MCP connection: `ha_state` (live device states),
  `ha_control` (on/off/toggle/light/climate/cover/timer/broadcast, plus
  media pause/resume/next/volume while the backend exposes them),
  `ha_history`, `ha_logs` and `ha_admin` (date/time, health, integrations,
  search, service actions, templates). Measured live, the HA pack is 21
  schemas / ~16k chars ≈ 5.7k tokens on EVERY turn — ~80 % of a "what
  time is it" prompt on radiance (prefill ~1.4 s per 1k tokens cold); the
  meta pack is ~4k chars ≈ 1k tokens.

The permission model is unchanged: meta-tools call the MCP server like any
other MCP tool, so **only entities exposed to Assist remain reachable** —
an unknown/non-exposed name comes back as HA's own error, and the hub
never talks to Home Assistant over REST. Meta action enums only include
actions whose backend tools the ready server actually lists (media intents,
history and logs drop out when absent). Each meta-tool covers the raw
tools in `hub/ha_meta.py` (`_CONTROL_TOOLS`/`_ADMIN_TOOLS`); anything the
meta layer does not cover (rare admin shapes) is a documented raw-only
fallback: set `expose: raw` to get all 21 back. Per-server tool
permissions still apply: a `never` that uniformly covers a meta-tool's raw
tools hides that meta-tool; mixed overrides fall through to the server
default. `validate` accepts only `raw`/`meta` and `meta` only for
`homeassistant` (422 otherwise); blank = the per-server default.

In `meta` mode the MCP server's own `instructions` prompt (Home
Assistant's ~420-token Assist text, written for the raw tools) is replaced
in the stable prefix by a short hint describing the meta-tools. The pack's
gating vocab is unchanged — pack selection still reads the raw tool names.

Liveness: the manager keeps a connection warm with a `tools/list`
round-trip every `HEALTH_CHECK_S` (the MCP `ping` request was removed as
of protocol 2026-07-28 and logged a deprecation warning on every call).
A failed probe or a failed connect puts the server in `state=error` and
the supervisor retries with backoff (1 s → 60 s), so a backend that 502s
behind its reverse proxy recovers on its own — no manual
`POST /api/mcp/<name>/restart` needed.

### Built-in Home Assistant server (`RIKO_HA_URL` + `RIKO_HA_TOKEN`)

When both `RIKO_HA_URL` and `RIKO_HA_TOKEN` are set in the hub's environment
(the compose file passes them through from `~/AI/Docker/riko-hub/.env`) and
nothing named `homeassistant` is saved in settings, the hub offers a
built-in MCP server for Home Assistant's official **Model Context Protocol
Server** integration:

```json
{"name": "homeassistant", "transport": "http", "enabled": true,
 "url": "<RIKO_HA_URL>/api/mcp/assist",
 "headers": {"Authorization": "Bearer ${RIKO_HA_TOKEN}"},
 "default_permission": "always"}
```

- `/api/mcp/assist` is the integration's *Device control* endpoint: the same
  tools HA Assist has (`intent__HassTurnOn`, `light__HassLightSet`,
  `homeassistant__GetLiveContext`, …), restricted to the entities you
  exposed under **Settings > Voice assistants > Expose**. The integration's
  main endpoint `/api/mcp` exposes more; add it as a normal MCP server by
  hand if you want it.
- `default_permission: "always"` matches the owner's call: Riko is the
  voice assistant and HA is the hands — whatever you exposed, she may use
  without asking. Per-tool `tool_permissions` still wins, so you can pin
  anything to `ask` or `never`.
- The preset is also `expose: meta` by default (see *Tool exposure mode*):
  the LLM sees the compact `ha_*` meta-tools, never the raw schemas; set
  `expose: "raw"` on the row to list them one-for-one again.
- Env-default semantics like every other settings block: the row shows
  `mcp_source: {"servers": "env"}`, editing or disabling it on **Settings >
  MCP** saves your version (source flips to `saved`), and
  `POST /api/settings/reset {"mcp": true}` returns to the env default.
- The Assist integration also publishes an MCP **Prompt** with Assist's
  instructions; the hub picks it up automatically (see *Prompts travel too*
  above), so Riko gets the same guidance Assist uses, plus a standing hint
  to speak device names naturally, never entity ids.
- The token never enters the database or the web page: the saved header is
  the literal text `Bearer ${RIKO_HA_TOKEN}`; only the hub process, which
  reads `RIKO_HA_TOKEN` from its own environment at connect time, ever sees
  the value.

## Homelab — riko-ops (`RIKO_OPS_URL` + `RIKO_OPS_KEY`, docs/HOMELAB.md Part B)

`RIKO_OPS_URL` is the base URL of the **riko-ops** service on eve (repo
`ops/`, e.g. `http://192.0.2.11:8004`); `RIKO_OPS_KEY` is its bearer token.
Both set = **configured**. riko-ops fronts the read-only backends
(`linux`, `proxmox`, `opnsense`); the hub is only its client and page UI —
backend secrets (Proxmox token, OPNsense key/secret, the SSH private key)
live **only in riko-ops**, the hub forwards writes and never stores, logs
or returns them. Home Assistant's own MCP server is untouched by all this.

When configured, the hub adds **env-default MCP servers** (same semantics
as the `homeassistant` preset: a saved server of the same name wins,
disable/edit on the page, `POST /api/settings/reset {"mcp": true}`
restores) for every backend riko-ops's `/admin/status` reports
`configured && enabled`:

```json
{"name": "linux", "transport": "http", "enabled": true,
 "url": "<RIKO_OPS_URL>/mcp/linux",
 "headers": {"Authorization": "Bearer ${RIKO_OPS_KEY}"}}
```

(no `default_permission`: the standard MCP rule then makes `readOnlyHint`
tools `always` and everything else `ask`). Tools surface as
`mcp_linux__…`, `mcp_proxmox__…`, `mcp_opnsense__…`. The backend list is
refreshed on hub start (on a background thread — an unreachable riko-ops
never delays startup or chat), after a Homelab-tab save/test, and when an
MCP server reconnects (`POST /api/mcp/{name}/restart`).

While any homelab server is ready the chat prompt carries one short block:
what each server is for, the linux host aliases (names only, never
addresses), plain-spoken answers ("eve is at 92 percent memory", never
tables/raw JSON/IPs aloud), and that actions on a host go through the
desktop's `run_command` with `host` (which asks the owner).

Routes (hub key required; bodies are never logged):

```
GET  /api/homelab/status
# {"configured": bool, "reachable": bool, "error": "",
#  "backends": …riko-ops /admin/status backends…,
#  "mcp": {linux|proxmox|opnsense: {name, transport, state, error, tools,
#          last_ok}}}     ← hub-side connection rows
# always 200 when configured (reachable:false + error when riko-ops is
# down — the tab needs the MCP rows either way); when not configured:
# 200 with configured:false and error naming RIKO_OPS_URL/RIKO_OPS_KEY.

GET  /api/homelab/config   # riko-ops masked config: every secret is
                           # {"set": true|false}, re-masked defensively
PUT  /api/homelab/config   # deep-merge forwarded to riko-ops (secret field
                           # absent = unchanged, "" = clear) → refreshes
                           # the env-default servers and reconnects the
                           # changed backends
# {"config": {masked}, "status": {…/admin/status…}}
GET  /api/homelab/ssh-key  # {"public_key", "fingerprint"} — the key the
                           # owner adds to each host's authorized_keys
POST /api/homelab/test/{name}   # name ∈ linux|proxmox|opnsense (else 422);
                           # body optional, linux takes {"host": alias};
                           # → {state, tools, error}; refreshes the list
```

Errors: riko-ops unreachable → `502 {"error": "riko-ops unreachable",
"detail": …}`; not configured → `503 {"error": "homelab not configured
(RIKO_OPS_URL/RIKO_OPS_KEY)", "detail": …}` (the status route reports both
in-band instead); a riko-ops validation refusal passes through as its own
`400/404/422` with the message. Admin calls use a 10 s timeout, the test
route 30 s. The web page's **Homelab** tab (between Animations and
Settings) is the editor for all of this: blank secret = keep, secrets are
write-only (the placeholder shows set/not set), Save is disabled until the
config loaded and sends only changed fields.

## Tool forge — riko-forge (`RIKO_FORGE_URL` + `RIKO_FORGE_KEY`, docs/TOOL_FORGE.md rounds TF2–TF10)

`RIKO_FORGE_URL` is the base URL of the **riko-forge** service on eve
(repo `forge/`, e.g. `http://192.0.2.11:8006`); `RIKO_FORGE_KEY` is its
bearer token. Both set = **configured**. The forge grows self-made tools
for the companion; the hub is only its client, its gated-MCP consumer and
its owner page — the forge's own secrets (LLM key, workbench config) live
**only in riko-forge**; the hub forwards writes, never stores, logs or
returns a secret, never follows upstream redirects, caps response size and
content type, and validates every id against `^[A-Za-z0-9_-]{1,64}$`
**before** a request leaves the hub (a bad id never reaches the forge).

When configured the hub adds the **env-default MCP server** `forge`
(same mechanism as the homelab servers above):

```json
{"name": "forge", "transport": "http", "enabled": true,
 "url": "<RIKO_FORGE_URL>/mcp",
 "headers": {"Authorization": "Bearer ${RIKO_FORGE_KEY}"},
 "gating": "relevant", "default_permission": "ask"}
```

Tools surface as `mcp_forge__<name>`. **Every forge tool defaults to
`ask` whatever its `readOnlyHint` says** (owner decision 3); the owner can
set a single tool to `always`/`never` on the Forge tab (stored in the
tools settings map, `PUT /api/forge/tools/{name}/permission`). The pack is
**never always-set**: it enters the tools array only on a manifest-keyword
hit or a `find_tools` match, appended at the END (CB1); the always-set of a
"hello" turn is byte-identical with 0 and with 20 max-size forge tools. The
hub polls `GET /status` every 60 s (and right after a deploy/retire
through its own routes) and reconnects the server only when
`tools_version` changes; `forge_update` events publish only on real state
changes — TF10 adds the proposal states `assessing` / `assessed` /
`assess_failed` / `handoff` and fires on FIRST sight of an actionable state
(`assessed` / `assess_failed` / `handoff` / `failed`), so a fast forge that
assesses or fails between two polls is never missed; a build id is likewise
diffed from its first sighting (the hub fetches `GET /builds/{id}` once per
new `build_id`, and per poll while the proposal sits `approved`). Hub-side
revalidation drops any live tool whose schema breaks the
manifest caps (description > 160 chars, > 6 parameters, schema JSON > 600
chars) — it stays un-offered and the reason shows on the page. Forge tool
results are capped at `min(manifest.max_output_chars, 2000)` before the
CB2 shaper. The stable prefix gains at most one short line (≤ 120 chars)
while configured.

`propose_tool` costs **zero always-on bytes**: its spec is never in the
array — `find_tools` with no fit adds the hint "No tool does that. If the
owner needs it often, you may call propose_tool." and offers it (appended
at the END) on person chat turns only, never on timer-fired turns. A strong
existing match (≥ CB1 floor + 0.1) sends **no POST** and returns
`{proposed: false, use_instead: [signatures]}`; otherwise the hub POSTs one
proposal `{need, examples, persona, existing_tool_names}` (the real
`validate_proposal` field, TF3b) and the tool answers one plain line —
TF10: "Proposal sent. Forge is checking whether it can be built; the owner
will see options on the hub page's Forge tab." **TF10 feasibility-check
note**: when the poller first sees a proposal reach `assessed`, the persona
that proposed it gets ONE short system note (≤ 300 chars,
`Forge checked your proposal '<title>': <summary> Options are on the Forge
tab.`) appended to the **volatile post-history system message** of its next
**person-originated** chat turn (never a timer turn, never the stable
prefix — the always-set bytes stay identical with and without a pending
note; hub restart drops pending notes, the facts stay on the Forge tab).
Approval, review, deploy and retire are **owner actions on the page**
— no chat tool can do them, and one bad proposal can never crowd out
install: the forge's config caps bound it (defaults: 2 open proposals,
3 builds/day, 20 live tools, plus the TF10 `assessments_per_day` —
`caps` in `GET /status`).

Routes (hub key required; ids per above; not configured → `503
{"error": "forge not configured (RIKO_FORGE_URL/RIKO_FORGE_KEY)"}`; forge
unreachable → `502 {"error": "forge unreachable"}`; a forge
`400/404/409/422` passes through with its message):

```
GET  /api/forge/status
# {"configured": bool, "reachable": bool, "error": "",
#  "status": …forge GET /status (backend, tools_version, caps, queue)…}
# always 200 when configured (reachable:false + error when the forge is
# down); when not configured 200 with configured:false.

GET  /api/forge/config                # forge config, secrets re-masked
                                      # defensively: every secret is
                                      # {"set": true|false}
PUT  /api/forge/config                # deep-merge forwarded (secret "" or
                                      # absent = unchanged, null = clear)
POST /api/forge/config/test           # → {ok, latency_ms, error}
GET  /api/forge/proposals?state=proposed  # list (state filter: proposed|
                                      # assessing|assessed|assess_failed|
                                      # approved|handoff|live|rejected|
                                      # failed; hub-normalized FLAT rows:
                                      # {id, state, created, need, examples,
                                      # tools, build_id, build_state?,
                                      # assessment?, error?, option?} — the
                                      # real
                                      # forge nests the text under `body`
                                      # and omits build_state; the hub
                                      # flattens, enriches rows with their
                                      # build's state, and keeps the TF10
                                      # assessment as-is: {verdict:
                                      # feasible|feasible_with_changes|
                                      # not_feasible|unclear, summary,
                                      # options: [{id, kind: forge_tool|
                                      # hub_builtin|manual, title, summary,
                                      # settings?: [{name: NAME}] (the real
                                      # sanitizer's shape), secrets?,
                                      # owner_setup?, risk?,
                                      # est_cost_usd?, questions?}]};
                                      # `error` carries the assess_failed /
                                      # failed reason for the page)
GET  /api/forge/proposals/{id}        # one proposal (same normalized row)
POST /api/forge/proposals/{id}/approve   # {option: <assessment option id>,
                                      # need?} → TF10: approval needs a
                                      # SELECTED option (hub 400 on a
                                      # missing/bad `option` before any
                                      # request); forge_tool → starts a
                                      # build {id, state:"approved",
                                      # build_id}; hub_builtin/manual → the
                                      # forge answers {id, state:"handoff",
                                      # option} (the picked option echoes
                                      # back; TF11) — labelled "Hand off
                                      # to developer", no build, no cost
POST /api/forge/proposals/{id}/reject
POST /api/forge/proposals/{id}/assess    # TF10 Retry assessment; forge
                                      # 409s any state but assess_failed.
                                      # TF11: a valid retry QUEUES a worker
                                      # and answers 202 {id, state:<pre>,
                                      # assess:"queued"} (the hub flattens
                                      # to 200 + the forge body); the
                                      # assessments_per_day cap is spent in
                                      # the WORKER — an over-cap retry also
                                      # queues and lands back on
                                      # assess_failed with the cap reason
                                      # in the row's `error` (no 429)
GET  /api/forge/builds/{id}           # state (approved|planning|
                                      # implementing|testing|reviewing|
                                      # awaiting_owner|live|failed|
                                      # cancelled), manifest, tests_ok +
                                      # test_output, review verdict, cost
GET  /api/forge/builds/{id}/log       # {build_id, log: [{ts, line}]}
GET  /api/forge/builds/{id}/files     # {manifest, tool_py, test_tool_py,
                                      # endpoints (manifest v2 list),
                                      # ssh_host_keys: {ep_id: fingerprint}
                                      # for ssh endpoints once deployed
                                      # (TOFU pins; {} before that)}
POST /api/forge/builds/{id}/deploy    # owner action; re-syncs the pack.
                                      # 409 while declared inputs are
                                      # unset; TF11: BOTH gates evaluate
                                      # together and BOTH lists ride the
                                      # answer — {"error": "secrets and
                                      # settings not set|secrets not set|
                                      # settings not set", "missing":
                                      # [SECRETS], "missing_set":
                                      # [SETTINGS]}; the hub forwards both
                                      # lists and words `error`/`detail`
                                      # ("secrets not set: NAME…; settings
                                      # not set: NAME…") so the page shows
                                      # both hint lines
POST /api/forge/builds/{id}/cancel    # owner action
PUT  /api/forge/builds/{id}/secrets   # owner sets declared tool secrets
                                      # BEFORE the first deploy. Page body
                                      # {"secrets": {NAME: "value" | null}}
                                      # (null = clear, blank/omitted =
                                      # unchanged); forwarded to the real
                                      # forge's flat {NAME: value|null}
                                      # body. Write-only: the body is never
                                      # logged, values are never stored
                                      # hub-side, and the answer re-masks
                                      # → {"ok": true,
                                      #    "secrets": {NAME: {"set": bool}}}
                                      # Unknown NAME for that build → the
                                      # forge's 400 passes through
PUT  /api/forge/builds/{id}/settings  # TF10 owner sets the settings the
                                      # chosen option declared. Page body
                                      # {"settings": {NAME: "value" | null}}
                                      # forwarded as the flat map; NOT
                                      # write-only — values are plain and
                                      # round-trip in build/tool rows
                                      # (a setting is a knob, not a secret)
GET  /api/forge/tools                 # live tools + hub columns: current
                                      # permission ("" = default ask) and
                                      # schema_violation (why not offered);
                                      # rows also carry `secrets`:
                                      # {NAME: {"set": bool}} — never a
                                      # plaintext value — and TF10
                                      # `settings` (flat visible map) plus
                                      # the manifest v2 `endpoints`
                                      # [{proto, host, port, access}]; an
                                      # endpoint with access "write" earns
                                      # the row a `write` badge
PUT  /api/forge/tools/{name}          # forge-side passthrough: {enabled?}
                                      # and/or plaintext {"secrets":
                                      # {NAME: "value" | null}} (same
                                      # write-only rules; declared names
                                      # only, forge's 400 passes through)
                                      # and/or TF10 {"settings":
                                      # {NAME: "value" | null}} (declared
                                      # names only; visible values)
                                      # → {ok, enabled}
DELETE /api/forge/tools/{name}        # retire (owner); re-syncs the pack
PUT  /api/forge/tools/{name}/permission  # {"permission": "ask|always|never"}
                                      # → hub setting for mcp_forge__<name>
```

The web page's **Forge** tab (between Homelab and Settings) is the owner
hand: proposals with approve/reject, the build's review verdict and code
(rendered with `textContent`, never injected), deploy/cancel/retire, the
per-tool permission selects, write-only **tool-secret fields** — one
password input per secret the manifest declares, on the review card before
deploy and on each live tool row after (blank = unchanged, Clear sends
`null`, the plaintext never comes back) — and the write-only forge config
fields (blank = keep stored, Save disabled until the config loaded, only
changed fields sent). A deploy blocked by unset secrets shows the forge's
missing names and points at the fields. `forge_update` events refresh the
tab while it is open. TF10 adds: an `assessing…` spinner on the proposal
card, the verdict + summary + **option radios with kind badges** (forge
tool / Hub built-in / Manual) once `assessed`, each option's settings /
secrets / owner_setup / risk / est cost / questions, the manifest
**endpoints** (proto/host/port/access, `tls: insecure-lan` in red) and the
forge's **ssh host key fingerprints**, a `write` badge on tool rows with a
write endpoint (relaxing such a tool to `always` asks for a second
confirm), **Approve enabled only with a selected option** (hub_builtin /
manual approve is labelled *Hand off to developer*), **Retry assessment** on
`assess_failed`, `failed: <reason>` on both the proposal and the build card,
visible **settings inputs** on the review card and live tool rows, and an
`assessments / day` field in the caps editor.

## Motion service (`RIKO_MOTION_URL` + `RIKO_MOTION_KEY`, docs/SELF_ANIMATION.md Round M2)

`RIKO_MOTION_URL` is the base URL of the `riko-motion` server (MoMask
text-to-motion → VRMA, repo `motion/`) on the GPU box, e.g.
`http://192.0.2.51:8003`; `RIKO_MOTION_KEY` is the bearer token that
server expects (its own `.env`). Both set = **configured**; the hub then
probes `GET /health` **at most once per 60 s** (cached either way, so a
chat turn never serialises more than one probe) and offers the
`generate_animation` tool only while that cached verdict is ok. Unset or
unhealthy simply means the tool is not offered — nothing else changes.

- `POST {RIKO_MOTION_URL}/generate` (bearer key) `{text, seconds, seed?,
  loop?}` → `{fps, frames, seconds, ms, vrma_b64}`; `503 gpu busy` refusals
  are reported to the model as "try again shortly". The hub is the only
  client of this service; clients never call it.
- `GET /api/settings` exposes `"motion": {"configured": …, "healthy": …}`
  only — the URL is not echoed and the key never leaves the hub process
  (the Settings page shows a Motion service card with that state).
- Generated clips are stored hub-side (kind `vrma`, bytes on disk under
  the hub data dir) — see *Generated animations — VRMA clips* above.

## Events long-poll

Live progress without websockets (any HTTP client can follow — this is the
same long-poll trick as the client-tool channel):

```bash
curl -s -H "$AUTH" "$HUB/api/events?after=0&wait=25"
# {"events":[
#   {"seq":12,"time":"2026-11-03T18:30:01Z","type":"turn_started","persona":"riko","source":"android"},
#   {"seq":13,"time":"…","type":"tool_started","call_id":"…","tool":"web_search","label":"searching the web for “tokyo weather”"},
#   {"seq":14,"time":"…","type":"tool_finished","call_id":"…","tool":"web_search","ok":true,"ms":812},
#   {"seq":15,"time":"…","type":"approval_needed","request_id":"…","client_id":"my-desktop","tool":"desktop__do_thing","summary":"do_thing {}"},
#   {"seq":16,"time":"…","type":"turn_finished","persona":"riko","message_id":42,"emotion":"happy","actions":[{"name":"wave","at":0.0}]},
#   {"seq":17,"time":"…","type":"memory_changed","id":7,"op":"added"},
#   {"seq":18,"time":"…","type":"history_changed","persona":"riko","ids":[40,41],"op":"deleted"},
#   {"seq":19,"time":"…","type":"timer_set","id":3,"label":"tea","persona_id":"riko","due_at":"2026-11-05T12:30:00Z","due_at_local":"2026-11-05T12:30:00+00:00","cancel_on":[],"asked":false},
#   {"seq":20,"time":"…","type":"timer_fired","id":3,"label":"tea","persona_id":"riko","message_id":42},
#   {"seq":21,"time":"…","type":"turn_finished","persona":"riko","origin":"timer","persona_id":"riko","timer":{"id":3,"label":"tea"},"message_id":42,"reply":"Your tea is ready!","speech":"Your tea is ready!","emotion":"happy","actions":[],"audio_url":"/api/messages/42/audio","audio_stream_url":"/api/messages/42/audio/stream"},
#   {"seq":22,"time":"…","type":"state_changed","version":22},
#   {"seq":23,"time":"…","type":"animations_changed","persona_id":"riko","model_sha256":"9f2c…"},
#   {"seq":24,"time":"…","type":"now_playing","playing":true,"uri":"spotify:track:…","track":"Bohemian Rhapsody","artists":"Queen","album":"A Night at the Opera","duration_ms":354000,"position_ms":12345,"device":"Riko","context_uri":"spotify:album:…","art_url":"https://i.scdn.co/image/…"}
# ],"last":24}
```

Loop: keep `last`, pass it back as `after`, `wait` ≤ 30 s (default 25). The
call returns immediately when anything new happens, otherwise after `wait`
with an empty list — treat an empty return as "nothing happened, poll
again". `seq` is monotonic from hub start (last 500 events are buffered; if
your `after` is older than that you get everything still buffered). Show
`tool_started.label` as activity text ("🔧 searching the web…") while your
chat POST is still in flight; `turn_finished` tells you the turn is done.
`state_changed` mirrors the `/api/state` version bumps, so you can replace
part of your state polling with this one connection. `memory_changed`
(`{id, op}` with `op` = `added` / `updated` / `deleted`) fires whenever a
fact is saved, edited or forgotten — by the memory tools, the routes, or a
persona delete that took its private notes with it; refresh your memory view
on it. `history_changed` (`{persona, ids, op}` with `op` = `deleted`) fires
when messages are removed by `DELETE /api/history/{id}` or
`POST /api/history/delete` — refresh your transcript on it (clearing a whole
persona only bumps `state.version`, like before). Timers (docs/TIMERS.md) publish `timer_set` /
`timer_cancelled` / `timer_fired` (`{id, label, persona_id, …}`; cancelled
also carries `reason`: `user_message`, `chat_read`, `tool`, `request`,
`persona_deleted`), plus `timer_retry` / `timer_failed` when
a fire turn hits the LLM once more before giving up. When the fire turn
finishes, `turn_finished` carries the FULL speak payload so you can play
the proactive reply without another round-trip: `origin: "timer"`,
`persona_id`, `timer: {id, label}`, `reply`, `speech`, `emotion`, `actions`,
`audio_url`, `audio_stream_url` (null with `audio_url`; `timer_fired` carries
both too) (and the usual `persona`, `message_id`, `emotion`). Desktop
clients: play origin-timer turns like normal replies; queue them if busy.
Web chat (docs/WEBCHAT.md, *Conversations*): `turn_started` and
`turn_finished` carry `conversation_id` (`main-<persona>` for Main-chat
turns); turns of a web chat also carry `source: "webchat"`, and a timer
firing into a web chat says `origin: "timer_webchat"` — speak only
`origin: "timer"`. `cancelled` timers may also carry the reason
`conversation_deleted`. `conversation_changed {id, op}` refreshes chat
lists.
`animations_changed` (`{persona_id, model_sha256}`) fires whenever a custom
animation is created, kept, renamed or deleted (docs/SELF_ANIMATION.md) —
refresh your animations view on it. `now_playing` (music phase 1, docs/SPOTIFY_NOTES.md) fires ONLY on a real
playback state change — `{playing, uri, track, artists, album, duration_ms,
position_ms, device, context_uri, art_url}` (fields as in
`GET /api/spotify/now-playing`); while paused/idle the hub's slow idle watch
(default 30 s, interest-gated) still notices external play, so a
paused→playing change arrives within one idle period at worst. Read-aloud
(docs/READ_ALOUD.md) publishes `reading_changed {doc_key, op: saved|deleted}`,
`reading_resume {doc_key, title, source}` and
`reading_start {upload_id, filename, format, chapter?}` — desktop clients
act on the last two, everything else refreshes its bookmark list on the
first.

## Client tool channel (desktop / Android tools the model can call)

A running app can expose its own tools; the hub pushes the work to the app
over HTTP long-poll and feeds the result back to the model. Model-facing
name is **`<kind>__<name>`** (double underscore), e.g. `desktop__open_url`.

Desktop awareness (docs/DESKTOP_SENSE.md): while the tray checkbox "Let her
see my desktop" is on, the desktop client also registers `desktop_windows`,
`desktop_focused`, `desktop_monitors`, `desktop_apps`, `open_app`,
`switch_workspace` and
`focus_window` — the three `act` tools carry `permission_default: "always"` in
their registration (owner decision: no confirmation), which
`permission_for` honours exactly like an MCP default (a user-set permission
still wins). While awareness is off those tools are not registered at all.
`switch_workspace(workspace, monitor?)` shows a workspace/virtual desktop
(no keystrokes); `open_app` accepts `follow` (default true with `workspace`)
to switch the view to where the app lands. `desktop_monitors` rows include
the current workspace per monitor.
`browser_tabs` returns `{windows, tabs}`: `windows` is one row per Firefox
window (active tab, tab count, screen, focus rank — `windows[0]` is THE
current tab, ordered by the compositor's focus recency, not Firefox's own
order), from the Riko Helper's `activeTabs` method (0.1.3+); older
extensions group `listTabs` by windowId. The flat `tabs` list comes from
`listTabs` (falls back
to the old `tabs` on an outdated extension and says "update the Riko Helper
extension" when it knows neither); the focused-tab part of
`desktop_focused` uses `activeTab`. Private/incognito tabs and denylisted
apps are privacy-filtered client-side before results reach the hub.

Protocol (client side, all with `$AUTH`):

1. **Register** at startup — `POST /api/clients/{id}/register` with
   `{name, kind, platform?, version?, tools: [{name, description,
   parameters?, risk?}], body?}`. `id` matches `[A-Za-z0-9_-]{1,64}` (e.g.
   `my-desktop`), `kind` is a lowercase word (`desktop`, later `android`),
   tool `name` matches `[A-Za-z0-9_-]{1,64}`, `risk` is `read` (default),
   `act` or `danger`. Re-register with the same `id` any time your tool
   list changes — it replaces the whole registration.
   `body` is optional and declares what a 3D body can do right now (see
   *Body actions*): `{"actions": ["wave", "think", …], "expressions":
   ["happy", …]}` — lists of gesture/expression names matching
   `[a-zA-Z0-9_-]{1,64}` (a client without a body sends no `body`; `422` on
   a malformed one). The hub keeps it per online client and drops it when
   the client goes offline; re-register whenever the gesture library
   changes (a `.vrma` drop-in).
2. **Long-poll for work** — `GET /api/clients/{id}/requests?wait=25`
   (wait ≤ 60 s) returns immediately when there is queued work, else after
   `wait`; body is `{"requests": [...], "approval_timeout_s": 120}` with an
   empty list meaning "nothing yet". Each request: `{"request_id", "tool",
   "arguments", "needs_approval", "summary", "deadline"}`. `tool` here is
   the **bare name** (`open_url`, not `desktop__open_url`). A request with
   `tool: "__approval__"` is approval-only (a hub tool gated to `ask`): show
   `summary`, answer, run nothing.
3. **Execute (or refuse)** and post the result once per request:
   `POST /api/clients/{id}/results` with `{"request_id", "ok": true,
   "approved": true|false, "result": <json|text>, "error": ""}`.
   `approved: false` means the human said no — the model is told it was not
   approved. If you never answer an approval-gated call, it times out
   (120 s) as *not approved*.
4. **Stay online** — re-register or `POST /api/clients/{id}/heartbeat`
   every ≤ 30 s. No contact for 75 s → the client and its tools disappear
   from `/api/tools` and the model stops seeing them (in-flight calls fail
   fast). `DELETE /api/clients/{id}` on clean exit. `GET /api/clients`
   shows who is online.

Worked example — a desktop app exposing `open_url` (risk `read`, so it runs
without asking):

```bash
H=http://192.0.2.51:8002; AUTH='Authorization: Bearer test'

# 1. register
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' -d '{
  "name": "Lain desktop", "kind": "desktop", "platform": "arch",
  "tools": [{"name": "open_url", "risk": "read",
             "description": "Open a URL in the user's default browser",
             "parameters": {"type": "object",
                            "properties": {"url": {"type": "string"}},
                            "required": ["url"]}}],
  "body": {"actions": ["wave", "think", "nod", "shake_head", "look_around",
                       "stretch", "fidget", "hair_touch", "laugh", "pout", "listen"],
           "expressions": ["happy", "angry", "sad", "relaxed", "surprised"]}
}' $H/api/clients/my-desktop/register
# {"ok":true,"model_tools":["desktop__open_url"],"heartbeat_seconds":30,...}

# 2. in a background loop: wait for work
curl -s -H "$AUTH" "$H/api/clients/my-desktop/requests?wait=25"
# {"requests":[{"request_id":"3f9c…","tool":"open_url",
#   "arguments":{"url":"https://docs.godotengine.org"},
#   "needs_approval":false,"summary":"open_url {\"url\": \"https://…\"}",
#   "deadline":"2026-11-03T18:31:02Z"}],"approval_timeout_s":120}

# 3. open the browser, then report
curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"request_id":"3f9c…","ok":true,"approved":true,"result":"opened","error":""}' \
  $H/api/clients/my-desktop/results
```

Meanwhile the user asked Riko "open the godot docs for me"; `/api/chat`
returns once the model had the tool result. An approval-gated flow looks
identical except `needs_approval: true` — you decide, then post the result
with `approved: true/false`. Clients may run **multiple concurrent**
requests (different `request_id`s) — the hub issues independent calls in
parallel.

### The browser link (desktop ↔ Riko Helper, loopback only)

The desktop's `BrowserBridge` (`riko/client_tools.py`) listens on
`desktop.client.browser_port` (default 8766, 127.0.0.1 only) and answers
three plain GET routes next to its token-authenticated WebSocket:

- `GET /hello` → `{"ok": true, "name": "riko-desktop", "version": "…"}` —
  **no auth**, `Access-Control-Allow-Origin: *`. This is the extension's
  reachability probe: it opens its link tab only when this answers with our
  identity within 2 s; anything else (refused, 404, foreign JSON) means
  offline, and then no tab opens at all. Retries ride a 1-minute alarm with
  exponential backoff capped at 4 minutes; a manual tab close gets a 60 s
  reopen cooldown, and the options page can disable auto-reopen entirely
  (the popup's Connect then opens it on demand).
- `GET /riko-pair` → the pairing token as `text/plain` (also CORS `*`).
- `GET /link` → the quiet host page (`text/html`, CORS `*`) whose tab
  carries the actual `ws://127.0.0.1:<port>/` connection: an http origin is
  the only place Firefox still allows plaintext `ws://` (the extension's own
  secure context force-upgrades to `wss://`). It is a friendly status page
  ("Riko is online/offline", auto-reconnect notice) — when the desktop is
  down the tab simply isn't there, so no raw browser error page shows.

## A minimal Android flow

1. `GET /api/health` → reachable? then `GET /api/state` with the key → cache
   `version`, `active`, `last_message_id`; `GET /api/history?limit=50` to
   paint the transcript; download `active`'s avatar and remember its ETag.
2. Send: `POST /api/chat {text, source:"android"}`. If `switched`, swap the
   UI to the new persona (and its avatar); else append the returned pair.
   If `audio_url` came back, fetch it in a background coroutine (first fetch
   can take seconds — it synthesises once), cache the WAV by URL, and play.
3. In a coroutine, poll `GET /api/state` every 3 s; on `version` change apply
   the diff rules from *The polling pattern*. Treat `401` as "key wrong — ask
   again" and `502` as "retry later, history is intact". Optionally replace
   part of this polling with one long-running `GET /api/events` connection
   (*Events*), render `emotion` from chat results / history onto your VRM
   face (*Emotion tags*), and watch tool activity live while a chat is in
   flight (*Events*).

## Dashboard (Android kiosk, docs/ANDROID.md)

The Android kiosk's smart-home tiles talk **only to the hub** — the hub is
the single component that knows Home Assistant. `RIKO_HA_URL` (the HA base
URL) + `RIKO_HA_TOKEN` (a long-lived access token) are the same pair the
built-in `homeassistant` MCP server uses (see *MCP servers*); both set =
**configured**. The token never appears in any response, log line or
exception message, and HA's own media-proxy URL (which carries a short-lived
token) is never forwarded — artwork is re-published under a hub path. All
routes take the hub key like every other `/api/*` route.

**The pinned list is the allowlist.** HA's REST API ignores HA's Assist
exposure setting, so the hub refuses to act on any entity an owner has not
pinned (`PUT /api/dashboard/config`). No confirmation for exposed-device
control — pinning *is* the owner's consent, decided on the web page.

### GET /api/dashboard/ha/status

```json
{"configured": true, "reachable": true}
```

`reachable` = HA's `GET /api/` answered within 3 s (a 401 answer still
counts — the token problem then surfaces as a 502 below). Cached 30 s.
Never errors: an unreachable HA is a normal dashboard state.

### GET /api/dashboard/ha/entities?domain=<d>&q=<text>

The tile picker: HA's `GET /api/states`, restricted to the domains the
dashboard may show — `light switch fan input_boolean scene script
media_player cover climate sensor binary_sensor weather` — sorted by
domain, then name, then id.

```json
{"entities": [{"entity_id": "light.living_room_lamp", "name": "Living Room Lamp",
               "domain": "light", "state": "on"}]}
```

Names come from `attributes.friendly_name`. `domain=` keeps one domain,
`q=` matches the id or the name (case-insensitive substring). Served from
the same snapshot as the states route below (cached 2 s).

### GET / PUT /api/dashboard/config

```json
{"ha_entities": ["media_player.tv", "light.living_room_lamp",
                 {"entity_id": "switch.power_strip_1", "name": "TV plug"}]}
```

The pinned tiles, shared by every dashboard client. `PUT` replaces the
whole list: at most **48** entries (else `400`), order kept, duplicates
collapse to their first position, every id must be `domain.name` of a
listed domain. Stored in the hub DB. `PUT` works without a configured HA
(it's pure hub-side) and drops the tile cache so the tiles react at once.

Entries are **either** a plain entity_id string **or**
`{"entity_id": "...", "name": "TV plug"}` with an optional friendly
label (≤ **40** chars, trimmed — longer is `400`). The stored list keeps
the shape each entry was given: a blank or absent label collapses to the
plain string, so pre-label rows (plain string lists — what the live hub
has stored) keep working untouched and `GET` returns them unchanged.
The web page renders this as the **Dashboard tiles** card on the
Settings tab: HA status line, search + domain filter over
`/api/dashboard/ha/entities` with a Pin button, the pinned list with an
editable label per row (blank = Home Assistant's friendly name), up/down
reorder, remove, an `n/48` counter and Save.

### GET /api/dashboard/ha/states

The tile feed: the pinned entities only, **in pinned order**, from one
(cached 2 s) `GET /api/states`.

```json
{"entities": [{"entity_id": "media_player.tv", "name": "TV", "domain": "media_player",
               "state": "playing",
               "attrs": {"media_title": "…", "media_artist": "…", "volume_level": 0.14,
                         "entity_picture": "/api/dashboard/ha/picture/media_player.tv"}}]}
```

`name` is the entity's friendly_name — or the pinned entry's **label**
when the config entry carries one ({"entity_id", "name"}): the Android
tile shows `name`, so labels need no app change. A labelled entity HA
doesn't know still comes back `state: "unavailable"` with the label as
`name`.

`attrs` is a small whitelist per domain — everything else (friendly_name,
`supported_features`, `source_list`, HA internals) is dropped:
`brightness` (0–255) / `color_mode` for lights; `media_title`,
`media_artist`, `volume_level`, `entity_picture` (as the hub path above)
for media players; `current_position` for covers; `current_temperature`,
`temperature`, `hvac_action` for climate; `unit_of_measurement`,
`device_class` for sensors; `device_class` for binary sensors;
`temperature`, `temperature_unit`, `humidity` for weather. `entity_picture`
is published **only** when HA's own `entity_picture` is a relative `/api/…`
path; an absolute artwork URL (another host) is omitted entirely, so the
hub token is never sent to a third party. A pinned entity HA doesn't know
comes back as `state: "unavailable"` with `attrs: {}`.

### POST /api/dashboard/ha/action

```json
{"entity_id": "light.living_room_lamp", "action": "brightness", "value": 40}
```

→ `{"ok": true, "state": {…entity item as above…}}`. The hub runs one HA
service call, then re-reads the entity once (~300 ms later) and returns it
so the tile shows reality, not a guess. Allowed actions per domain:

| domain | action | value |
|---|---|---|
| `light` `switch` `fan` `input_boolean` | `toggle` `turn_on` `turn_off` | — |
| `light` | `brightness` | 0–100 (→ `brightness_pct`) |
| `scene` `script` | `turn_on` | — |
| `media_player` | `media_play_pause` `media_next_track` `media_previous_track` | — |
| `media_player` | `volume_set` | 0–100 (→ `volume_level` 0..1) |
| `cover` | `open_cover` `close_cover` `stop_cover` | — |
| `climate` | `set_temperature` | number, within ±5 of the current target |

Anything else → `400`. An entity that is not pinned → `403`.

### GET /api/dashboard/ha/picture/{entity_id}

The media-player artwork bytes, proxied so the HA media token never
reaches the client. The pinned list is the allowlist here too:

- an entity that is **not pinned** → `403`
  (`Entity is not pinned to the dashboard`, same as the action route);
- a pinned entity of a domain that publishes no picture (everything but
  `media_player` today — `entity_picture` also lives on `camera.*`,
  `person.*` and friends) → `404`;
- the fetch follows only HA's **relative** `entity_picture` path
  (`/api/…`), never an absolute artwork URL to another host — an entity
  whose `entity_picture` is an external URL has no picture on its tile and
  this route answers `404` (`entity has no dashboard picture`), so the HA
  token is never sent off the HA host;
- the upstream answer is capped at **2 MB** and must be `image/*`;
  oversized, non-image or redirecting answers → `502`
  (`Home Assistant did not return an image`).

`404` (`Home Assistant does not know this entity`) when HA doesn't know
the pinned entity.

### Errors (all dashboard routes)

Plain `{"error": msg, "detail": msg}` bodies; nothing from HA is forwarded
verbatim, so no URL or token can leak:

| situation | status | message |
|---|---|---|
| HA unconfigured (no `RIKO_HA_URL`/`RIKO_HA_TOKEN`) | `503` | `Home Assistant is not configured on the hub` |
| HA unreachable / connection error | `502` | `Home Assistant is unreachable` |
| HA answered 4xx (not 401/404) or 5xx | `502` | `Home Assistant returned an error` |
| HA 401 (token revoked/expired) | `502` | `Home Assistant rejected the hub's token` |
| action on an unpinned entity | `403` | `Entity is not pinned to the dashboard` |
| picture route on an unpinned entity | `403` | `Entity is not pinned to the dashboard` |
| picture route: pinned non-media domain / no relative artwork path | `404` | `entity has no dashboard picture` |
| picture upstream over 2 MB, not `image/*`, or redirecting | `502` | `Home Assistant did not return an image` |
| bad body / disallowed action / out-of-range value / bad config list | `400` | plain reason |

(`GET /api/dashboard/config` and its `PUT` are pure hub-side and never
produce the 503/502 rows.)

### Dashboard info strip (Round DB1, docs/DASHBOARD.md)

The Android dashboard's full-width strip: timers chips + synced lyrics
while music plays + a headlines ticker. Behind the hub key like every
`/api/` route; errors use the dashboard `{error, detail}` shape (400).

#### GET / PUT /api/dashboard/strip

Owner settings (hub web page → Settings → "Dashboard strip"). The GET
answers the stored values with defaults filled in; the PUT merges the
known keys it is given (unknown key, non-http(s) feed, out-of-range
number → 400) and answers the stored object.

```json
{"feeds": ["https://example.com/rss.xml"], "per_feed": 5,
 "refresh_minutes": 15, "lyrics": true}
```

`feeds` ≤ 20 http/https URLs (blank lines dropped, duplicates merged);
`per_feed` 1–20; `refresh_minutes` 5–1440.

#### GET /api/dashboard/headlines

```json
{"items": [{"source": "Example News", "title": "First story"},
           {"source": "Example Atom", "title": "Atom one"}],
 "updated": "2026-12-03T10:00:00Z", "configured": true, "refresh_s": 900}
```

Items interleave the feeds (round-robin), `per_feed` from each. Feeds are
re-read at most every `refresh_minutes` (`refresh_s` tells the client how
often asking again is useful); each fetch goes through the fetch_page SSRF
guard (public hosts only unless `RIKO_ALLOW_PRIVATE_FETCH` /
`tools.allow_private_fetch`, re-checked on every redirect hop), 1 MB cap,
10 s timeout. A document with a DOCTYPE/ENTITY declaration is refused
(stdlib XML, no entity expansion). Titles are HTML-stripped and capped at
200 characters. A failing feed keeps its last good items (logged once per
distinct error). `configured: false` = no feeds set (the Show shows a hint).

#### GET /api/dashboard/lyrics?title=&artist=&album=&duration=

```json
{"found": true, "instrumental": false, "source": "lrclib", "cached": false,
 "synced": [{"t_ms": 1000, "line": "first line"}, {"t_ms": 3500, "line": "second"}]}
```

lrclib.net `/api/get` (title/artist/album/duration), then `/api/search`
(nearest duration within 10 s) as the fallback; only synced lyrics count
(`found`). `instrumental: true` = the track has no words. Cached in the hub
store per normalised title+artist: hits 30 days, misses 1 day (≤ 500
tracks). An lrclib outage answers `found: false` + `error` and caches
nothing. Lyrics off in the strip settings → `{found: false, disabled:
true}` with no request. The only header sent to lrclib is a descriptive
User-Agent.
