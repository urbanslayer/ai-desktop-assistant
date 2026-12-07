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
  Decisions (2026-11-29):
  - **One model per persona, phrase "hey <name>"** (hey jahoda / hey furina / hey asuka / hey mochi —
    the persona's display name). The mel + embedding front end runs once; every persona's head (~200 KB)
    scores the same embeddings, so "hey Mochi" while Jahoda is active switches to Mochi (same switch
    path as the name gate), then the utterance goes to her.
  - **Pipeline on the existing A2 reader thread** (it alone owns AudioRecord): 16 kHz frames feed both
    Silero (512 samples) and openWakeWord (1280-sample / 80 ms chunks → 32-band mel → 96-d embeddings
    over a 16-frame window → heads). A detection (head probability ≥ that head's threshold — the
    hub's `wakeword.threshold` when present else the Settings fallback — plus the Settings
    sensitivity offset, with a
    single-frame patience — `WakeDetector.DEFAULT_PATIENCE = 1`, changed from 2 by A7f, see
    below — and a 2 s refractory) arms a capture: the audio from the wake word's start
    (pre-roll ring) through VAD end-of-speech becomes the clip. The hey-phrase is stripped from the
    transcript like the name gate's `hey <name>`; if nothing follows the wake word she answers with a
    short "yes?" bubble + chime and listens for up to 6 s.
  - **Composition with the text gate:** listen mode `wake_word` now means "on-device wake word when a
    model for the active persona is installed, else the A2 text name gate" (Settings shows which is
    active). Wake-detected clips skip the text gate (already addressed). The follow-up window (12 s
    after her reply) still accepts speech without the wake word. No audio reaches eve's ASR until a
    wake word or follow-up window arms it — that is the point of A7 (BACKLOG 8).
  - **Where models come from:** trained on eve (GPU) by a reproducible job in `tools/wakeword/`
    (openWakeWord's training recipe: synthetic positives from many TTS voices incl. the persona's own
    hub voice, the standard negative feature set, adversarial near-names), published by the hub as
    `GET /api/personas/<id>/wakeword` (ONNX head, ETag; 404 = none) and listed in the persona JSON
    (`wakeword: {phrase, version, threshold}` — the per-head detection threshold
    from `tools/wakeword/pick_threshold.py`; a client falls back to its local
    threshold when the field is absent). The app caches heads in its files dir
    keyed by version. Front-end
    models (melspectrogram.onnx, embedding_model.onnx; Apache-2.0, licence in android/README.md) ship
    in the APK assets. openWakeWord's pre-trained heads are CC BY-NC-SA — never committed or shipped;
    a test may download one to a scratch dir.
  - Battery/CPU: measured 2026-11-29 on the Show (3 heads + front end, wake-word mode, 3 min of
    /proc task ticks): mic thread 74.5% of one core — far above the 14% (A2) + 10% target; the mel +
    embedding front end dominates (avg 56 ms per 80 ms chunk, 3/123 chunks late, no drops; pipeline
    idle in push-to-talk). Device is wall-powered; owner live-test decides whether A7c must optimise
    (skip scoring during VAD silence / move off the reader thread).
  - **Implementation (A7b, landed):** `tools/wakeword/` (README = pinned stack, pipeline, eval
    numbers, head sha256s). Heads train on eve via openWakeWord v0.6.0's recipe with piper
    multi-speaker positives + the persona's own hub-voice clips + adversarial near-names, and are
    evaluated on held-out voices, other personas' hub voices and the published validation features.
    **The exported ONNX head's final layer is nn.Sigmoid() — its output is already a
    probability; the A7a runtime compares it directly against the head's threshold (no
    extra sigmoid).**
  - **CPU fix (A7c, landed):** the front end is VAD-gated — Silero's per-frame speech
    probability (already computed for the segmenter; one scoring, shared) arms the gate at
    a low 0.2 with 1.5 s hang, and a >=2.5 s raw ring replays the freshest ~1.31 s on arm so
    a phrase starting before the crossing is still fully scored. openWakeWord scoring moved
    off the mic reader thread to a dedicated low-priority `riko-oww` worker behind a bounded
    64-frame queue (non-blocking offer, drop-oldest, logged once per open gate); the reader
    thread only runs Silero + a PCM copy. ORT session options pinned explicitly (intra-op 1
    = reference `ncpu=1` semantics — identical scores at 1 vs 2 on the parity fixture —
    inter-op 1, graph opts ALL). Parity: gated vs ungated max head score 0.9995 vs 0.9995
    (tolerance 0.05), both fire; a quiet-room stream scores zero mel chunks. Measured
    2026-11-29 on the Show (4 heads, wake-word mode, quiet room, 216 s of /proc task
    ticks): **mic thread 14.8%** (A2 baseline 14%), **riko-oww worker 0.05%** (the gate
    never opened at -54 dBFS ambient), no late chunks, zero ASR requests, PSS 346 MB,
    MemAvailable min 144 MB, no crash/lmkd — vs 74.5% before. **uint8 dynamic-quantized
    front-end variants were evaluated and rejected**: full quantization collapses the head
    score (max 0.11 vs 0.9995) and embedding-only quantization drifts single chunks by
    0.33 (> 0.05 parity rule) with no host-side speedup — the fp32 Apache-2.0 assets stay.
  - **Diagnostics + wake-path fixes (A7d, landed 2026-11-30):** owner report — "she wouldn't respond
    on the wake word setting, and push to talk didn't really respond either until i tried to refresh
    the app", and logcat had already rotated (~1 min buffer) so the device evidence was gone.
    - `core/DiagLog` writes an app-private rolling event log, `files/diag/riko-events.log`
      (512 KB × 3 files total, plain text, ISO-Z timestamps + category). It records state
      transitions and outcomes ONLY — listen start/mode, VAD alive heartbeat (~every 30 s with the
      peak dBFS), mic mute/return/error, head scores ≥ 0.3 (persona, score, effective threshold),
      wake fire/armed/late-replay/yes?, follow-up windows, segment sends (seconds, voiced seconds —
      never transcript text, never audio), namegate verdicts (paths + char counts), ASR/chat
      start/end with latency + chars (never the transcript), prewarm dispatches, pane-state
      transitions, app start. `sanitize()` strips URLs and key/token/Bearer material so a hub URL
      pasted into a message can never write its key to disk. Read without root:
      `adb shell run-as dev.riko.companion cat files/diag/riko-events.log`.
    - **Late-fire race fixed:** the fire is computed on the `riko-oww` worker and delivered on the
      NEXT reader frame; with continuous speech the gate stays open and the worker can lag enough
      that the whole "hey <name> <request>" segment CLOSED before the fire arrived — the controller
      then answered "yes?" and silently dropped the segment holding the request (exactly the owner
      symptom). The last unarmed dropped segment is now kept for `LATE_FIRE_REPLAY_MS` (3 s) and a
      fire arriving after the close replays it as the wake clip instead; it is cleared whenever the
      audio goes stale (echo hold starts, tail-resume primes, a segment routes while armed).
    - **Feedback while waiting:** PTT/wake turns push `thinking` to the page (her thinking
      expression) and the `thinking…` chip the moment the clip is submitted; the page mirrors
      `speaking`/`idle` from the shell. An unheard post-"yes?" follow-up now answers
      `didn't catch that` instead of silence. A PTT press/release while a turn is in flight shows
      `still thinking…` (was: silently swallowed) and the tap is ALWAYS stopped first — the old
      early return while busy left `pttTapping` latched with the tap buffer growing.
    - **Stuck-turn self-heal:** a busy flag that never sees its terminal (page never POSTs /done,
      renderer kill) kept the ears held and the PTT dead until an app refresh — that is what
      "refresh the app" fixed. `onBusy(true)` now arms a 180 s watchdog that forces the release,
      shows `no answer — reset` and stops a wedged clip.
    - Tests: `DiagLogTest` (line format, rotation bounds, no-secrets rule), `WakeCaptureTest`
      late-fire replay trio, `WakeFollowCaptureTest` (opt-in head: recorded fixture → real
      pipeline/worker/gate/controller → wake clip → window-open follow-up segment),
      `WakeEndToEndTest` (wake clip → ASR → chat with the name NOT required, didn't-catch chip,
      hub-failure chip + log lines, diag chain reconstructable from disk), `BusyFeedbackTest`
      (still-thinking chip, watchdog self-heal).
    - **Device check (2026-11-30, Echo Show 5):** installed `-r`, no uninstall/clear. The diag log
      captured app start (mode/avatar/bubble), `mode change` lines both directions when switching
      wake word → push to talk → wake word through the Settings UI, wake pipeline start with all
      four heads + thresholds, `controller up`, `vad alive` heartbeats (peak ≈ −58 dBFS, quiet
      room) and pane transitions; 54 lines on disk, zero matches for http/key/token/192.168 (the
      no-secrets rule holds on device). Process never restarted. Idle CPU unchanged from A7c:
      `riko-mic` 15.2 % of one core (A7c 14.8 %), `riko-oww` 0.0 % (gate closed in silence),
      PSS 321 MB. End state left on **wake word** — the owner's symptom — so a retry writes
      score/fire/replay lines to the log.

