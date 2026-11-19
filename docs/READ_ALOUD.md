# Read aloud: she narrates a whole document, note or book (BACKLOG Planned item 9) — contract

Status: **round R1 started 2026-11-18** (owner: "start working on BACKLOG items 6, 7 and 9 overnight").
Owner decisions from 2026-11-13 are in docs/BACKLOG.md item 9 and are binding here. The one open fork asked on
2026-11-18 (where the bookmarks show on the web page) timed out, so it shipped as a "Reading" section in the History tab; **owner confirmed 2026-11-19: "history is
fine".**

## What the owner gets

- "Read me my note about the trip" / "read the file open in Kate" / "read me chapter 3 of Dune" / "read
  ~/Books/dune.epub" → she says one short line ("Okay, chapter 3 of Dune.") and then reads it **straight
  through**, in **her own persona voice**, until the end, a stop/pause, or he speaks. No chat between chapters.
- The bubble shows the paragraph she is reading (not the book); the chat history gets ONE line per start/resume:
  "Reading *Dune*, chapter 3 (The Spice)." — never the text.
- Controls: pause / resume / stop, skip / back a paragraph, next / previous chapter, "go to chapter 5",
  "where are we?" — by voice, typed chat, tray, app shortcuts (no Super), `riko-ctl read …`.
- Speaking to her pauses the reading (push-to-talk always; always-listen in the gaps between paragraphs, see
  "Barge-in"). Her chat reply does not resume reading unless he asks ("carry on").
- **The place is remembered on the hub** (one owner-wide store, all personas, all clients): "carry on with my
  book" / "continue reading Dune" resumes **two sentences before** the stop point, across restarts. The web
  page's History tab has a **Reading** section: title, source, chapter/position, progress, last read, with
  **Resume** (on the desktop) and **Delete**, plus **Upload a document** + **Read aloud**.
- Formats: txt, md, epub, docx, odt, rtf, html/htm, pdf (text layer only), legacy .doc (via an owner-installed
  converter; a clear tool error with setup steps when none is found). DRM ebooks and OCR are out of scope: say so.
- **No size limit:** extraction and hashing stream chapter by chapter; never the whole book in memory, never
  the book in one hub request. Only the bookmark and the chunks being spoken go to the hub.

## Architecture

The sources live on the PC, so reading is a **desktop** feature (like typing). The hub keeps bookmarks,
uploads, the web section, the `reading_list` tool, the intent pre-acts, and synthesizes each chunk through
the existing `POST /api/tts`.

```
desktop (riko/reading/)                                  hub
 source resolve → extractor (streaming chapters)          /api/reading* (bookmarks, uploads, resume/start events)
 → chunker → narrator thread ──POST /api/tts (per chunk, 1-2 ahead)──▶ Breeze, persona voice
 → viewer.play(wav, paragraph)  ◀─ events: reading_resume / reading_start
 → PUT /api/reading/{doc_key} (position, every few chunks + pause/stop/exit)
```

## Seams (exact — both children implement these literally)

### Bookmark object (hub store, owner-wide)

```json
{
  "doc_key": "9f2c…(32 hex)",          // first 32 hex of sha256 over the RAW FILE BYTES, streamed
  "title": "Dune",
  "source": {"kind": "file", "path": "/home/user/Books/dune.epub"},
                                        // kind: file | obsidian | kate | upload
                                        // obsidian: {"kind":"obsidian","path":"Trips/Lisbon.md"} (vault path)
                                        // upload:   {"kind":"upload","upload_id":"u_…","filename":"x.pdf"}
  "format": "epub",                     // txt md epub docx odt rtf html pdf doc
  "size_bytes": 812345,
  "chapters_total": 24,
  "chapter_index": 2,                   // 0-based
  "chapter_title": "The Spice",
  "paragraph_index": 14,                // 0-based within the chapter
  "sentence_index": 1,                  // 0-based within the paragraph
  "progress": 0.137,                    // 0..1, client-computed (chars before position / total chars)
  "status": "paused",                   // reading | paused | stopped | finished
  "persona": "furina",                  // last persona that read it (informational)
  "created_at": "…Z", "updated_at": "…Z", "last_read_at": "…Z"
}
```

