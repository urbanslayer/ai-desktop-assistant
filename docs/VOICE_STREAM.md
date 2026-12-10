# Voice streaming: she starts talking while Breeze is still generating

Status: VS1 (hub stream route) and VS2 (desktop streamed playback) — merged, full suite green (3,715 passed), hub deployed to eve and live-verified (2026-12-04). Live check: 125-char / 8.80 s clip streamed in 14 chunks (2.87 s total; headers/first bytes in 6 ms, instant 6 ms cache hit on `/audio` with `pcm_equal=True`, ASR transcription exact). Cross-system probe: 0.203 s vs 5.834 s time-to-first-audio for ~230 chars.

## Why (measured baseline)

Breeze-TTS-2 on eve (v0.1.6, CUDA build, Q8_0, `--parallel 1`) generates at about **3x real
time** and its first audio leaves the server after **~85–350 ms** (breeze's own log:
`270 frames in 20 flushes, first audio 85 ms`). But the hub's audio routes read Breeze's whole
response, re-encode it and only then answer, and the desktop only starts the clip once the whole
WAV has arrived. So the silence before she speaks is the FULL synthesis time:

| Reply (spoken chars) | Audio | Silence before she speaks today |
| --- | --- | --- |
| 253 (live `POST /api/tts`, 2026-12-04) | 15.6 s | **5.0 s** (Jahoda), 5.4 s (Furina, cfg 4) |
| ~1000 | ~65 s | ~20 s |
| 1380 (longest recent reply) | ~90 s | ~30 s |

Median recent reply: ~300 spoken chars. Breeze's own docs (`docs/performance.md`,
`docs/server.md` "Streaming without stutter") are built around streaming: the body is chunked and
arrives roughly every 2 s of audio, with a tiny first chunk. Model quantisation (Q6_K/Q4_K) would
only buy 10–20 %; streaming turns ~5 s into well under a second. **Owner decision (2026-12-04):
stream her voice; keep the Q8_0 model, the spoken-length cap and every persona's cfg_scale as
they are.**

**Update (2026-12-10, owner decision):** Breeze on eve now runs `--parallel 2` (via `BREEZE_ARGS`
in its `.env`; warmup on, `--chunk-max` default). Measured after the switch: ~+25 MiB VRAM, a
single ~4.6 s clip in 1.7 s, two concurrent ~5.8 s clips both done in 2.5 s with no busy
rejection. cfg_scale is unchanged (Furina stays at 4.0, whose streams take both slots). The
`--parallel 1` figures above are the pre-streaming baseline. Tuning notes: `tts/README.md`
"Speed tuning".

## Goal and acceptance

- Desktop chat reply, page open, hub voice: time from the ChatResult arriving at the desktop to
  her voice starting on the page **≤ 1.0 s** for a 250-char reply (today ~5 s), measured on the
  real eve stack after deploy, and in the cross-system probe with a pace-faithful fake Breeze.
- The words survive: the streamed audio transcribed by eve's ASR matches the text, and the WAV
  the hub caches after a stream is byte-identical in content (same samples) to what was streamed.
- Nothing else changes: bubble, lip sync, emotion/actions schedule, ducking, deferred music
  (`after_speech`), VAD echo tail, voice gate, read-aloud, greeting, the Android Show and the web
  page keep working exactly as before (they may keep using the non-streamed routes).

## Seams

```
desktop session ──GET audio_stream_url (hub key)──► hub ──POST /v1/audio/speech (stream)──► breeze
      │  tee to local file                            │  tee to buffer → on clean end: re-encode +
      ▼                                               ▼  write the SAME cache file /audio would
viewer local route /stream/<token> ◄── page <audio src> (progressive, analyser lip sync unchanged)
```

### VS1 — hub (owner: hub-side child; files `hub/**`, `tests/test_hub_*`, `docs/API.md`)

1. **`GET /api/messages/{id}/audio/stream`** — same auth, same 404/409/503/502 rules and SAME
   cache key/text/emotion as `GET /api/messages/{id}/audio` (reuse `serve_cached_audio`'s inputs;
   no second cleaner, no new cache naming).
   - Cache hit → serve the cached WAV (plain `FileResponse`, fine for progressive playback).
   - Cache miss → open Breeze in streaming mode and forward bytes to the client **as they arrive**
     (`StreamingResponse`, chunked), as a browser-playable progressive stream. Format is the
     child's choice, proven by the VS2 headless check: either a WAV header with max/unknown length
     fields followed by s16le PCM (Breeze's OpenAI route already sends exactly that for
     `response_format: wav`), or Breeze's streamed MP3. Header `X-Riko-Audio-Estimate-S` = an
     estimate of the spoken duration (chars ÷ ~15 chars/s, or better from a measured ratio) so the
     client can size the bubble before the end is known.
   - While streaming, tee every byte into memory. On a CLEAN end, re-encode exactly as today and
     write the cache file the non-streamed route would write, so a later `GET …/audio` (Show, web,
     replays) is a cache hit and never synthesises twice. On a truncated/failed Breeze stream
     (Breeze closes early after the first chunk — see its docs), close the client connection early
     and write NO cache file.
   - **Single flight per cache key:** a concurrent `/audio` or `/audio/stream` for the same key
     while a stream is in flight must not start a second Breeze request: `/audio` waits for the
     in-flight one (bounded by the existing TTS timeout) and then serves the cache; a second
     `/audio/stream` may either join the in-flight tee (replay buffered bytes, then live) or wait
     and serve the file — the child picks the simpler correct one and tests it.
   - Breeze 409 (busy) before the first byte: keep today's retry-with-backoff behaviour. 404
     unknown voice: keep today's re-register-and-retry-once behaviour.
   - Client disconnect mid-stream: keep reading Breeze to the end and still write the cache (the
     desktop falls back to `/audio`, which must then be a cache hit), unless that is impractical;
     in that case abort Breeze and leave no partial cache file. State which in the PR summary.