- **Wake-window evidence + opt-in clip store (A7e, landed 2026-11-30):** owner retry — said
  "hey Jahoda" twice in wake-word mode, nothing happened; the A7d log showed
  `[prewarm] dispatch source=vad` + `segment ignored (not armed)` but **no score line at all** —
  the A7d per-chunk rule only recorded scores ≥ 0.3, so a real-voice attempt scoring 0.29 looked
  identical to 0.01 (heads are trained on synthetic TTS; thresholds 0.30–0.52 + sensitivity offset).
  - `listen/WakeWindow`: one summary line per gated window (gate arm → gate close), logged
    **whatever the scores are**: `window armed=yes 1.9s scored=23 max: jahoda=0.21/0.52
    nicole=0.03/0.30 ...` — per-persona MAX head score vs the threshold in force, scored mel-chunk
    count (`scored=0` = gate opened but the front end scored nothing). Replaces the A7d
    `score persona=` per-chunk lines (cheaper AND lossless for tuning). Voiced-but-unarmed segments
    keep the A7d `segment ignored (not armed)` line, so every voiced event leaves exactly one line.
    PCM kept from the catch-up ring on, capped at the first ~2.5 s (the phrase sits at the window start).
  - `listen/WakeClipStore` + Settings > Voice **"Save wake attempts for tuning"** (default **OFF**;
    summary says plainly that short clips stay on the device): when ON, each closed window is saved
    as a 16 kHz mono PCM16 WAV under `files/diag/wake/` (~2.5 s, ≈80 KB), score summary IN the
    filename (`wake-20251130-131043.421Z_jahoda=0.213t0.52_...wav`), ring-replaced at 20 files.
    **Never uploaded automatically** — pulling them needs the owner's consent (`run-as` + `adb pull`).
    Toggling the switch applies to the very next window (the store is read at close time).
  - Tests: `WakeWindowTest` — summary line format/armed/scored/max-vs-threshold with fake heads,
    zero-scored and silent-head cases, cancel = no line, pipeline seam (window opens at arm,
    closes exactly once AFTER the final frame is scored), WAV header + byte round-trip, ring cap at
    20 oldest-first, default OFF in `AppSettings`.
  - **Device check (2026-11-30, Echo Show 5):** see the round report — window lines appear in the
    diag log on VAD activity and the new switch shows OFF in Settings > Voice.

- **Follow-up-window + no-fire fixes (A7f, landed 2026-11-30):** owner retry on the A7e log —
  the wake word worked once, then: `yes-prompt shown + 6 s listen window` (:32.930) followed by
  `hold off (echo tail)` (:33.086) and a real follow-up utterance 4.8 s later logged
  `segment ignored (not armed)` (:37.746); separately a window logged
  `max: ... jahoda=0.70/0.52` with **no fire and no explanation** (:48.489).
  - **BUG 1 — the echo tail wiped the post-"yes?" window:** the prompt + chime go through the
    echo hold; the UI opens the window (`allowNextUtterance`, also `onWakeNothing`/the armed
    nothing-followed path) *during* that hold, and the tail-resume in
    `AlwaysListenController.onFrame` blanket-cleared `listenUntilMs = 0` ~200 ms later — the
    promise "say it now" died before the owner answered. Fix: resume keeps an *open* window
    (and then also skips the tail priming — primed audio is her own voice and would spend the
    window on an echo segment). The post-"yes?" window is `WAKE_LISTEN_WINDOW_MS` (6 s,
    docs/ANDROID.md A7 — **not** the Settings "follow-up window" `followUpSeconds` = 12 s,
    which is the post-*accepted-reply* window and still composes via `followUpOpen()`).
  - **BUG 2 — patience 2 ate isolated peaks:** `WakeDetector` required TWO consecutive raw
    chunks >= threshold (patience 2), but openWakeWord's own `Model.predict` has no patience
    and the hub's per-head thresholds were picked single-frame — the owner's real speech
    peaked 0.70 (over 0.52) in one 80 ms chunk and never fired. Default patience is now
    `WakeDetector.DEFAULT_PATIENCE = 1` (documented constant); patience > 1 stays configurable.
    (Checked, no bug: the sensitivity offset is applied once in `effectiveThreshold`, and the
    window summary logs the exact map the detector consumes — reported max == tested value.)
  - **Every non-fire above threshold explains itself:** `WakeDetector.onSuppression`
    (rate-limited per persona+reason) reports `warm-up` / `patience` / `refractory`; the shell
    logs `[wake] fire suppressed: <reason> persona=… score=…`. A fire the worker computed but
    the echo hold discarded → `fire suppressed: hold — N undelivered`; a fire delivered while
    a turn had just closed the ears → `fire suppressed: busy`.
  - Tests: `WakeCaptureTest` (late-fire replay → phrase-only → yes-prompt window opened during
    the echo hold → follow-up 4.8 s later rides out as `wake_follow`, reproducing the device
    sequence), `WakeDetectorTest` (single-frame peak fires, patience/refractory/warm-up
    suppression reasons + rate limit).

- **ASR-verified wake + capture cap (A7g, landed 2026-12-01):** owner: watched a YouTube video
  on the PC speakers and Jahoda answered **twice** — the log showed `[wake] fire` →
  `turn accepted … name not required` on transcripts that were pure video speech (no name), one
  clip carrying **28 s** of continuous video audio (the armed capture rode the VAD silence rule
  to the segmenter's 30 s ceiling); she even stored false "facts". Head scores alone cannot tell
  "Hey Jahoda" from TV talk — only the words can. Fixes:
  - **Second-stage verification (the fire is a hypothesis, the transcript is the proof):**
    `KioskSession.runWakeTurn` only trusts a `wake` clip when its OWN ASR transcript addresses
    the fired persona — `NameGate.wakeNameMatches(transcript, names)` = the existing fuzzy
    `mentions` over name/keywords/aliases, plus a deliberately tiny `NameGate.ASR_MISHEARINGS`
    table (currently `jahoda → yehoda/yehuda/jehuda`, spellings that sit BELOW the fuzzy floor;
    `yahoda`/`johoda`/`jehoda`/`"ya hoda"` already pass fuzzy). The table is wake-only: a stray
    "yehuda" in ordinary talk still cannot open the text gate. No name → the turn dies
    **silently** (no "yes?", no chat, no bubble): `[wake] rejected: name not in transcript
    (chars=N, score=S)`. The post-"yes?" `wake_follow` keeps "name not required" — the wake that
    opened it was already verified; late-fire replay clips are `wake` and pass the same check.
    Empty `names` (no roster loaded) accepts — the app must never swallow audio blind.
  - **`WAKE_MAX_CAPTURE_MS = 12_000`:** the armed capture is cut after 12 s of speech even when
    the VAD never closes (`VadEngine.forceClose`, no overhang dropped), logged `capture cap
    12.0s reached — cut and sent`; the name check then decides. The fired persona + score are
    tracked through the window (`WakeWindow.noteFire` → `WakeSummary.firePersona/fireScore`) so
    the session knows WHO the transcript must name.
  - **Accepted/rejected clips for retraining:** when "Save wake attempts for tuning" is ON, a
    window that CONTAINED a fire is parked in `listen/WakeClipTagger` (bounded: 4 pending,
    60 s expiry, verdict-free parks never touch disk) until the session's verdict, then stored
    into the same ring tagged `_accepted` / `_rejected` (hard negatives) — tag appended AFTER
    the timestamp prefix so name-sort pruning stays correct. Unfired windows store untagged
    exactly as before (A7e).
  - Tests: `NameGateTest` accept/reject transcript table (video-like sentences reject;
    "Hey Jahoda.", "Hey Yahoda, …", mishearing-table spellings accept), `WakeCaptureTest`
    (12 s cap cuts exactly once, normal clips untouched), `WakeClipTaggerTest` (park → tagged
    save, switch-off never writes, expiry drops silently), `WakeEndToEndTest` (name-verified
    wake chats; video-speech fire rejected silently with the reject line + rejected verdict;
    phrase-only wake still asks "yes?"), `WakeWindowTest` (fire rides the summary, tagged
    names keep the timestamp prefix).

### Kiosk / lock screen

- `KioskActivity` declares `MAIN` + `HOME` + `DEFAULT` (it can be chosen as the home app), and
  `showWhenLocked` + `turnScreenOn` (API 27+ attributes; on API 26 the equivalent window flags), keeps the
  screen on while kiosk mode is on, runs immersive sticky fullscreen, and is `singleTask` +
  `excludeFromRecents`-safe. Being the home app also makes it start after a reboot.
- **Screen orientation (UI2, owner incident 1 Dec):** system auto-rotate came back ON outside the app and
  spun the Show into portrait under KioskActivity. The app is robust instead: Settings > Kiosk
  "Screen orientation" (Auto (follow system) / Landscape / Portrait), applied via `requestedOrientation`
  by `KioskActivity` (create + start) and `SettingsActivity` (create + resume), and live when changed in
  Settings. Default when unset: **Landscape (`SCREEN_ORIENTATION_SENSOR_LANDSCAPE`) on devices whose
  natural orientation is landscape** (the Show panel is 960x480 landscape and every layout contract is
  built for it), **Auto on phones** (`core/ScreenOrientation`). `OrientationPolicyTest` pins the
  resolution + application. Never touch the owner's `accelerometer_rotation`/`user_rotation` to prove it.
- **Full lockdown (optional):** `KioskAdminReceiver` (a `DeviceAdminReceiver`). When the app is device
  owner (`adb shell dpm set-device-owner dev.riko.companion/.kiosk.KioskAdminReceiver`), Settings offers
  "Lock this device to Riko": `setLockTaskPackages` + `startLockTask`, `addPersistentPreferredActivity` for
  HOME, `setKeyguardDisabled(true)` (API 28+), `setStatusBarDisabled(true)`, and stay-awake while
  plugged in (`setGlobalSetting(STAY_ON_WHILE_PLUGGED_IN)`). Unlocking needs the Settings PIN. Not device
  owner → the setting explains the adb command and offers plain screen pinning instead.
- **Getting into Settings:** a long-press (1.5 s) on the dashboard clock tile (HOME1; it was the Home
  page's clock) or the small gear beside the page dots; when a PIN is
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
- **Seam decision (A3, implemented):** the page's contract is POST-heavy (`/say`, `/done`, `/control/*`,
  JSON bodies; `shouldInterceptRequest` cannot see POST bodies), so `WebViewAssetLoader` alone cannot
  carry it. The app instead runs `avatar/ViewerServer.kt`: a tiny HTTP/1.1 server bound to
  `127.0.0.1:0` (random port) inside the app process that serves the copied assets and replicates
  viewer.py's routes byte-compatible: `GET /` (the page), static files under the asset root,
  `GET /settings` (the pane geometry + persona as `INIT_FIT_KEY` settings), `GET /avatar.vrm?v=id:ver`
  (503 until cached), `GET /audio/<name>` (only app-staged clips), `GET /animations.json`,
  `GET /next?r=1` (`{events, audio}`, popped once, `r` marks the AUDIO-ready gate), `POST /say`,
  `POST /done?clip=<name>` (viewer.py tolerance: unparseable body = plain `ended`; a `clip` from a
  replaced/stopped clip is ignored), and `POST /control/<cmd>` (`body-capabilities` reaches the app,
  everything else answers `{ok:true}`). Per-launch token: WebView loads `/?android=1&t=<token>` once;
  the response sets an `rtk` cookie and every later request (fetch + audio element) must present the
  token (cookie or `?t=`) or it gets 401 — nothing else on the device can drive the pane. Path
  traversal outside the asset/audio roots is refused (404). Clip completion is synchronous:
  `KioskSession` blocks on `playClip()` exactly like the desktop's play_audio blocks the worker, so
  push-to-talk stays held while she speaks.
- Android mode: `?android=1` (or the existing desktop flag set) = fixed framing, no zoom/scroll gestures,
  no roam/walk, no touch-limb grab in phase 1 (pats may come later), device pixel ratio capped at 1, frame
  rate capped (30, 15 when idle), and morph-target pruning for low RAM. The active persona's VRM is
  fetched from `GET /api/personas/<id>/avatar` (ETag cached) and reloaded on persona switch.
- Pane layout (owner review, 28 Nov; **content-column contract added 29 Nov, A6c**): the pane is a
  **full-height column** on the chosen side (`avatar_side`, width = `avatar_width_pct` of the screen,
  default 32) spanning screen top to just above the bottom strip — a negative bottom margin applied in
  `KioskActivity.applyPaneReach` (no static margin in the XML) reaches the pane over the strip down to
  just above the status-chip row; the pager keeps its own bounds so pages never slide under anything.
  Its background is the app's dark theme colour (`@color/bg`) and the page paints see-through in Android
  mode (the `desktop` CSS class path), so she is never on a white card — before load, live, or in the
  still-portrait fallback (fitCenter, dark around it). The page frames her for the column
  (`androidFrame()` under `?android=1`): the skull→feet span ~88.5% of the pane height, feet rest 7.5%
  above the pane's bottom edge — the pane ends just above the status-chip strip (layout contract,
  FROZEN: the bubble/chip block lives under her; the strip occupies the rest of the screen; the status
  chips stay under her too). Re-applied on every resize and persona (re-)attach; the width-fit fallback
  uses the shoulder-driven idle silhouette (NOT the raised-hand envelope — that shrunk her to 55%), so
  a narrow column never crops her and a wide one still gets the full-height fill. The A6b on-device
  measurements (Jahoda skull y=12, feet y=299 in the 0..324 pane, chip row at 412 on the 960x480 Show)
  predate A6c — the strip lost the mic button, so the column grew slightly and `androidFrame` re-fits
  automatically on the resize; A6c device screenshots re-measure.