Matching a document to an existing bookmark (desktop side): exact `doc_key` → else same `source.path`
(file edited in place) → else same `title` + `format` (file moved AND edited). A match on path/title re-keys
the bookmark: `PUT` the new key with the old position, then `DELETE` the old key.

### Hub routes (hub child; all need the hub key; documented in docs/API.md)

| route | what |
|---|---|
| `GET /api/reading` | `{bookmarks: [...]}` newest `last_read_at` first; `?status=` filter |
| `GET /api/reading/{doc_key}` | one bookmark or 404 |
| `PUT /api/reading/{doc_key}` | upsert; body = the bookmark fields above (minus timestamps) plus optional `"announce": "start"\|"resume"`; returns the stored bookmark. Validates types/ranges (422). `announce` appends ONE history row to `persona`'s chat (see below). Publishes `reading_changed {doc_key, op:"saved"}`. |
| `DELETE /api/reading/{doc_key}` | `204`; publishes `reading_changed {doc_key, op:"deleted"}` |
| `POST /api/reading/{doc_key}/resume` | publishes `reading_resume {doc_key, title, source}`; returns `{delivered: bool, reason?}` — `delivered:false, reason:"no desktop online"` when no registered client offers `read_aloud` |
| `POST /api/reading/uploads` | multipart field `file`; **streamed to disk** under `<data>/reading_uploads/` (never read whole into memory), extension must be one of the formats above (415 otherwise), cap = settings `reading.max_upload_mb` (default 512 → 413); → `201 {id, filename, format, size_bytes, sha256, created_at}` |
| `GET /api/reading/uploads` | `{uploads: [...]}` |
| `GET /api/reading/uploads/{id}` | streams the file (desktop downloads it) |
| `DELETE /api/reading/uploads/{id}` | `204` |
| `POST /api/reading/uploads/{id}/read` | body `{chapter?: int}`; publishes `reading_start {upload_id, filename, format, chapter?}`; → `{delivered, reason?}` like resume |
| `POST /api/tts` | **gains optional `"speed"`** 0.5–2.0 (default 1.0, 422 outside): pitch-preserving time-stretch of the WAV (ffmpeg `atempo` if the hub image has ffmpeg, else a numpy WSOLA/phase-vocoder); speed 1.0 returns the bytes unchanged |

The history row from `announce`: `role: "system"`, `source: "reading"`, `content: "Reading *<title>*, chapter
<n> (<chapter_title>)."` (resume: "Carrying on with *<title>*, chapter <n>."), `meta.reading = {doc_key, title,
chapter_index, chapter_title, op}`. The web History renders it grey like the touch note. It is the only trace
of reading in the transcript; reading never writes long-term memory facts. The LLM may see this one line
in context (so "what were we reading?" works); it never sees the text.

### Hub tool + intents (hub child)

- Hub tool `reading_list()` (read / ALWAYS): in-progress bookmarks (status ≠ finished, newest first, ≤ 10) as
  `{message, items:[{title, chapter, chapters_total, progress_pct, last_read}]}` with a one-line `message`
  ("You're 14% into Dune (chapter 3 of 24), last read yesterday.").
