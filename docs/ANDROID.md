# Riko for Android: kiosk / lock-screen companion (BACKLOG Planned 1)

Status: **contract written 2026-11-27. Rounds A1 (app shell, settings, chat, push-to-talk, kiosk) and W1
(hub dashboard proxy for Home Assistant) merged 2026-11-27.** Later rounds below are planned, not started.

## Owner decisions (2026-11-27)

- **Main device: Amazon Echo Show 5 (1st gen, 2019, codename `checkers`) flashed with LineageOS 18.1**
  (R0rt1z2/bengris32's amazon-oss port, unlocked with amonet + TWRP; XDA thread "[UNLOCK][ROOT][TWRP][UNBRICK]
  Amazon Echo Show 5 1st Gen - 2019 (checkers)"). The app must also run on other Android devices: Fire OS 7/8
  tablets, LineageOS devices and phones.
- **minSdk 26** (Android 8). Fire OS 5 is out of scope: its WebView can't run the avatar page.
- **Lock screen + kiosk = home launcher that shows over the lock screen and wakes the screen**, plus an
  **optional full lockdown as device owner** (one adb command), which can only be exited from Settings
  behind a PIN.
- **Presence (camera):** nobody seen for N minutes → photo frame; at night → screen "off". Someone arrives
  → back to the dashboard, and she greets once (with a cooldown).
- **Wake word:** phase 1 reuses the desktop's name gate (always listen, answer only when her name is
  said). Phase 2 adds on-device openWakeWord with a trained "hey <name>" model.
- **Listening modes:** push-to-talk, always listen, wake word (name gate).
- **Avatar:** a small copy of the ACTIVE persona's avatar on the left or right (a setting, or off). Fixed
  framing: no zoom gestures.
- **Pages:** swipeable, multi-page: dashboard (widgets: Spotify, Tidal, Home Assistant, clock, timers…),
  photo frame, and more later.
- **Photo frame:** the same features as the owner's PhotoFrame app (`PhotoFrame-New/photoframe`, his own
  code, ported in).
- **Settings page** similar to the desktop's (connection, persona, voice, avatar, kiosk…).

## The target device: what it means for the design

Echo Show 5 (1st gen) facts (amazon-oss LineageOS 18.1 port; jxlarrea/lineageos-echo-kiosk-satellite
device guide):

| Fact | Consequence |
|---|---|
| **Android 11 (API 30)**, no Google Play Services | No GMS anywhere (no Firebase, no Play ML Kit, no FCM). `targetSdk 30`, like PhotoFrame. |
| **MediaTek MT8163, 4× Cortex-A53, 1 GB RAM** (~400 MB free with a kiosk app running) | Classic Android Views, not Compose. Small dependency set. One WebView at most. The avatar needs a low-memory mode (A3), measured on the device. |
| **5.5" 960×480 landscape screen** | Layouts designed for 960×480 dp-ish landscape first (it reports ~ 160–213 dpi). Avatar pane ≈ a third of the width (≈ 300×480), pages fill the rest. Big touch targets: the touchscreen is slow to react. |
| **1 MP front camera** | Presence via low-res frame differencing (CameraX ImageAnalysis at ~320×240, a few fps). |
| **2 microphones (raw mic 0), one speaker**, no reliable platform echo canceller | Same echo rule as the desktop: hold the VAD while she speaks, resume after a short tail. Play her voice through `STREAM_MUSIC`. |
| **Top button = power + hardware mic privacy** (a ~1.5 s hold mutes the mics in hardware; the red light shows) | Detect "mics delivering pure silence/zeros" and show a "mic muted" chip instead of failing silently. |
| **No lock screen if the owner sets Screen lock = None**; adb is available; no accounts on the device | Device owner via `adb shell dpm set-device-owner` works (Android needs no accounts on the device). |

The device can't be inspected from the PC unless the owner connects it over adb (`adb connect <ip>:5555`).
Until then, every round's gates are JVM unit tests plus a clean `assembleDebug`, and the owner installs the
APK. Device-side checks (memory, frame rate, mic) wait for the owner's go-ahead to use adb on the Show.