- Controls vs the avatar (A6c contract, owner review of the A6b screenshots — the mic sat on her legs
  with the pane on the right): **nothing but her speech bubble may ever cover the avatar.** UI2
  (owner ask 1 Dec: "move the push-to-talk mic into the bottom right corner, lower it"): the ≥96 dp
  mic button now floats in the **screen's** outer bottom corner — 8 dp from the bottom and the side
  edges — as a root-level view in `activity_kiosk.xml` below the content column. The side rule is
  KEPT (a fixed bottom-right mic once sat on her feet): pane left/off → mic at the screen's
  bottom-right corner; pane right → mirrored to the bottom-left (`KioskActivity.applyMicCorner` flips
  the mic gravity and mirrors the dots-row order together). The settings gear still lives inside the
  **content column** (`contentCol`): it sits beside the page dots inside the slim 32 dp dots row at
  the bottom of the content column — never over the pane — with a `micSpace` (108 dp = mic + margin
  + slack) mirroring the mic footprint so the dots stay centred between the gear and the mic. The
  gear keeps its 48 dp touch target and overflows the slim row by 8 dp above/below
  (`clipChildren=false`); the pages' own 12 dp bottom padding keeps it clear of every tile. The pager
  fills the content column from the top down to that dots row — no full-width mic band. The lowered
  mic's band overlaps only the reserved outer end of the bottom strip: `applyMicCorner` keeps a
  112 dp (8 margin + 96 mic + 8 clearance) padding on the strip's mic side, so her last line and the
  status chips never slide under it. The dashboard grid keeps the A6b weighted no-scroll plan and
  reserves ONLY the mic corner: the bottom row of tiles ends before the mic's edge + 8 dp (112 dp
  from the column's mic-side edge; the HA page insets its last inner row), the rows above use the
  full width; clock text and now-playing art/controls scale up into the freed height. Non-dashboard
  pages respect the corner too (the frame page's idle-screen button parks in the opposite corner);
  the full-bleed photo may bleed under the floating mic, and the idle full-screen frame hides the mic
  entirely (as does the strip going away with it).
- She lip-syncs to her voice the way the desktop does: while the pane runs, `KioskActivity.avatarPane()`
  exposes it (LIVE plays at once, LOADING rides the 20 s voice-gate wait so a greeting that fires
  mid-load still reaches her mouth) and every reply AND greeting clip goes through the page
  (`viewer.play`: `/next` carries the clip + the say event, the page plays it, the bubble/mic-hold key
  on its terminal `/done` report); off / portrait-name fallback return null and the app's `MediaPlayer`
  plays (no lip-sync there — accepted for the fallback ladder). The Android fps post carries
  `mouthMax {aa,oh}` — the peak viseme weight the motion layer drove since the last report — logged
  by the app as the lip-sync proof. (Found while wiring this: R2-fix had renamed `setVowelTarget`'s
  store to the smoothed `_vowel` while `_vowelShapes` reads the target `_vowels` — the mouth ran on
  raw-feed residue with no attack/release. Fixed + regression test in `js/motion.test.js`.)
- Edges (owner review: jagged at DPR 1): the WebGL context now requests `antialias: true` on Android too.
  Measured on the device 28 Nov with Jahoda live and MSAA ON: idle fps 15 (= the idle cap, not lower),
  app PSS 378 MB (≈ unchanged vs 379–398 MB with AA off), renderer PSS 85 MB / RSS 121 MB,
  MemAvailable 244–247 MB, zero renderer deaths — both keep thresholds met (idle fps ≥ 12,
  MemAvailable ≥ 150 MB), and screenshot edge statistics confirm softer transitions
  (hard 2-step gradients −34%, mild transitions +17%). AA stays on.
- Bubble lifetime (owner report, 28 Nov: the greeting line sat there forever and survived persona
  switches): a spoken line hides 6 s after its clip reaches a terminal state (`VoicePlayer.onFinished`
  fires on completion/error/stop; the page path reports it after `/done`), a text-only line hides after
  4 s + 60 ms per character capped at 20 s (`BubbleTiming`), a new line replaces the old one immediately,
  and any persona switch (`onPersona` with a new id — Settings or hub-side) clears the bubble at once.
  Greeting frequency unchanged: still exactly one greeting per app launch.
- ONE reply bubble (owner report 30 Nov: "she has two sets of text appear — one in the bubble, one at
  the bottom of the screen"): while the pane is LIVE **the page's own speech bubble is the reply text**
  and the native strip bubble under the chip bar stands down for the line (`KioskActivity`
  `bubbleBelongsToPage()`; a strip bubble that was shown while the pane still loaded is retired by the
  session's `onBubbleTakenByPage` handoff right before the clip goes through the page). The strip stays
  the fallback display for pane off / portrait-name fallback / still loading, and clip-less lines
  (text-only replies, a greeting with no audio) reach the LIVE page as a `show_text:true` say with
  `seconds:0` (`AvatarPane.pushSayText`) so the text-only rules keep applying. The page honours the
  same A3 lifetime rules in Android mode itself (`client/js/bubble.js` `ANDROID_BUBBLE`: re-arm 6 s at
  every voice terminal — `onended`/`onerror`/`voice:stop`; text-only 4 s + 60 ms/char capped 20 s; a
  `persona` event clears the bubble). Settings > Avatar > **"Speech bubble"** (default ON) turns reply
  TEXT off completely — voice only: the session then sends the say event with `show_text:false` (page
  plays the clip, shows nothing) and the strip suppresses its own bubble too. Status chips (listening,
  heard-nothing, mic muted, camera covered, errors) and the wake "yes?" prompt are NOT reply text and
  stay visible either way. Bubble placement is unchanged (frozen contract: it rides her head — above
  the head, else on the torso below the chin, never over the face; at the Show's 252–307 px pane width
  `placeBubble` clamps to pane width − 16 px margins, verified on the device).
- Latency seam (UX1): the app pokes `POST /api/chat/prewarm {persona?, source}` (202; hub debounces
  hub-side too) when a turn is ABOUT to come — presence arrival (A5 Wake effect), wake-word detection
  (A7 `onWake`), push-to-talk **press-down** (before capture starts), and always-listen VAD speech
  start — so the LLM spin-up overlaps the user's speech. Fire-and-forget on IO, debounced per source
  for 30 s client-side (`core/Prewarm.kt`, all four trigger sites run on the main thread), and a 404
  from an older hub — or any failure — is swallowed in `HubClient.prewarm`: it must never break or
  delay the turn itself.
- Viewer log noise (reviewer: `GET /next auth=true` + `→ 200 … 26B` ~7×/s from the page's 150 ms
  polling drowned the turn's own lines): `ViewerServer` now logs an authenticated `/next` ONLY when
  the poll actually carried audio/events (`/next -> say/clip`), plus errors as before (auth failures
  still log every request). The 150 ms interval itself stays — it costs one tiny loopback response
  per tick and measured app CPU is unchanged (see the UX1 device log); lengthening it would add up
  to 150 ms to clip start, which the A3 contract refuses.
- Memory gate on the real device (measured 28 Nov, Echo Show 5 1 GB, Jahoda 60 MB
  VRM live: app PSS ~337 MB, renderer RSS ~129 MB, system MemAvailable ~208 MB, no
  lmkd kills). An absolute PSS ceiling is the wrong signal — the pane stays **live**
  and only steps down when the *system* is under sustained pressure (`avatar/MemoryRule.kt`,
  sampled every 5 s while live, pure function + unit tests): (a) the WebView renderer
  process has died twice, or (b) `ActivityManager.MemoryInfo.availMem` stays under
  120 MB for 30 s continuously, or (c) `lowMemory` is true for 30 s. The reason is
  measured, not guessed, and lands in Settings > Avatar. A3 decisions by measurement: textures are
  downscaled page-side before GPU upload (`?texmax=`, default 512 px on Android — the vendored loader
  resizes on the CPU thread), morph targets are pruned page-side before upload (see adaptive expression
  mode below), and the still portrait is captured by the page itself (one fresh render +
  canvas `drawImage`/`toDataURL` after the body settles, POSTed to `/control/snapshot` into app files) — so a
  model that loads but renders too slowly for this device still leaves a good portrait behind. Expression
  presets are ADAPTIVE (owner review, 28 Nov): the page estimates the packed morph texture ALL presets
  would leave (`estimatePackedBytes`, no mutation) and keeps every preset (happy/angry/sad/relaxed/
  surprised + visemes + blink) when it fits 48 MB (asuka: all 18 presets → 98 morphs, 5 MB) and
  otherwise falls
  back to visemes + blink + happy (Jahoda's and Mochi's all-preset textures bust the budget,
  765 MB and 55 MB). The mode and the
  measured estimate ride along in the `/control/fps` readout (`expr=`, `exprAllMB=`). The pane
  state machine is LIVE → (load timeout / renderer crash) PORTRAIT → NAME; a WebView renderer crash
  (`onRenderProcessGone`) never kills the app: the pane recreates the WebView once, then falls back.
- Device sweep (28 Nov, owner's Echo Show 5, final A3 build, persona switched per rig, one
  screenshot per rig under `scratch/android/`): **all four rigs rendered LIVE, head-to-feet, in the
  full-height dark column; no fallback, no lmkd kills, crash buffer empty, fps at the 15 idle cap on
  every rig.**

  | rig | expr mode (all-est) | kept morphs | app PSS | renderer PSS/RSS | MemAvailable |
  |---|---|---|---|---|---|
  | jahoda (60 MB) | minimal (765 MB) | 168 | 379–398 MB | 64–86 / 82–114 MB | 201–247 MB |
  | riko/Furina (35 MB) | all (0 MB)* | 0* | 171 MB | 81 / 105 MB | 308 MB |
  | asuka (11 MB) | all (8 MB) | 98 | 184–189 MB | 83 / 107 MB | 336–346 MB |
  | nicole/Mochi (19 MB) | minimal (55 MB) | 49 | 197–238 MB | 79–86 / 97–105 MB | 260–275 MB |

  *Furina's VRM0 registers **zero** expression presets (`blendShapeGroups: []`, 1050 raw unbound
  morphs) — the page drives morphs only through `expressionManager`, so nothing is bindable on ANY
  client (the desktop QA note "this persona's VRM registers no expressions at all" predates A3). Body,
  spring bones and gestures run; visemes cannot until the rig gains presets. Verified 28 Nov with a
  headless desktop capture during a `say` step (client/tools/capture_frames.py, rigs/riko.vrm):
  `mouthQA.presets=[]`, `influenceSum=0` throughout the clip — there is no raw-morph-name fallback
  anywhere in the page (grep: no あ/い/う/え/お or A/I/U/E/O name mapping), so no Android pruning
  can rescue her; re-saving the VRM with presets is an owner call. Re-verified AFTER the
  `setVowelTarget` fix: same capture shows Furina `influenceSum=0.000` on every sampled frame of
  the say window while the Jahoda control (16 presets) runs `influenceSum` 0 → 24.0 — the desktop
  cannot move her mouth either; nothing to mirror on Android this round.
  Adaptive mode behaved correctly on all rigs. `side=right` measured (pane `[653,0][960,324]`, she
  renders there), then set back to left; sweep ended with Jahoda active on the home page.

### Photo frame page (A4)

> **Status 2026-11-28: done on branch `android/a4`.** Ported under
> `pages/frame/**` (page + Local/SAF, Nextcloud public-share WebDAV and
> jcifs-ng SMB sources, `DiskCache`, night window, `FrameController`
> idle-screen/blank hooks A5 drives) + a "Photo frame" Settings section
> (`FrameFragment`; passwords in `SecureStore` only). "Show full screen"
> row on the page is A5's entry point. Verified on the Show: 21-photo SAF
> folder cycling at 3 s through 2+ full passes with the avatar live — app
> PSS 338–345 MB flat (avatar-only baseline ~330), MemAvailable ~157–172 MB
> steady, `lowMemory=false`, `rendererDeaths=0`, no lmkd kill, no A3
> MemoryRule fallback (RGB_565 + inSampleSize + current/next-only budget).
> Item 0 (avatar column reaching the chip row) is in the same branch.
> **SMB follow-up (branch `android/a5`):** fetch+cache+decode moved fully
> into `Dispatchers.IO` (the jcifs socket read on Main was the reported
> black screen), `Riko.frame` logs, failure status after 3 consecutive
> misses with backoff, and source rebuild on any config change (password
> epoch counter). Device-verified against the owner's SMB share: 123 photos
> listed, load/decode on the IO thread, crossfading, zero failures.

Port of PhotoFrame (local folder via SAF, Nextcloud public share via WebDAV, SMB via jcifs-ng, recursive
to 8 levels, EXIF orientation, crossfade, interval, shuffle, the three scaling modes, rotation-aware,
512 MB offline cache, periodic rescan, night blanking). It becomes `pages/frame/**` + a "Photo frame"
Settings section. It is a normal page AND the idle screen (below). PhotoFrame's own activity/service/
boot receiver are not ported (the kiosk shell owns those).

### Presence (A5)

> **Status 2026-11-28: done on branch `android/a5`.** Pure `PresenceState`
> (injected clock, effect lists) + `MotionDetector`/`PresenceAnalyzer`
> (downsampled Y-plane, ≤4 fps, scalar verdicts only — privacy surface
> asserted by reflection test) + `PresenceManager` (thread-free shell;
> `CameraPort` seam with a fake that fails on any foreign open/close) +
> `Camera2Presence`. **Deviation: plain Camera2 instead of CameraX** — the
> one-YUV-stream use case needs none of the lifecycle graph, CameraX would
> add ~2 MB APK, and Camera2 hands over the raw Y plane directly. Night
> decision: presence **reuses the photo frame's `frame_night_*` window** —
> one shared window, never two that can disagree; the Settings row says so
> (the shared window is gated by the frame's night-hours switch, default
> hours 23–07 but off until enabled — the away path was device-verified at
> 23:30, the night overlay by unit tests only).
> Shutter closed (Show slider / dark flat stream) is detected as a sticky
> covered verdict → one-time "Camera covered" chip + touch/voice-only
> presence (dark frames never counted as permanent absence; a continuing
> dark stream re-triggers nothing). Device (Show, real HAL): 320×240
> streams continuously (an `acquireLatestImage`-style drain stalled
> delivery after ~3 frames on this HAL — the canonical oldest-first drain
> is the fix), delivery clamped to the lowest advertised fps range,
> analyzer thread 2.5–4.7 % of one core
> (≤5 % target), app PSS ~146 MB + 30 MB swap, MemAvailable ~255 MB, no
> crash/lmkd across 7+ min incl. two settings open/close camera
> release-reopen cycles; away (1-min test setting) → frame full screen,
> touch wake → dashboard with no hub greeting (cooldown respected,
> last-greeting persisted in prefs). 237 unit tests green.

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
- **T2 landed (2026-12-01, Echo Show device test):** the app registers `tidal_play_local` (only while
  `com.aspiro.tidal` is installed) plus registration `prefs.music_default` (Settings > Music, default
  TIDAL when installed; the hub renders it as one VOLATILE prompt line — prewarm prefix untouched), and
  long-polls the client-tool requests channel. Hand-off: VIEW intent with `setPackage(com.aspiro.tidal)`
  — on 2.220.1 both `https://tidal.com/browse/<kind>/<id>` and the sharing form resolve to TIDAL's
  LoginFragmentActivity (forwards to MainActivity logged in); a track id opened its ALBUM page and did
  NOT auto-play. Playback start after hand-off: the granted MediaWatch listener's `MediaController
  .transportControls.play()` and the `AudioManager.dispatchMediaKeyEvent` route BOTH work once the app
  has a loaded item (verified PAUSED→PLAYING via a dispatched media-play key) — but from the opened-but-
  idle state (PlaybackState NONE) neither key nor `play()` starts anything; `MEDIA_PLAY_FROM_SEARCH`
  (which TIDAL also declares) starts the queue and verified PLAYING. `tidal_play_local` therefore reports
  the honest `{line, link}`: "Playing …" only after PLAYING is verified on the session, else "Opened …
  could not confirm", and always brings KioskActivity back to the front (Show stays on Riko; playback
  rides the session, verified STOP key → state NONE with Riko in front).
- **T2 mic revive (reviewer must-fix):** Android 11's while-in-use rule froze the backgrounded mic stream
  during a TIDAL hand-off (`vad alive peak=-120 dBFS`, "mic muted" chip, no recovery on return). Fix:
  `listen/MicRevive` gates one in-place `AlwaysListenController.reopenStream()` per return-to-foreground
  and per digital-silence episode while resumed (≥10 s apart); the chip clears only when real samples
  return through the new stream. Device: `[mic] stream reopened` + `revive requested (resume after
  background)` in the diag log, `vad alive` peaks back at −59…−68 dBFS with no app restart. A
  microphone-type foreground service (kept the stream alive while TIDAL was in front at all) is NOT
  implemented — first notification + new permission in the app, left as a follow-up.
- **Desktop round T3 (owner request 2026-11-28): TIDAL Hi-Fi as the PC's TIDAL player.** The owner runs
  TIDAL Hi-Fi (Mastermindzh/tidal-hifi, Electron wrapper of TIDAL's web player; AUR `tidal-hifi-bin`
  9.0.1; launcher `tidal-hifi.desktop`) with its local API on (`api: true`, `127.0.0.1:47836`, config in
  `~/.config/tidal-hifi/config.json`) and MPRIS on. API 9.0.0+ has `POST /player/play/{type}/{id}`
  (type ∈ track|album|playlist; numeric ids, playlist UUIDs; 200 text/plain OK, 400 text/plain on a bad
  type) plus play/pause/playpause/next/previous/volume (PUT, 0.0–1.0)/seek, `GET /current` (title,
  artists, album, status, duration, durationInSeconds, playingFrom, …), `GET /health`. 7.x/8.x lack
  play-by-id. Spec: its `src/features/api/swagger.json` at tag 9.0.1.
  - The desktop registers the SAME client tool `tidal_play_local` (docs/API.md contract) when TIDAL Hi-Fi
    is installed (the desktop id exists), with `permission_default: "always"`: if the API doesn't answer
    `/health`, launch the installed desktop entry (gtk-launch / the sanitized Exec, never a shell string)
    and wait up to ~15 s for `/health`; then `POST /player/play/<kind>/<id>`; `kind: "artist"` → a plain
    result "TIDAL Hi-Fi can't play an artist directly" plus the link. Results verify the effect (read
    `/current` after ~2 s: status playing + the title) and say it in one plain line.
  - Now-playing / ducking: TIDAL Hi-Fi publishes its own MPRIS, so the owner's bar already shows it. Her
    voice ducks it like any local active player (check that the desktop's MPRIS duck includes it, and
    use the API's `PUT /player/volume` if its MPRIS Volume is read-only), restoring the exact volume.
  - **Which device plays (hub change):** when several clients registered `tidal_play_local`, `tidal_play`
    targets an explicitly named device ("on my PC" / "on the Show"), else the client the turn came from
    (the chat request's client/source), else the most recently active client, else the first (named
    device first since round MA1b). The result names the device that played.
  - Tests only against a fake TIDAL Hi-Fi HTTP server built from the 9.0.1 swagger + source (never the real
    app, never a launched GUI); the reviewer does one read-only real check (`/health`, `/current`) with the
    owner's TIDAL Hi-Fi running.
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

#### Music Assistant player (MA2 + MA2b, docs/MUSIC_ASSISTANT.md)

**The TIDAL-app hand-off (T2) was removed from the Android app in MA2.** TIDAL now plays on the Show
through Music Assistant into an in-app Sendspin player. The generic MediaWatch/IdlePlayerReaper layer
stays, for Spotify and other apps.

- `music/SendspinPlayer.kt` runs the vendored SendSpinDroid engine (`android/third_party/sendspin/`)
  in the kiosk process. Settings → Music → "Music Assistant player" (default on) starts it from
  KioskSession. It listens on :8928 and advertises `_sendspin._tcp` as "Riko Show" (editable; never
  the persona name). The optional "Music Assistant server" URL switches it to dialling that URL only.
  MA2b: with the URL blank the Show also browses `_sendspin-server._tcp` (`music/ServerBrowser.kt`) and, when
  nothing has dialled in by ~10 s (or after any drop, backoff 5→60 s), withdraws the advert and dials the found
  server itself — policy in `music/ServerLink.kt` (pure Kotlin, unit-tested; advert/inbound and dialled are
  mutually exclusive, first connection up wins).
- It requests no audio focus, so her clips never pause it. `LocalDuck` drops its gain to 0.2 while
  any clip plays and restores it on ended/error/stopped and on a persona switch. Device volume is
  never touched: MA's player volume maps to the AudioTrack gain (squared).
- Registration carries `music_player: {"kind":"sendspin","name":…}`. Dashboard: no new tile. Pin
  MA's `media_player.riko_show` as an HA media tile (existing dashboard pinning).
- Logs: `Riko.music` on state changes and errors only (connected/disconnected, stream start, duck
  on/off). The library's DEBUG/VERBOSE lines (every protocol message and time-sync burst) are dropped
  by the vendored logging shim.
- **Device check 2026-12-02 (Echo Show 5, LineageOS 18.1, debug APK 44.6 MB, was 41.9 MB):**
  - **Connection:** no crash (`logcat -b crash` empty). The owner's MA connected about 1 s after
    launch and auto-approved the guest player. Dial-mode fallback also connected to the real MA; the
    setting was restored to blank afterwards.
  - **Idle PSS, fresh start, live avatar, player connected:** TOTAL PSS 344–349 MB. The main-branch
    APK at the same point measured 350–352 MB; Graphics varies by ±20 MB between launches. Non-graphics
    cost of the player is about +16 MB (Java +1.6, Native +6, Code +8).
  - **Idle CPU:** `top` 45–70 % of one core, against 36–63 % for main (avatar + mic dominate).
  - **Playing** (a 48 kHz FLAC stream of digital silence from a local `sendspin serve` test server, to
    exercise the decode path without sound in the house): PSS 360–366 MB and process CPU 52–97 %.
    Threads: `SendSpinAudio` ~3 %; `media.swcodec` 1–3 % (silence is cheap to decode; real music will
    cost more there).
  - **System:** MemAvailable 130–156 MB, no lmkd kills in `logcat -b events`.
  - **Not measured:** audible MA playback (MA's API needs a token), FLAC-vs-Opus CPU on real music, and
    the 5-minute playing soak. The reviewer drives these through HA.

**MA2b device check 2026-12-02** (same device/APK line): force-stop + start 21:43 UTC, owner's MA live, no
`sendspin serve` anywhere. Log: `21:43:06 browsing _sendspin-server._tcp.` → `21:43:07 found server 'Music
Assistant (…)' at :8927/sendspin` → `21:43:09 Advertising Riko Show (_sendspin._tcp.) on port 8928` →
`21:43:16 dialling Music Assistant (…)` → Noise handshake → `server/hello: name=Music Assistant (…)` →
`server/activate accepted … roles=[player@v1, controller@v1, metadata@v1]` → `Admission state: READY`.
An mDNS browse from the LAN then finds no `_sendspin._tcp` Riko advert (withdrawn while dialling, per spec);
same connection 3 min later, no retries; `logcat -b crash` empty; TOTAL PSS 338 MB idle. "Riko Show"
available in HA + audible playback: the reviewer's checks.

### MEM1: the 12:55Z low-memory kill (owner incident 2026-12-01)

> `12:55:03` a TV-voice false fire scored 0.54 on the nicole head while Jahoda was active. The old
> `onWakeAddressed` switched persona **before** the A7g ASR-name verdict could reject it (it rejected
> at `12:55:04.848`, "name not in transcript") — the switch paid an avatar reload + listen-controller
> rebuild (fresh ORT sessions; the old controller's were never released — the killed process carried
> two generations) + a prewarm round-trip. `12:55:08.314` lmkd killed idle TIDAL (oom_adj 200, swap
> 39% and thrashing), `12:55:09.561` it killed **Riko itself** (oom_adj 0, TOP — "min watermark is
> breached even after kill"), and `12:55:10.633` restarted the next task in the stack: **TIDAL's
> portrait phone UI took the Show**. TIDAL sat there not playing (PlaybackState NONE) with its
> MusicService foreground notification holding ~135 MB PSS after its restart; Riko normally runs
> ~340–400 MB total PSS, camerahalserver ~110 MB, device 1 GB RAM.

Four fixes, all on `android/mem1`:

- **Wake side effects only after verification.** `onWakeAddressed` now only records fired
  persona+score (zero allocation). Persona switch moved into `runWakeTurn` **after**
  `NameGate.wakeNameMatches` accepts the transcript; rejected fires produce only the diag line —
  no chips, no `POST /api/active`, no avatar reload, no controller rebuild, no prewarm of another
  persona (`prewarm("wake")` warms the *current* persona). Tests: `WakeSideEffectTest` (replays the
  incident against MockWebServer), `MemTeardownTest`.
- **Native teardown.** `FrameScorer`/`WakeFeed` gained `close()`; `AlwaysListenController.stop()`
  (terminal) closes the wake front-end + VAD scorer exactly once, releasing their ONNX Runtime
  sessions (the shared `OrtEnvironment` singleton stays open). Previously every controller rebuild
  leaked a full model set.
- **Idle music apps get closed** (Settings > Music "Close idle music apps", default ON):
  `music.IdlePlayerReaper` + `music.MemWatch`, fed by a 15 s MediaWatch watchdog over all media
  sessions: a package Riko saw sitting NOT playing for 10 min while Riko is in front, or any
  not-playing one the moment `onTrimMemory(RUNNING_LOW/CRITICAL)` fires, is evicted with
  `ActivityManager.killBackgroundProcesses(pkg)` (`KILL_BACKGROUND_PROCESSES`, normal permission) —
  log `[mem] stopped idle <pkg> (idle Xm)`. A fresh per-package PLAYING recheck right before the
  kill means a playing app is never touched; a PLAYING sighting re-arms the timer.
- **The screen comes back to Riko.** `kiosk.KioskRecovery` raises the kiosk from three triggers, all
  behind Settings > Kiosk "Return to Riko after a system kill" (default ON): (a) MediaWatch
  `onListenerConnected` — measured: the system restarts the process for the listener rebind ~20 s
  after a kill (`am_proc_start … for service MediaWatch`), so Riko is alive again without any
  permission; (b) a RUNTIME `ACTION_USER_PRESENT` receiver inside MediaWatch — measured: the MANIFEST
  variant is never delivered while the app is in background on this ROM (`BroadcastQueue: Background
  execution not allowed`), runtime registrations are exempt from that ban; (c) the 15 s reclaim check
  (`kiosk.KioskReclaimPolicy`: a seen session, Riko not in front, no hand-off within 45 s, silence
  ≥ 30 s or playback never seen, ≤ 1 attempt/min). **Measured on the Show without the overlay: every
  app-initiated start — the direct `KioskActivity` start AND the HOME intent (Riko is the default
  launcher; the HOME *button* is exempt only because system_server itself resumes home) — is dropped:
  `Background activity start [callingUidProcState: BOUND_FOREGROUND_SERVICE; isBgStartWhitelisted:
  false]`. So on this ROM "Display over other apps" IS the requirement for the screen part (the
  process restart and the mic recovery need nothing). The code gates the timer-driven attempt on
  `Settings.canDrawOverlays()`; with the grant every trigger works, including raising the kiosk over
  a silent TIDAL. The Settings > Kiosk row shows the status and opens the system screen — the owner
  grants it there himself, Riko never does. `SYSTEM_ALERT_WINDOW` is only declared so that toggle
  exists.
- TIDAL's own portrait phone layout: nothing Riko can do (UI2 keeps *Riko* landscape); recovery just
  gets the kiosk back over it.

Debug-only PSS seam (debug builds, `src/debug`): `adb shell am broadcast -n
dev.riko.companion/dev.riko.companion.debug.DebugWakeReceiver -e persona <id> [-e transcript "..."]`
injects a fire (+ the A7g transcript) so PSS can be sampled around the wake/turn path without
playing audio.

### Later rounds

- A7 openWakeWord (above). A8 embedded Tailscale (BACKLOG Planned 1, needs the owner's tailnet answers)
  and phone ↔ PC hand-off (BACKLOG Planned 10).

## Round DIM1: dim the screen after 10 minutes without interaction (owner 2026-12-04)

Owner report: the Show's screen stays at full brightness forever when nobody uses it. On the owner's
device the camera presence is OFF (`presence_camera_on=false`), so the A5 away/idle-screen path never
runs, and `keep_screen_on` + STAY_ON hold the backlight at the system level (102/255, manual mode).

Rules:
- **Inactivity = no touch and no voice command for `dim_after_minutes` (default 10).** It is a
  separate, camera-independent timer (pure Kotlin state machine with an injected clock, e.g.
  `kiosk/ScreenDimmer.kt`), not the presence state machine; presence keeps working as before.
- **Music does NOT keep the screen bright.** Playing music (in-app Sendspin, MediaWatch players,
  Spotify) never resets or pauses the timer. Her replies don't reset it either, except as part of an
  interaction the owner started (the command itself already woke the screen).
- **Dimmed = window brightness override to a low level** (`WindowManager.LayoutParams.screenBrightness`,
  default 3 % of full, checked on the Show: visible but dim, not black). Nothing else changes: pages,
  avatar, ticker, music and listening keep running, no overlay.
- **Wake:** any touch (ACTION_DOWN) restores `BRIGHTNESS_OVERRIDE_NONE` at once; the touch that wakes a
  dimmed screen is CONSUMED (it must not press a tile or the avatar). A voice command also wakes:
  wake-word fire, push-to-talk/hold-to-talk start, a VAD speech segment submitted, and a timer turn
  that she voices (`origin: "timer"`), so the owner sees what rings. Each of these restarts the timer.
- **Night blank wins:** while the A4/A5 night blank holds `screenBrightness = 0`, the dimmer never
  overrides it; when the blank ends the dimmer's own state is re-applied. One owner of the window
  brightness attribute (a single apply function combining blank + dim), never two writers.
- **Settings > Kiosk:** "Dim screen after" (Off, 1, 2, 5, 10, 15, 30 min; default 10) and "Dim
  brightness" (1-30 %, default 3 %); summaries show the stored value; applied without a restart.
- Live readout: one logcat line under tag `Riko.dim` per change (`dim on after 600 s idle`,
  `dim off: touch|wake|ptt|vad|timer`).

## Round DB3: headlines ticker frozen after opening and closing Settings (owner 2026-12-04)

Owner report: after opening Settings on the Show and closing it again, the dashboard's headlines
ticker stops moving. Settings on top = KioskActivity `onStop` -> `updateDashboardVisibility()` ->
the `DashboardPage` loop calls `strip.setRunning(false)` (marquee cancelled); on return `onStart` ->
`refreshPagesIfNeeded()` (may rebuild the pager) + the loop's `setRunning(true)` -> `restartMarquee()`,
which bails out when the lane/ticker width is 0 and relies on a layout listener that only retries on
a WIDTH CHANGE. Leads, unproven: a restart while widths are 0/unchanged, a rebuilt page whose strip
never gets `running=true`, or an animator started while stopped. Reproduce in a failing test first.

Rule: after ANY stop/start of the activity (Settings, another app, screen off/on) and any pager
rebuild, a visible dashboard in HEADLINES mode has a running marquee whose offset advances.

## Round DIM1/DB3 ownership (parallel pair)

| Child | Owns | Must not touch |
|---|---|---|
| DIM1 | new `kiosk/ScreenDimmer.kt` (+ tests), `KioskActivity.kt` except the bodies of `refreshPagesIfNeeded()`/`updateDashboardVisibility()`, `settings/KioskAboutFragments.kt`, `res/xml/preferences_kiosk.xml`, `res/values/strings.xml` (append only), `core/AppSettings.kt` (append only), `app/build.gradle.kts` (version bump) | `pages/dashboard/**` |
| DB3 | `pages/dashboard/**` (+ tests); in `KioskActivity.kt` ONLY the bodies of `refreshPagesIfNeeded()`/`updateDashboardVisibility()` if the root cause lies there | everything DIM1 owns |

## Round DIM1b: the first tap on a dimmed screen did nothing (reviewer repro 2026-12-04)

**Symptom** (owner's Echo Show, LineageOS 18.1 / API 30, the merged DIM1 debug build): after the
screen dims, the FIRST tap does not undim it — no `Riko.dim` line at all, the brightness override
stays at the dim value. A second identical tap undims at once. Reproduced 4/4 on the first dim
cycle of a process (6/6 across this round's repro rounds); later dim cycles in the same process
sometimes undim on the first tap.

**Root cause (proven on the device):** the dim itself — the `window.attributes.screenBrightness`
write — relayouts the kiosk's focused, immersive window, and this ROM's immersive-mode plumbing
re-arms a system-bar touch catcher above the app window on that relayout: `dumpsys input` shows a
full-screen `nav_input_consumer` while the bars are hidden, and on the very tap that vanished the
WM verbose log prints `nav_input_consumer dismissed.` while `NavigationBar0` flips
`visible=false→true` (screenshot: both bars flashed transiently over the dashboard). The first
ACTION_DOWN is consumed by the system for that transient bar reveal — a top-of-`dispatchTouchEvent`
probe logs nothing for it. The second tap passes: the catcher dismissed (removed) itself.
A/B with one variable (`debug.riko.immersive`): immersive OFF → the first tap after a dim reaches
the app and undims in the same millisecond; immersive ON → eaten 3/3, while a control tap made
before the dim is delivered. Platform power handling, focus churn and the IME were ruled out
(`mWakefulness=Awake`, focus stable, taps eaten with and without a pre-dim tap).

**Fix (app-side; the consumption itself is a ROM quirk):** the dim brightness override rides a
dedicated 1×1 `TYPE_APPLICATION_PANEL` window (no-focus, no-touch, `alpha = 0`, `GONE` while
undimmed) that `applyKioskBrightness` adds and updates — still the ONE writer, single apply
function, night blank included. Dim/undim becomes a display-level change that never relayouts the
focused window, so the catcher is never re-armed and the FIRST touch after a dim reaches the app,
undims, and stays consumed per contract. If the panel window cannot be added, the old main-window
write is used (logged `overlay add failed`).

- `KioskActivity`: `applyKioskBrightness` routes to `applyOverlayBrightness` (panel) with an
  `applyMainBrightness` fallback; the panel is released in `onDestroy`; test seam
  `kioskBrightness()`.
- `ScreenDimTest`: `brightness()` now reads the effective override (panel first); new test
  `the dim rides the panel window and never touches the main window` — panel carries 0.03, the
  main-window attributes never move, the first DOWN undims and is still consumed, the panel parks
  `GONE` while undimmed.
- Device: 3/3 fresh-process dim cycles — `dim on after 10 s idle` → override `0.03` in
  `dumpsys power` → first tap → `dim off: touch` + `brightness -> system` (override `NaN`).


## Round TL1: timer turn replayed every 15 s (owner 2026-12-07)

**Symptom** (owner's Echo Show kiosk, live incident): hub timer 9 ("Flight nudge", status
`fired`) spoke its reply every ~15 s, endlessly, and the owner had NO way to stop her. The
reviewer stopped it only by restarting the hub (its event ring is memory-only). Device log:
`Riko.viewer: /next -> say/clip` + the same clip every 15 s; hub log: `POST
/api/clients/<id>/register` every ~15 s.

**Root cause:** `KioskSession.connectOnce()` runs every 15 s (the re-register carries Settings
changes) and used to set `eventsLast = 0` plus cancel/restart the events/requests/heartbeat jobs
on EVERY pass. The new events loop then called `events(after=0)`, the hub returned its whole
ring backlog (docs/API.md "Events long-poll": every event with `seq > after`), and the timer's
`turn_finished` (origin `timer`) sitting in that backlog was voiced again — forever.

**Rules (Android only, `KioskSession.kt`):**
- The events cursor NEVER rewinds on a re-register. First connect of a process syncs it to the
  hub's current `last` WITHOUT replaying (a `GET /api/events?after=<huge>&wait=0` read — answers
  immediately with `{events: [], last: N}`), and the steady loop just rides `last`. A timer that
  fires while connected arrives as `seq > last` and plays exactly once.
- Hub restart: a returned `last` LOWER than our cursor means the ring restarted (`seq` is
  monotonic per hub boot only) → adopt the new `last`, skip that ring's backlog.
- The periodic re-register keeps healthy loops: each of heartbeat/events/requests restarts only
  when its job is not active (crashed / first connect / hub was unreachable) or the hub URL
  changed. The re-register itself still runs every 15 s.
- Belt and braces: a timer `turn_finished` is voiced at most ONCE per process (bounded LRU of
  turn keys — `message_id`, else `seq`, else timer id, cap 64), and one whose own `time` is
  older than ~2 minutes is never voiced (old ring leftover).
- Stop-while-speaking: while a clip plays (page clip path or the MediaPlayer fallback), a tap on
  the avatar pane STOPS the playback and the bubble and is consumed — it never starts a turn.
  With nothing playing the tap keeps its old route. The page path uses the viewer's existing
  barge-in (`ViewerServer.stopClip()` → `voice:stop` command + `/done "stopped"`, so busy/bubble
  release on the normal terminal); the fallback goes through `VoicePlayer.stop()`. Per DIM1 the
  touch that WAKES a dimmed screen stays consumed — on a dim screen the first tap wakes, the
  next tap stops.

- `KioskActivity`: `dispatchTouchEvent` routes an ACTION_DOWN inside the visible avatar pane to
  `stopSpeakingOnAvatarTap` (after the blank/idle/dim wake rules); `clearBubbleNow()` hides the
  strip bubble at once. `KioskSession`: `isSpeaking()` / `stopSpeaking()`, page-clip window
  tracked around `AvatarPane.speak`. `AvatarPane.stopClip()` / `isClipPlaying()` over the new
  `ViewerServer.clipInFlight()`. `VoicePlayer.isSpeaking` also covers the preparing window
  (clip started, MediaPlayer not yet started).
- Tests: `KioskTimerReplayTest` (real KioskSession vs scripted MockWebServer hub: re-registers
  never rewind the cursor and voice an old ring turn 0×; a turn published after connect is voiced
  once across re-registers AND when the hub re-delivers its page; a >2-min-old turn is never
  voiced; hub restart resyncs without replay; a re-register keeps the SAME jobs);
  `KioskAvatarTapStopTest` (real KioskActivity: tap on the pane while she speaks cuts clip +
  bubble and starts no turn; idle tap keeps the old route; a tap off her column does not cut).
- Device (the Show, 2026-12-07): after install + restart, boot log shows
  `[events] cursor synced to hub last=N (no replay)`; a steady 60 s window: zero `say/clip`
  while the hub log keeps one `POST /api/clients/<id>/register` every 15 s. Test timers
  ("tl1 test", 20 s): `[events] timer turn seq=… played` exactly ONCE per timer, no re-voice
  for the rest of the observation windows. Stop tap: with the screen Awake, ONE `input tap` at
  the pane centre mid-clip → `clip via page: stopped` within ~2 s (page barge-in +
  `/done "stopped"`), no `POST /api/chat` from the device, no re-voice; timers left fired,
  none pending, crash log empty, app foreground on dashboard 1.


## Rounds

| Round | Scope | Status |
|---|---|---|
| A1 | Project, kiosk shell + pager with page registry, Settings (Connection, Persona, Voice: push-to-talk only working, Avatar side, Kiosk/lockdown, PIN), hub client + registration + events + greeting, chat bubble, push-to-talk → ASR → chat → her voice | done, on the device |
| W1 | Hub dashboard proxy for Home Assistant (below) | done, deployed to eve 2026-11-27 (live status: configured + reachable) |
| A2 | Always listen (Silero VAD) + wake-word mode phase 1 (name gate port) + mic-muted detection | done, merged 2026-11-28 (device soak: mic thread 14% of a core, no crash) |
| A3 | Avatar pane (WebView, shared client page, low-memory mode, lip-sync, body registration) | done, merged 2026-11-28 (Furina has no mouth presets in her VRM) |
| A4 | Photo frame page (PhotoFrame port) | done 2026-11-28 on branch `android/a4` (page + local/WebDAV/SMB sources, cache, night blanking, Settings section; device-verified on the Show, PSS flat ~340 MB with avatar + frame cycling) |
| A5 | Presence (camera) + idle/night/greet state machine | done 2026-11-28 on branch `android/a5` (pure state machine + Y-plane frame-diff analyzer ≤4 fps on plain Camera2 — no CameraX; away→frame idle screen, greet cooldown, shutter chip; device-verified on the Show, analyzer 2.5–4.7 % of one core) |
| A6 | Dashboard widgets: clock, timers, Spotify (hub) + local media sessions (any player on the Show), Home Assistant tiles (W1), audio-focus ducking | done 2026-11-29 on branch `android/a6` (swipeable dashboard pages, 1–3, Settings picks tile page + refresh 5–600 s; now playing prefers the local MediaWatch session over the hub Spotify snapshot with controls routed per layer; HA tiles via the W1 pinned proxy with pin-hint and offline wording; her clips duck via `AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK`; owner still needs the one-time listener grant in Settings > Dashboard; device-verified on the Show — pages swipe/scroll, clock ticks, pin hint shown, PSS ~378 MB with avatar + presence, no lmkd hits) |
| T1 | Hub: TIDAL credentials, login, search + play tools | done, deployed to eve 2026-11-28, live search verified (creds in eve's hub .env; owner: register redirect `http://127.0.0.1:8912/callback`) |
| T2 | Android: play TIDAL ids on the Show (TIDAL app hand-off, Player SDK only if needed) | planned |
| MEM1 | Android: memory round after the 12:55Z lmkd kill (wake side effects only after A7g verify, ORT teardown, idle music-app eviction, kiosk recovery — see "MEM1" section) | done 2026-12-01 on branch `android/mem1` (device: rejected fire PSS flat 201 MB vs the old fire→avatar-reload spike; `stopped idle com.aspiro.tidal` kill via `killBackgroundProcesses` verified, TIDAL 135→51 MB and oom_adj 200→700; recovery: process restart via MediaWatch rebind works permission-free, app-initiated activity start needs "Display over other apps" on this ROM — gated on `canDrawOverlays()`, owner decides in Settings > Kiosk) |
| T3 | Desktop: TIDAL Hi-Fi as the PC player (`tidal_play_local`), MPRIS duck, hub picks the asking device | done, merged + hub deployed 2026-11-28 (real TIDAL Hi-Fi check pending) |
| A7 | On-device openWakeWord "hey <name>" (A7a Android runtime, A7b training on eve + hub route) | done 2026-11-29 on branch `hub/a7b` (heads trained on eve run #3; jahoda@0.52 FA 0.18/h recall 0.70 aug/0.98 clean, nicole@0.30 FA 0.35/h 0.90/1.00, riko@0.40 FA 0.44/h 0.85/0.98 shipped with per-head thresholds in the persona JSON; asuka's head scores her bare own name 0.87 > every allowed threshold → she keeps the text gate; hub deployed to eve, heads uploaded + sha/ETag verified; device: app downloads the 3 heads, Settings shows on-device gate per persona, push-to-talk restored. **CPU miss: mic thread 74.5% of one core with the front end + 3 heads** (target was 14+10%; pipeline avg 56 ms of the 80 ms chunk budget, 3/123 chunks late, no drops, no ASR traffic while silent, PSS 329 MB, no lmkd). **A7c fixes it (2026-11-29):** VAD-gated front end (arm 0.2 / 1.5 s hang / 1.31 s ring catch-up) + scoring on a dedicated `riko-oww` worker; measured mic thread 14.8% + worker 0.05% in a quiet room (4 heads incl. asuka@0.50 now shipped), gated-vs-ungated parity |Δ|=0.0000, quantized front-end variants rejected on parity |**CPU target met** |
| A8 | Embedded Tailscale, phone ↔ PC hand-off | planned (needs owner answers) |
| A7d | On-device rolling event log (`files/diag/riko-events.log`) + wake-path audit: late-fire replay, thinking/didn't-catch/still-thinking feedback, page status mirror, PTT-tap latch fix, busy watchdog | done 2026-11-30 on branch `android/a7d` (see *Voice input* A7d bullets incl. the device check) |
| A7e | Wake-window diag: per-window max head score vs threshold for EVERY gated window + opt-in local-only wake-clip WAV store (`files/diag/wake/`, ring 20, default OFF) | done 2026-11-30 on branch `android/a7e` (see *Voice input* A7e bullets incl. the device check) |
| A7f | Wake fixes: post-"yes?" listen window survives the echo tail; single-frame patience default; `fire suppressed:` diag lines (patience/refractory/warm-up/hold/busy) | done 2026-11-30 on branch `android/a7f` (see *Voice input* A7f bullets incl. the device check) |
| MA2 | Music Assistant (Sendspin) player in the app, local duck, `music_player` registration; TIDAL-app hand-off removed; toolchain AGP 8.13.1 / Kotlin 2.2.21 / compileSdk 36 (docs/MUSIC_ASSISTANT.md) | on the Show 2026-12-02, branch `ma2-android`: MA discovers + connects "Riko Show"; MA-driven playback pending the reviewer (see *Music Assistant player (MA2)*) |
| MA2b | Show self-heals its server link: browse `_sendspin-server._tcp`, grace 10 s then client-initiated dial, backoff 5→60 s, `another_server` recovery, one connection at a time (`music/ServerLink.kt`) | on the Show 2026-12-02, branch `ma2b-android`: dialled the owner's MA 11 s after launch, advert withdrawn, crash-free (see *Music Assistant player (MA2 + MA2b)*) |
| MA2c | Dashboard now-playing tile shows the in-app Music Assistant (Sendspin) player: title/artist/album, play state, tile-sized cover (artwork role claimed in low-memory mode), controller-role buttons, instant re-render on track change; source order in-app > local > hub (playing, then paused) | on the Show 2026-12-03, branch `ma2c-android`: tile matched MA's track with its cover after a restart and followed the next track, crash-free, PSS 357 MB; buttons unit-tested only (owner was listening) |
| MA2d | Now-playing cover follows the track, not the stream: kept across pause/resume (MA ends the player stream and sends state `stopped` on pause, never re-sends art on resume), artwork-cleared and brief reconnects; dropped on a track change without new art (5 s grace), stop with no track, or player stop/disable | on the Show 2026-12-03, branch `ma2d-android`: pause 3 s + resume from the tile kept the cover in both screenshots, crash-free, PSS 341 MB |
| MA3 | Playlists page after the dashboard (MA favourite playlists as a cover grid, persisted shuffle switch, loading/empty/error states, 5 min refresh while visible) + now-playing tile output button (popup of MA players with a tick, transfer via hub) + tile follows an MA queue on another player with hub control | on the Show 2026-12-03, branch `ma3-android`: Playlists page showed the 7 real favourites with covers, output popup listed the 4 MA players with a tick on Riko Show (opened and dismissed, no transfer), crash-free, PSS 338 MB; gate 563 tests green (test JVM heap 1536m + forkEvery 8). Not done on device: playlist tap (owner's queue) and transfer. Follow-up fixed 2026-12-03: quick swipes skipped Playlists because the content row's default `baselineAligned` measured the pager UNSPECIFIED, which laid out every page at wrap size and kept the Playlists grid in a relayout loop (now `baselineAligned="false"`; 20 quick device swipes moved at most one page each, output button 3/3 taps opened the popup without a page change). Playlists cells are sized for whole rows: 7 favourites = 2 complete rows on the Show. Gate 569 tests green, PSS 352 MB |
| MA6b | Show avatar dances while its own MA player plays (`music/ShowDance.kt` → page `dance:state`, Settings > Music dance switch + BPM 112 clamped 70–160, live `GET /dance-state`); Spotify playback choice removed (`music_default` always Music Assistant, stored `spotify` migrated) | on the Show 2026-12-03, branch `ma6b`: dance followed real MA play/stop; same-process A/B: fps 14–15 both, PSS Δ −1 MB, renderer CPU +20 points of one core; no lmkd kills (numbers in docs/MUSIC_ASSISTANT.md MA6b) |
| DB1 | Dashboard info strip replaces the Timers tile (full width of row 1, fixed 76 dp): timer chips (ringing highlighted, tap = hub cancel), synced lyrics for the in-app/MA track, headlines marquee, "No timers" + feeds hint; layouts with `timers=` migrate (docs/DASHBOARD.md) | on the Show 2026-12-03, branch `db1`, hub NOT redeployed: "No timers" state captured, crash-free, device rects (uiautomator, pane 32 %): Clock 322–627, Now playing 639–945, strip 322–945 × 233–325, gear top 340, mic 833–950 × 353–470 — edges equal, all disjoint; debug ticker A/B fps 15/15, PSS ±3 MB, RenderThread +12 pts of a core. Lyrics/headlines live check pending the hub deploy |
| DB2 | Strip fix + now-playing progress bar (docs/DASHBOARD.md "Round DB2"): lyrics only while the source plays (pause holds ≤ 5 min; own MA player idle / disconnect / moved away = headlines at once), headlines re-asked every 60 s while unconfigured/empty; thin 3 dp accent bar under the transport row (in-app anchor or MA players position, 1 s tick, hidden without a duration) | branch `db2`; on the Show 2026-12-04 (player idle = the bug state): crash-free, live headlines ticker replaced the stuck lyric, debug progress fake drew the bar unclipped, TOTAL PSS 351 MB |
| HOME1 | Home page removed: dashboard 1 is page 1 (start/wake/rebuild page); clock tile drops its "Clock" heading, shows the date with the year and a `● hub: online · <persona>` status line (listeners removed on detach), and owns the 1.5 s long-press → Settings (docs/DASHBOARD.md "Round HOME1") | branch `home1`; on the Show 2026-12-04 (own MA player idle, so install was safe): crash log empty, app starts on dashboard 1 (5 dots), uiautomator: clock tile 322–627 × 15–221 (row 1 unchanged), no heading, time / "Friday, 4 December 2026" / "● hub: online · Jahoda" single lines unclipped; one swipe pass = dashboard 1 → dashboard 2 (HA) → Playlists → Photo frame → More, no Home page; long-press → Settings unit-tested only (PIN screen); TOTAL PSS 343 MB |
| DIM1 | Dim after `dim_after_minutes` (default 10) without touch/voice, music doesn't count; touch (consumed) or voice wakes; Settings > Kiosk rows (section above) | done 2026-12-05 (merged, device-verified) |
| DB3 | Headlines ticker frozen after Settings open/close (section above) | done 2026-12-05 (merged, device-verified) |
| DIM1b | First tap on a dimmed screen eaten by the Show ROM's immersive touch catcher; dim override moved to a dedicated 1×1 panel window (section above) | fixed 2026-12-05 on branch `android/dim1b` (device: 3/3 first taps undim) |
| TL1 | Timer turn replayed every 15 s (owner 2026-12-07): events cursor never rewinds on the periodic re-register, hub-restart resync, healthy loops kept, once-per-process timer-turn memory + 2-min age rule, tap the avatar while she speaks = stop (section above) | done 2026-12-07 on branch `android/tl1` (device: 60 s clean — 0 `say/clip`; one 20 s test timer voiced exactly once; re-registers every 15 s kept; one mid-clip pane tap cut her: `clip via page: stopped`) |

### Round A1 scope (basic functionality)

1. Gradle project as in *Architecture*; `android/README.md` (build, install on the Show, home app,
   device owner, logcat tag `Riko`).
2. `KioskActivity` + kiosk mechanics (*Kiosk / lock screen*), device-owner lockdown toggle, PIN.
3. `PageRegistry` with two pages: **Home** (big clock + date, the persona's name, the hub connection
   state; removed in HOME1 — its status line and long-press live in the dashboard clock tile) and a
   **placeholder** page proving swiping works ("More pages coming"). Page dots.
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
- No real LAN address, private domain, home path or username in tracked files (the reviewer greps the
  diff for the owner's LAN prefix, domain and home path before every merge and push).
- One heavy job at a time on the PC: a Gradle build counts as one; never during the reviewer's full
  pytest run.