- `hub/intents.py` (per references "acting reliably"): conservative imperative matchers over normalised speech
  for (a) controls — pause/stop/resume/continue reading, skip/back a paragraph, next/previous chapter, go to
  chapter N, "where are we (in the book)"; (b) starts — "read me/read out/read aloud <thing>", "carry on with my
  book", "continue reading <title>". When a desktop that registered `read_aloud`/`reading_control` is online,
  the hub **pre-acts** through the client-tool channel (logged `auto`) and injects the tool's `message` so her
  reply is one honest short line. Plus the claim vocabulary ("I'll read", "starting chapter", "picking up where
  we left off", "pausing the book") for the claimed/promised-action guards. Mentions ("I read a book") must not
  match. Timer-fired turns never pre-act.
- **Reading-status pre-fetch (honesty, live bug 2026-11-19):** state QUESTIONS — "have you read it out?",
  "are you reading (it)?", "is it reading?", "did you finish?", "what are you reading?" — are READS, not
  actions. When a desktop offering `reading_status` is online, the hub calls it (read-only, logged `auto`,
  like the workspace-state pre-fetch) and injects the live state as the truth for the reply; a failed read
  must be answered honestly ("I can't see the reading state"), never with a claimed narration. Offline
  desktop: fall back to the hub's own bookmark, but only while it is fresh (the control-window age); unknown
  state → say so. A reply that claims the narration is playing RIGHT NOW ("it's reading right now") on a
  turn that ran no successful `read_aloud`/`reading_control`, while the live state is not `reading`, gets
  one claimed-action-guard retry with the state nudge. Timer-fired turns never pre-fetch.

### Desktop client tools (client child; names are literal, registered whenever reading is enabled)

| tool | risk / default | args → result |
|---|---|---|
| `read_aloud` | act / ALWAYS | `{query?: str, source?: "auto"\|"file"\|"obsidian"\|"kate"\|"upload"\|"bookmark", path?: str, upload_id?: str, chapter?: int\|str, from_start?: bool}` → `{message, title, chapter_index, chapters_total, chapter_title, resumed}`; resolves, extracts the chapter list, then **returns at once**; narration starts after the current turn's speech has finished |
| `reading_control` | act / ALWAYS | `{action: "pause"\|"resume"\|"stop"\|"next_paragraph"\|"previous_paragraph"\|"next_chapter"\|"previous_chapter"\|"goto_chapter"\|"where", chapter?: int}` → `{message, state}`; `resume` with no session resumes the most recent unfinished hub bookmark |
| `reading_status` | read / ALWAYS | `{}` → `{state: idle\|reading\|paused, title?, chapter_index?, chapters_total?, chapter_title?, progress?, message}` |

`source: auto` order: an explicit path → a hub bookmark whose title matches the query (fuzzy) → an Obsidian note
(when the Local REST API is configured) → the active Kate document (when desktop awareness is on; warn in
`message` if the tab has unsaved changes) → `find_file` over its normal roots. File reads follow the existing
appedit rules: under `$HOME` only, never `.ssh`, `.gnupg`, `.password-store`, `.config`, `.local`, hidden dirs,
symlinks out of `$HOME`. Ambiguous matches → ToolError listing up to 5 candidates (she asks which).

### Desktop ← hub events

`reading_resume {doc_key}` → resume that bookmark (fetch it, re-resolve its source, re-key on edit) ·
`reading_start {upload_id, filename, format, chapter?}` → stream-download the upload to
`~/.cache/riko/reading/<id>.<ext>` and read it · `reading_changed` → refresh any cached list.

## Narration rules (client child)

- **Chunking:** paragraphs, merged up to ~`reading.max_chunk_chars` (default 900) and never split mid-sentence;
  a paragraph longer than that splits at sentence ends. Headings are spoken as their own short chunk
  ("Chapter three. The Spice."). Format-specific cleanup happens in `riko/reading/` BEFORE the existing speech
  cleaner: markdown markup/front-matter/wikilink syntax, footnote marks (`[12]`, `^3`, superscripts), page
  numbers/running headers in PDFs, tables → "(a table follows: N rows)" or skipped, code blocks → "(code
  skipped)", image alt text skipped. **Do not edit `riko/speech.py` or `hub/speech.py`** in this round.
- **Gapless:** synthesize ahead — chunk n+1 (and n+2 when `reading.prefetch` = 2) is requested from
  `POST /api/tts` (persona = active persona, `speed` = `reading.speed`) while chunk n plays. This is the
  documented exception to the "one Breeze request per reply" rule (docs/VOICE.md / spoken-text rules).