2. **ChatResult gains `audio_stream_url`** (additive; old clients ignore it) everywhere
   `audio_url` is a `/api/messages/{id}/audio` path: chat replies, timer turns (events stream
   `turn_finished` payload), touch replies. `null` exactly when `audio_url` is null. Greeting and
   `POST /api/tts` stay as they are (greetings are cached after the first play anyway).
3. `docs/API.md`: document the route, the header, the field, the single-flight rule and the
   "truncated body = error" rule. `docs/VOICE.md`: one paragraph pointing here.
4. Tests (`tests/test_hub_voice_stream.py`): a fake Breeze that streams chunks with delays proves
   (a) the first client bytes arrive before Breeze finishes (assert on timing with the delays, not
   on wall-clock luck), (b) the cache file equals the non-streamed route's file for the same
   input, (c) truncated Breeze stream → client sees an early close, no cache file, (d) single
   flight: `/audio` during an in-flight stream triggers exactly ONE Breeze request, (e) cache hit
   serves the file, (f) `audio_stream_url` present/absent alongside `audio_url` on chat, timer
   and touch results.

### VS2 — desktop + page (owner: client-side child; files `riko/**`, `client/**`, `desktop.py`, `tests/` non-hub)

1. `riko/hub_client.py`: `open_audio_stream(url)` → a streaming response (requests
   `stream=True`, the hub key in the header as today; connect timeout short, read timeout per
   chunk, not for the whole clip).
2. `riko/session.py _speak` (tts: hub): when the result carries `audio_stream_url` AND the avatar
   page is open, play streamed; otherwise (no field = older hub, no page = speakers via
   sounddevice, any error before the first byte) use today's blocking `/audio` path unchanged.
   Thread `audio_stream_url` through every caller that passes `audio_url` today (chat result,
   events-stream timer turn, touch reply).
3. `riko/viewer.py`: a streamed variant of `play()` (same `play_lock`, same return values
   `ended/failed/stopped/timeout`, same `say` emit). The viewer's local HTTP server gets a route
   (e.g. `/stream/<one-time token>`) that pipes the hub stream to the page as it arrives AND tees
   it to a file under the served audio dir. The hub key never reaches the page. The `say` event
   carries the estimate (`X-Riko-Audio-Estimate-S`) as `seconds`; when the stream ends the viewer
   knows the real duration (bytes ÷ 48000 for s16le mono 24 kHz, or decoder info for MP3).
   The page-ended timeout becomes "estimate + 10 s, extended while bytes are still arriving",
   never a fixed bound that can cut a long reply.
4. Page (`client/index.html` / `client/js/*`): the `<audio id="voice">` element plays the stream
   progressively; the analyser/lip-sync graph is unchanged. Guard the `durationchange`
   refinement: a non-finite or absurd `voice.duration` (max-length WAV header → hours, or
   `Infinity`) must NOT replace the estimate; only a finite duration within 3x of the estimate
   does. Bubble pacing and the director's action schedule keep using the estimate until then.
   `ended`/`error` reporting and the clip id rules (`voiceClipId`) are unchanged.
5. Tests: unit tests for the fallback matrix (no field / no page / error before first byte /
   error after first byte → "failed", no duplicate playback), the tee file equals the streamed
   bytes, the timeout extension, the page's duration guard (node test on the extracted helper).
6. **Headless proof (the child owns the capture slot this round):** serve a progressive WAV (and
   MP3 if the hub child picks MP3 — coordinate through the contract: VS1 chooses; until it
   reports, prove WAV) from a local test server that sends ~2 s of audio per second with a tiny
   first chunk, load the page headlessly (`client/tools/capture_frames.py` or a small dedicated
   script, Chromium `--mute-audio`), and show `voice.currentTime` advancing BEFORE the server has
   sent the last byte, `ended` arriving after the last byte, and lip-sync vowel weights non-zero
   while it plays. One capture at a time, never during a full test suite.
7. **Cross-system probe** `scripts/voice_stream_cross_system_probe.py` (+ opt-in slow test):
   a REAL scratch hub subprocess (launch recipe in the brief) with a pace-faithful fake Breeze
   (first chunk after ~100 ms, then ~2 s of audio per ~0.7 s), the REAL `riko` session/viewer
   code with only the page faked (records when the first audio byte reaches the page route).
   Prints time-to-first-audio for a 250-char reply via the stream path vs the old path.

## Out of scope (backlog)

- Android Show and the web chat page streaming their replies (they keep `audio_url`; the hub's
  single flight + cache means a stream started by the desktop also speeds up their replays).
- Speaking while the LLM is still generating (sentence-by-sentence TTS from the token stream) —
  a bigger change to the "one Breeze request per reply" rule; revisit after VS1/VS2 are measured.
- Q6_K / Q4_K model and cfg_scale changes (owner kept them as they are). `--parallel` went
  from 1 to 2 later (2026-12-10, see the update under "Why").