## Architecture

- **Location:** `android/` in this repo (a self-contained Gradle project). Toolchain copied from
  PhotoFrame, which builds on this host: **AGP 8.5.2, Kotlin 1.9.24, Gradle 8.7 wrapper, JDK 17 target,
  compileSdk 34, minSdk 26, targetSdk 30.** The application id is `dev.riko.companion` and the app is named
  "Riko". The APK is named `riko-android-<versionName>-<buildType>.apk` and copied to
  `~/Applications/riko-android/` after assemble (as PhotoFrame does; the path is built from `user.home`).
- **UI:** Views + ViewBinding, `ViewPager2` for the pages, `androidx.preference` for Settings.
- **Networking:** OkHttp 4.12 (also needed later for WebDAV) + `org.json`. Coroutines for background work.
- **Pages are registered, not hard-coded:** `pages/PageRegistry.kt` holds an ordered list of `PageSpec(id,
  title, factory)`. Later rounds add a page by adding its own package plus one registry line. Settings
  sections work the same way (`settings/SettingsRegistry.kt`: one `PreferenceFragmentCompat` per section,
  each with its own XML).
- **Kiosk shell:** `KioskActivity` is the only always-on activity. Its layout = avatar pane (left/right/
  gone) + `ViewPager2` + a bottom strip (her last line as a speech bubble, the listening chip, a big
  push-to-talk button).
- **No secrets in tracked files:** the hub URL default is blank (the settings show
  `http://192.0.2.51:8002` as a hint only). The hub key and ASR key live in `EncryptedSharedPreferences`
  (androidx.security-crypto, Keystore-backed), are write-only in the UI ("•••• set" / blank = unchanged),
  and are never logged.

### Talking to the hub (docs/API.md is the wire source of truth)

- `GET /api/health` for the Settings "Test" button and the startup probe.
- `GET /api/state` + `GET /api/personas` (persona picker, active persona name/keywords for the name gate,
  `voice_version` for audio caching), `POST /api/active` to switch.
- `POST /api/chat` with `voice: true` for spoken turns; she speaks the reply by fetching `audio_url`
  (auth header) into the app cache and playing it with `MediaPlayer`. **The bubble shows `reply`; audio is
  the hub's audio of `speech`.** The Android app never runs its own TTS, so it never needs the speech
  cleaner.
- `GET /api/events?wait=…` long-poll (param `wait`, not `timeout`) for replies started elsewhere: timer
  turns (`origin: "timer"`), persona switches, `now_playing`. A timer turn plays on the Show when the Show
  is the device that set it, or when no desktop is online. (Who-speaks rules across devices are
  BACKLOG item 10; until then: play `origin: "timer"` turns only when `GET /api/clients` shows no
  embodied desktop online.)
- **Client registration:** `POST /api/clients/<id>/register` with `kind: "android"`, a stable id
  persisted on first start (`android-<8 hex>`), `name` = the device name from Settings (default
  "Echo Show"), `tools: []` for now; heartbeat every 30 s; `DELETE` on clean exit. A3 adds `body`.
- **Greeting on start:** once per app process start, after the first successful health probe: the active
  persona's greeting (`/api/personas/<id>/greeting/audio?v=<voice_version>`) in the bubble and the
  speaker, never stored in history (same as the desktop).
- **Timeouts:** chat 300 s (tool turns take minutes), others 5–10 s. Every network call runs off the main
  thread; errors show as a short chip, never a crash.

### Voice input