- **One voice at a time:** narration and chat replies never overlap. A new turn (PTT press, a VAD segment that
  passes the noise filter, typed text, a fired timer) **pauses** reading at the current sentence first; the
  page clip is stopped (add a page command if none exists). A reply never auto-resumes reading. Starting a
  session mid-turn is safe: the narrator waits for the CURRENT turn's reply speech to finish before its
  first clip (the session's turn-speech gate), so narration never fights or replaces the reply audio.
- **Play reports (honesty, live bug 2026-11-19):** a sentence counts as read ONLY when the page reports
  that exact clip played to its end (`/done` with `{reason:"ended", clip}`; the page also reports
  `{reason:"error"}` when the clip never played, and `voice:stop` actually cuts the running audio). A
  failed, cut or refused play does NOT advance the "read so far" counter and never marks the document
  finished: the bookmark stays at that sentence (`paused`, reason `viewer`) until a retry plays it.
  `status: finished` implies every chunk was really played and `progress: 1.0`.
- **Barge-in:** push-to-talk works any time. Always-listen keeps the VAD held while a clip plays (no self-
  hearing) and re-arms it for `reading.listen_gap_ms` (default 700) between chunks; a voiced start inside a gap
  pauses before the next chunk. Document this honestly in the README (no echo cancellation exists).
- **Music ducks** exactly as for speech (`on_speak` hook around each clip).
- **Bookmark saves:** on start (with `announce`), every 3 chunks, on pause/stop/finish, on persona switch,
  on app exit (best-effort, bounded 2 s). Hub down → keep a local pending save under the app state dir (env
  override, see tests rule) and flush it later; never block narration on the hub.
- **Resume** starts two sentences before the saved sentence (or the paragraph start), within the chapter.
- **Persona switch mid-book:** pause; the next "carry on" continues in the new persona's voice.
- **Tray:** a "Reading" submenu (Pause/Resume, Stop, Next chapter, Previous chapter, title + progress as a
  disabled item) shown only while a session exists. Shortcuts under `desktop.shortcuts` (app-local, never
  Super). `riko-ctl read pause|resume|stop|next|back|next-chapter|prev-chapter|status`.
- **Local fast path:** while a session is active or paused, the desktop matches the short exact control phrases
  itself (pause, stop, resume/carry on, next/previous chapter, skip, back, where are we) before any hub turn —
  instant and offline; anything else goes to the hub. "Where are we" is answered locally in her voice via
  `/api/tts` ("Chapter three of twenty-four, The Spice — about fourteen percent through.").
- Config `reading:` section in `character_config.yaml` (enabled true, speed 1.0, prefetch 1, max_chunk_chars
  900, listen_gap_ms 700, resume_back_sentences 2, save_every_chunks 3, doc_converter "auto"). Loaders accept
  YAML booleans and strings.

## Extractors (client child)

Streaming, no network, licence-clean (MIT/BSD/Apache/PSF; no AGPL/GPL libraries linked into the app). Prefer the
stdlib: epub/docx/odt are zip+XML (`zipfile` + `xml.etree.ElementTree.iterparse`), html via `html.parser`, rtf via a
small stdlib parser or `striprtf` (BSD). PDF: `pypdf` (BSD) page by page; use the PDF outline for chapters when
present, else page groups. Legacy `.doc`: `antiword`/`catdoc` if installed, else `soffice --headless
--convert-to txt` into a temp dir (owner-installed; never install anything); none found → ToolError with setup
steps. Each extractor exposes `chapters()` (titles + lazy loaders) and yields paragraphs per chapter lazily.
Test each on small real files committed under `tests/data/reading/` (made by the child with stdlib writers or
the owner-installed LibreOffice headless, public-domain text only, e.g. a Project Gutenberg excerpt).

## Ownership (round R1)

| owner | files |
|---|---|
| **R1-hub** | `hub/**`, `tests/test_hub_*`, `docs/API.md` |
| **R1-client** | `riko/reading/**` (new), `riko/hub_client.py`, `riko/client_tools.py`, `riko/session.py`, `riko/viewer.py`, `desktop.py`, `bin/riko-ctl`, `client/**`, `character_config.yaml`, `tests/conftest.py`, `tests/test_reading_*`, `tests/data/reading/**`, root `pyproject.toml` + `uv.lock`, `README.md` |
| reviewer | `docs/READ_ALOUD.md`, `docs/BACKLOG.md` |

The client child codes against the hub routes in this doc and tests with a fake hub; the hub child never touches
`riko/**`. Contract concerns are reported, not edited into this doc.