- **ASR:** like the desktop's `remote` mode: an OpenAI-compatible `POST <asr_url>/audio/transcriptions`
  (multipart, `model=whisper-1`-style field as the desktop sends it — read `riko/asr.py` — with
  `response_format=verbose_json` and a vocabulary `prompt`: the hub's persona names, active first, plus
  the Settings vocabulary). ASR URL and key are Settings fields (the desktop's `remote_asr.url`).
- **Push-to-talk (A1):** hold the on-screen mic button (≥ 96 dp); the "listening…" chip shows while held;
  release → WAV (16 kHz mono PCM16, `AudioRecord`) → ASR → `POST /api/chat`. Drop only empty or
  punctuation-only text ("heard nothing" chip). A clip under 0.3 s is ignored.
- **Always listen (A2):** Silero VAD (onnxruntime-android, the same model the desktop uses) on a
  dedicated reader thread; no visual indicator for VAD segments until the transcript passes the
  evidence-based noise filter (`no_speech_prob`/`avg_logprob`/`compression_ratio`/voiced probability —
  never a phrase blocklist); hold while she thinks and speaks; resume `echo_tail_ms` (200) after her
  audio ends with a primed pre-roll. Branch on the clip's SOURCE (`vad` vs `ptt`), never the mode.
- **Wake word mode, phase 1 (A2) = always listen + the name gate:** a Kotlin port of `riko/name_gate.py`
  (active persona name + hub `keywords` + Settings aliases, whole-word fuzzy, `hey <name>` stripped,
  multi-word names, follow-up window 12 s after a reply, naming a different persona switches to her
  first). The port must pass the same cases as `tests/test_listen_name_gate.py` (copy them as a JUnit
  table).
- **Wake word phase 2 (A7):** openWakeWord ONNX models on-device (melspectrogram + embedding +
  wake-word head), a trained "hey <name>" model per persona, dropped into the app's files dir.

### Kiosk / lock screen

- `KioskActivity` declares `MAIN` + `HOME` + `DEFAULT` (it can be chosen as the home app), and
  `showWhenLocked` + `turnScreenOn` (API 27+ attributes; on API 26 the equivalent window flags), keeps the
  screen on while kiosk mode is on, runs immersive sticky fullscreen, and is `singleTask` +
  `excludeFromRecents`-safe. Being the home app also makes it start after a reboot.
- **Full lockdown (optional):** `KioskAdminReceiver` (a `DeviceAdminReceiver`). When the app is device
  owner (`adb shell dpm set-device-owner dev.riko.companion/.kiosk.KioskAdminReceiver`), Settings offers
  "Lock this device to Riko": `setLockTaskPackages` + `startLockTask`, `addPersistentPreferredActivity` for
  HOME, `setKeyguardDisabled(true)` (API 28+), `setStatusBarDisabled(true)`, and stay-awake while
  plugged in (`setGlobalSetting(STAY_ON_WHILE_PLUGGED_IN)`). Unlocking needs the Settings PIN. Not device
  owner → the setting explains the adb command and offers plain screen pinning instead.
- **Getting into Settings:** a long-press (1.5 s) on the clock or a small gear in a corner; when a PIN is
  set, it asks for it first. The PIN is stored as a salted hash.
- **"Screen off" is a black overlay + lowest backlight** (as PhotoFrame's night mode does), not a real
  screen-off: the activity stays resumed, so the camera and mic keep working (Android 11 blocks camera
  access from the background). Any touch, presence or her speaking lights it again.
- The README documents the owner's steps for the Show: Screen lock = None, choose Riko as the home app
  (or `adb shell cmd package set-home-activity dev.riko.companion/.KioskActivity`), the optional
  device-owner command, and that the command fails if the device already has a device owner (e.g. the
  Kiosk Satellite image) or any account.

### Avatar pane (A3)

- The pane shows the SAME page as the desktop (`client/index.html` + `client/js/**` + vendored
  three/three-vrm), copied into the APK's assets by a Gradle task at build time (never duplicated in git),
  in a WebView served through `WebViewAssetLoader` (https://appassets.androidplatform.net/…).
- The page talks to its host through the same HTTP routes `riko/viewer.py` serves (`/next`, `/control/…`,
  audio root, avatar file…). A3 implements the needed subset in-app (loopback server or a JS bridge —
  the child decides after reading `riko/viewer.py` and the page's fetches) and documents it here.
- Android mode: `?android=1` (or the existing desktop flag set) = fixed framing, no zoom/scroll gestures,
  no roam/walk, no touch-limb grab in phase 1 (pats may come later), device pixel ratio capped at 1, frame
  rate capped (30, 20 when idle), and morph-target pruning for low RAM. The active persona's VRM is
  fetched from `GET /api/personas/<id>/avatar` (ETag cached) and reloaded on persona switch.
- She lip-syncs to her voice the way the desktop does (the page plays the clip, or the app feeds it the
  amplitude envelope — A3 decides from the page code).
- Memory gate on the real device: total PSS of the app (`dumpsys meminfo dev.riko.companion`) and the
  WebView renderer under 350 MB with the owner's active avatar; if a model cannot fit, the pane shows the
  persona's still portrait instead (rendered once on the PC side, or the hub's avatar thumbnail if one
  exists) and says why in Settings.

### Photo frame page (A4)

Port of PhotoFrame (local folder via SAF, Nextcloud public share via WebDAV, SMB via jcifs-ng, recursive
to 8 levels, EXIF orientation, crossfade, interval, shuffle, the three scaling modes, rotation-aware,
512 MB offline cache, periodic rescan, night blanking). It becomes `pages/frame/**` + a "Photo frame"
Settings section. It is a normal page AND the idle screen (below). PhotoFrame's own activity/service/
boot receiver are not ported (the kiosk shell owns those).

### Presence (A5)

- CameraX `ImageAnalysis` (front camera, ~320×240, ≤ 4 fps, luminance only) → frame-difference motion
  score with an adaptive threshold; optional face check later (no GMS, so a bundled detector only).
- States: `present` → `away` after `away_minutes` (default 5) without motion/touch/speech → photo frame
  page full screen (avatar pane hidden) → during `night` hours (default 23–07) the black overlay.
  Motion/touch/speech → `present`: wake, back to the dashboard, and she greets once if the last greeting is
  older than `greet_cooldown_minutes` (default 60). Night arrivals wake the screen but don't greet.
- Camera off = presence off (Settings), and the app works without a camera (touch/voice wake only).
- No image ever leaves the device or is stored.

### Dashboard widgets (A6, with hub W1)

- Widgets are tiles on dashboard pages (more pages = swipe): clock/date, her next timers (`GET
  /api/timers`), Spotify now playing with play/pause/next (hub `GET /api/spotify/now-playing` + the
  existing Spotify control routes), Home Assistant tiles (hub W1 routes below), weather later.
- **Home Assistant goes through the hub** (W1), so the HA token stays in eve's hub `.env` and never
  reaches the Show.

#### Music on the Show (owner decision 2026-11-28: hub first + one generic Android layer)

Two layers, each with the least code that does its job:

1. **Hub = search, voice requests and remote control (already built for Spotify).** "Play some lo-fi"
   spoken to the Show is a normal chat turn; the hub's Spotify tools run it whichever client asked. The
   Spotify tile reads `GET /api/spotify/now-playing` and uses the existing control routes, so it also
   shows and controls music playing on the phone, the PC or an Echo. No Spotify SDK in the app.
2. **Android media sessions = whatever plays ON the Show.** A `NotificationListenerService`
   (`media/MediaWatch.kt`) + `MediaSessionManager.getActiveSessions` gives now-playing (title, artist,
   art, position) and transport controls (play/pause/next/previous/seek) for ANY local player: the Spotify
   app, the Tidal app, Bluetooth audio, anything, with no per-service code. The owner grants it once:
   `adb shell cmd notification allow_listener dev.riko.companion/dev.riko.companion.media.MediaWatch`
   (Settings shows the status and the command). The tile prefers the local session when one is playing,
   else the hub's Spotify snapshot.
- **Her voice over music:** her clips request `AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK`, so Android ducks the
  Spotify/Tidal app itself (no custom ducking code, unlike the desktop). Release focus when the clip ends.
- **Sound out of the Show for Spotify:** install the official Spotify Android app; it is then a Spotify
  Connect device the hub can transfer to/play on ("play it on the Show"). The in-app librespot receiver
  stays the BACKLOG stretch. Check on the device first that the Spotify app runs without Google Play
  Services on this LineageOS build, and its memory cost next to the avatar (the A3 memory rule decides
  whether the avatar falls back while a music app is open).
- **Rejected: the Spotify App Remote SDK** — more code (dashboard registration with the app's signing
  fingerprint, an auth flow, an extra library) for control the hub already has.

#### Tidal (owner has created TIDAL developer API credentials, 2026-11-28)

- TIDAL's developer platform: a **client ID + client secret** per app; catalog access by client
  credentials, user data (favourites, playlists) by OAuth Authorization Code + PKCE; **audio playback only
  through TIDAL's official Player SDK (Web/iOS/Android)** — the API itself streams nothing, like Spotify's
  Web API. Re-verify the current terms, scopes and SDK requirements (minSdk, login) when the round starts.
- **Where the credentials live: eve's hub `.env` only**, as `RIKO_TIDAL_CLIENT_ID` and
  `RIKO_TIDAL_CLIENT_SECRET` (the secret must never reach the Show, the desktop or the repo). The hub round
  adds them under `environment:` in `hub/compose.yaml`, a write-only status in the web Settings (Tidal
  card like Spotify's: configured / connected), and the user login (PKCE, loopback redirect rules as in
  docs/SPOTIFY_NOTES.md) with the refresh token stored hub-side.
- **Hub round T1:** `tidal_search(query, kind?)` / `tidal_play(query_or_id, kind?)` tools that resolve a
  query to TIDAL track/album/playlist ids. `tidal_play` hands the resolved `{kind,id,url,title,artist}`
  to the client tool `tidal_play_local` on an online client (contract: docs/API.md
  "TIDAL (docs/ANDROID.md T1)"); if no player is online the tool result says so plainly and carries
  the link. Favourites/playlists ride the PKCE login (refresh token stored hub-side).
- **Android round T2:** play the resolved id ON the Show — first try handing it to the installed TIDAL app
  (a `tidal.com/track/<id>` link intent, or `playFromSearch`/`playFromMediaId` on its media session through
  layer 2 — test on the device whether the TIDAL app accepts either from another app); only if neither
  works, embed the TIDAL Android Player SDK (more code, its own login, memory next to the avatar).
  Control and now-playing come free from layer 2 either way.
- **Verified API facts (reviewer probe + official spec, 2026-11-28):**
  - Spec: TIDAL OpenAPI v1.10.277 — https://tidal-music.github.io/tidal-api-reference/tidal-api-oas.json
    (base `https://openapi.tidal.com/v2`; auth `https://auth.tidal.com/v1/oauth2/token`; login
    `https://login.tidal.com/authorize`).
  - Client credentials: `POST /v1/oauth2/token`, `Authorization: Basic base64(id:secret)` +
    `grant_type=client_credentials` → `{access_token, expires_in: 14400, scope: "", token_type:
    "Bearer"}` (verified live).
  - Search (verified live): `GET /v2/searchResults?filter[query]=…&countryCode=GB
    &include=tracks,albums,artists,playlists` (JSON:API: ordered ids in `data[0].relationships.<kind>
    .data`, objects in `included`; included search items carry NO relationships — artist/album names
    come from the by-id read). The old `GET /searchResults/<query>` path form is 400
    `INVALID_RESOURCE_ID`; lowercase `searchresults` is 404.
  - By-id: `GET /v2/tracks/{id}?countryCode=GB&include=artists,albums` with
    `Accept: application/vnd.api+json` (verified live). Durations are ISO-8601 (`PT3M28S`).
  - Login scopes (spec `Authorization_Code_PKCE`): user.read playlists.read collection.read
    entitlements.read playback search.read. Redirect URI must be registered EXACTLY — the hub uses
    `http://127.0.0.1:8912/callback` (paste-back fallback, like Spotify's 8911 flow).

### Later rounds

- A7 openWakeWord (above). A8 embedded Tailscale (BACKLOG Planned 1, needs the owner's tailnet answers)
  and phone ↔ PC hand-off (BACKLOG Planned 10).

## Rounds

| Round | Scope | Status |
|---|---|---|
| A1 | Project, kiosk shell + pager with page registry, Settings (Connection, Persona, Voice: push-to-talk only working, Avatar side, Kiosk/lockdown, PIN), hub client + registration + events + greeting, chat bubble, push-to-talk → ASR → chat → her voice | done (owner device test pending) |
| W1 | Hub dashboard proxy for Home Assistant (below) | done, deployed to eve 2026-11-27 (live status: configured + reachable) |
| A2 | Always listen (Silero VAD) + wake-word mode phase 1 (name gate port) + mic-muted detection | planned |
| A3 | Avatar pane (WebView, shared client page, low-memory mode, lip-sync, body registration) | planned |
| A4 | Photo frame page (PhotoFrame port) | planned |
| A5 | Presence (camera) + idle/night/greet state machine | planned |
| A6 | Dashboard widgets: clock, timers, Spotify (hub) + local media sessions (any player on the Show), Home Assistant tiles (W1), audio-focus ducking | planned |
| T1 | Hub: TIDAL credentials, login, search + play tools | done, deployed to eve 2026-11-28, live search verified (creds in eve's hub .env; owner: register redirect `http://127.0.0.1:8912/callback`) |
| T2 | Android: play TIDAL ids on the Show (TIDAL app hand-off, Player SDK only if needed) | planned |
| A7 | On-device openWakeWord "hey <name>" | planned |
| A8 | Embedded Tailscale, phone ↔ PC hand-off | planned (needs owner answers) |

### Round A1 scope (basic functionality)

1. Gradle project as in *Architecture*; `android/README.md` (build, install on the Show, home app,
   device owner, logcat tag `Riko`).
2. `KioskActivity` + kiosk mechanics (*Kiosk / lock screen*), device-owner lockdown toggle, PIN.
3. `PageRegistry` with two pages: **Home** (big clock + date, the persona's name, the hub connection
   state) and a **placeholder** page proving swiping works ("More pages coming"). Page dots.
4. Avatar pane placeholder (the persona's name in a framed panel) on the left/right/gone per Settings;
   A3 replaces its content without changing the layout contract (pane width = `avatar_width_pct` of the
   screen, default 32).
5. Settings sections: Connection (hub URL, hub key, ASR URL, ASR key, vocabulary, Test → health + ASR
   reachability), Persona (list from the hub, switch), Voice (listen mode list with all three values;
   `always`/`wake_word` are selectable but show "coming in the next update" and fall back to
   push-to-talk; name aliases; follow-up seconds), Avatar (side left/right/off, width %), Kiosk (keep
   screen on, show over lock screen, device-owner status + lockdown, PIN set/clear, open Android
   settings), About (version, client id).
6. Hub client, registration + heartbeat, events long-poll, greeting on start, push-to-talk turn, reply
   bubble + voice playback, persona switch reflected everywhere.
7. Unit tests: hub client (MockWebServer: every route above, auth header, timeouts, error mapping), WAV
   encoder, multipart ASR request shape (exact fields), settings model defaults/migrations, PIN hash,
   page registry, listen-mode fallback; plus the opt-in scratch-hub cross-system probe.

## Round W1: hub dashboard proxy for Home Assistant (hub side)

Routes (hub key auth like every `/api/*` route; HA base URL and token from the existing `RIKO_HA_URL` /
`RIKO_HA_TOKEN`, which hold the HA base URL and a long-lived token; HA REST API):

- `GET /api/dashboard/ha/status` → `{configured, reachable}` (reachable = HA `GET /api/` answered within
  3 s; cached 30 s).
- `GET /api/dashboard/ha/entities?domain=<d>&q=<text>` → `{entities: [{entity_id, name, domain, state}]}`
  from HA `GET /api/states`, for picking tiles. Names come from `attributes.friendly_name`. Sorted by
  domain then name. Only these domains are listed: `light switch fan input_boolean scene script
  media_player cover climate sensor binary_sensor weather`.
- `GET /api/dashboard/config` / `PUT /api/dashboard/config` → `{ha_entities: [entity_id, …]}` (≤ 48,
  stored in the hub DB, order kept). This is the list of PINNED tiles, shared by every dashboard client.
- `GET /api/dashboard/ha/states` → `{entities: [{entity_id, name, domain, state, attrs}]}` for the pinned
  entities only, in pinned order, from one HA `GET /api/states` call (cached 2 s). `attrs` is a small
  whitelist per domain: `brightness` (0–255) / `color_mode` for lights; `media_title`, `media_artist`,
  `entity_picture` (as a hub-proxied path or omitted — never an HA URL carrying a token), `volume_level`
  for media players; `current_position` for covers; `current_temperature`, `temperature`, `hvac_action`
  for climate; `unit_of_measurement`, `device_class` for sensors; `temperature`, `temperature_unit`,
  `humidity` for weather. A pinned entity HA doesn't know → `state: "unavailable"`.
- `POST /api/dashboard/ha/action {entity_id, action, value?}` → `{ok, state}`. **Only pinned entities**
  (anything else → 403 with a plain message). Allowed actions per domain: light/switch/fan/input_boolean:
  `toggle turn_on turn_off` (+ light `brightness` with `value` 0–100 → `brightness_pct`); scene/script:
  `turn_on`; media_player: `media_play_pause media_next_track media_previous_track volume_set`
  (`value` 0–100); cover: `open_cover close_cover stop_cover`; climate: `set_temperature` (`value`
  number, ±5 of the current target). Anything else → 400. The response re-reads the entity's state once
  (after ~300 ms) so the tile updates.
- Errors: HA unconfigured → 503 `{error: "Home Assistant is not configured on the hub"}`; HA unreachable
  or 5xx → 502 with a plain message; HA 401 → 502 "Home Assistant rejected the hub's token". The token
  never appears in any response, log line or exception message.
- Owner decision carried over: no confirmation for exposed-device control. The pinned list is the
  allowlist (HA's REST API ignores HA's Assist exposure list, so the hub must not act on unpinned
  entities).
- `docs/API.md` gets a "Dashboard (Android kiosk, docs/ANDROID.md)" section with these shapes.
- Tests: a fake HA built from a REAL captured `GET /api/states` response (entity ids/names anonymised
  in the fixture), covering every route, the allowlist, the attribute whitelist, the caching and every
  error mapping.

## File ownership

| Round | Owns | Must not touch |
|---|---|---|
| A1 (and every A-round) | `android/**`, `docs/ANDROID.md` status lines for its round | `hub/**`, `client/**`, `riko/**`, `desktop.py` |
| W1 | `hub/**`, `tests/test_hub_dashboard*.py`, `docs/API.md` | `android/**` |
| A3 | `android/**`; a small `?android=1` branch in `client/**` if needed (then it owns `client/**` for that round, with `node --test js/` green) | `hub/**` |

## Gates

- Android: `cd android && ./gradlew --no-daemon testDebugUnitTest assembleDebug lintDebug` green (lint
  errors fail; warnings reported). JVM tests use JUnit4 + OkHttp `MockWebServer` + Robolectric where a
  Context is needed. Fakes of hub responses are built from docs/API.md examples and a real response
  captured from a scratch hub, not invented shapes.
- A **scratch-hub cross-system probe** for every round that adds hub calls: a real `uv run python -m
  hub.server` on a scratch port (`RIKO_HUB_KEY=test`, blank `RIKO_TTS_BASE_URL`, scratch `RIKO_HUB_DATA`),
  driven by the app's REAL Kotlin hub client from a JVM test tagged as slow/opt-in
  (`-PcrossSystem=true`).
- Hub: `uv run pytest -q` full suite (run by the reviewer), `docker compose -f hub/compose.yaml config -q`.
- No real LAN address, private domain, home path or username in tracked files (`grep -rnE
  '192\.168\.|gott\.|/home/lain'` on the diff = 0).
- One heavy job at a time on the PC: a Gradle build counts as one; never during the reviewer's full
  pytest run.
