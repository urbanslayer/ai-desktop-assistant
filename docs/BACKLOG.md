# Backlog

## In progress (2026-12-02)

- **Web chat with sessions (docs/WEBCHAT.md, rounds WC1–WC3):** Open WebUI-style chat page on its own
  port (8005), per-chat context, per-persona Main chat for desktop + Show, shared memory, temporary
  chats, streaming, speak button, titles/search, edit/regenerate, attachments, Markdown export.
  WC1+WC2+WC3 merged; **deploy pending** (see WEBCHAT.md status line).
  Polish backlog (not blocking): search may list the same chat twice (title hit + message hits) —
  dedupe per chat if the owner finds it noisy; the config page's Chat link needs
  `RIKO_CHAT_PUBLIC_PORT` in eve's `riko-hub/.env` if the host chat port is ever moved off 8005.
- **Voice cut-off recovery (docs/VOICE_STREAM.md VS3) — done, deployed 2026-12-11:** Breeze can
  end a clip early (reply 1123 stopped halfway with the `thinking` hint). The hub detects a short
  clip, confirms with ASR, and appends the unspoken remainder (no emotion hint) to the same stream;
  verified live on reply 1123 (13.1 s cut -> 23.8 s complete).

Agreed with the owner on 2026-11-04. The order is the suggested order; the owner decides what goes next.

## Done (2026-11-04)

- Walking strip (`desktop.roam: strip`), long-term memory, head-only gaze fix, always-listen mode,
  extension link-tab probe (0.1.1 signed), Home Assistant control via HA's MCP Server
  (`RIKO_HA_URL`/`RIKO_HA_TOKEN` on eve; this replaced the old "HA uses Riko's ASR via
  wyoming_openai" idea, which the owner chose not to pursue).

## Done (2026-11-09)

- **"Only when I say her name" — the always-listen name gate** (was Planned 5; owner request: "when
  Furina is set to always listen, can she only respond if I say her name?"). Tray checkbox under
  *Always listen* / `riko-ctl listen name-gate on|off`, off by default and remembered across starts.
  Matches the **active persona's** hub name + keywords plus `listen.name_aliases` on the final
  transcript (after the Farina→Furina corrections), case/punctuation-insensitive, whole-word, fuzzy,
  name anywhere, `hey <name>` included — never one hard-coded name. `listen.name_gate_any_persona`
  (default on): addressing a DIFFERENT persona by name switches to her through the hub's own
  `/api/active` path first, then sends the sentence. Follow-up window (`listen.follow_up_seconds`,
  12 s) keeps nameless follow-ups flowing right after a reply; persona switches close it.
  Push-to-talk, typed text, dictation and fired timers are never gated. README "Only when I say her
  name" section; `riko/name_gate.py`, tests `tests/test_listen_name_gate.py`.

## Planned

1. **Android app** (owner request). A native client against docs/API.md: chat, voice (push-to-talk and
   always-listen, like the desktop), the hub's audio for her voice, persona switching, events long-poll,
   body capabilities if it shows the avatar, memory chips, approvals.
   - **Contract: docs/ANDROID.md** (owner decisions 2026-11-27): a kiosk / lock-screen companion for an Echo
     Show 5 (1st gen) running LineageOS 18.1 (Android 11), also Fire OS 7/8 and phones (minSdk 26); home
     launcher + optional device-owner lockdown, camera presence, avatar pane left/right, swipeable widget
     pages (Spotify, Tidal, Home Assistant), photo frame (PhotoFrame port), push-to-talk / always listen /
     wake word. Rounds A1–A8 + hub W1; A1 and W1 merged 2026-11-27 (W1 deployed), A1 awaiting the owner's device test.
   - **Connectivity: embedded Tailscale ("Tailscale for apps")**, so the app always reaches the home
     network (hub `192.0.2.51:8002`) without the system-wide Tailscale VPN app. Use the embeddable
     userspace Tailscale library (libtailscale/tsnet, built for Android via gomobile). It joins the
     owner's tailnet as its own node (auth key or one-time login, stored in Android Keystore), and the
     hub is reached through a tailnet subnet route or a node on eve.
   - **Only start Tailscale when off the home Wi-Fi.** On every network change: if the hub's LAN
     address answers (`GET /api/health`, ~1 s timeout), talk directly and keep Tailscale stopped;
     otherwise start the embedded node and use the tailnet path. A home-SSID check is an optional
     shortcut: on Android, reading the SSID needs location permission, so the reachability probe is
     the primary signal.
   - Needs from the owner, when this starts: the tailnet (Headscale or tailscale.com?), whether eve or
     another box advertises the `192.0.2.0/24` route, and target Android version / device.
   - **Working with the desktop app:** Planned item 10 (phone ↔ PC hand-off) is part of this app.
2. **Music: Spotify and Tidal** (owner request). She can play music on request ("play some lo-fi on
   Spotify"), with a small "now playing" popup by her showing the track, artist, cover art and
   source (Spotify/Tidal, which device), plus play/pause/skip. Later, the Android app streams too.
   **Owner decisions + verified API rules 2026-11-10 → see docs/SPOTIFY_NOTES.md** (Premium: yes;
   playback via spotifyd managed by Riko; Spotify first, Tidal after developer access; OAuth callback
   must be a `127.0.0.1` loopback — the hub's LAN HTTP URL is not a valid redirect URI; development
   mode caps search at 10 results, drops batch fetches, and `GET /me` no longer reports Premium).
   Constraints to verify against current terms when this starts:
   - **Spotify:** playback control through the Web API needs **Spotify Premium**, and the Web API only
     controls a Spotify Connect device; it doesn't stream audio itself. Desktop options:
     (a) the **Web Playback SDK** inside her page, which makes her window a Connect device (needs Widevine
     DRM, which QtWebEngine lacks by default, so a risk);
     (b) control the official Spotify desktop app as a Connect device (simplest, no audio in-app);
     (c) a local Connect receiver such as librespot/spotifyd (unofficial, a ToS grey area).
     Android: the **Spotify App Remote SDK** drives the installed Spotify app.
   - **spotify-tui analysis** (owner pointer, 2026-11-05; github.com/Rigellute/spotify-tui):
     - **How it works:** a Rust TUI that uses the official **Spotify Web API** through the user's own app
       on the Spotify Developer Dashboard. It's set up with a client ID, a redirect URI
       (`http://localhost:8888/callback`) and an OAuth consent screen, and that dashboard-app pattern is the
       right one for us.
     - **Its limits:**
       - It is **control-only**: its README says the Web API "doesn't handle streaming itself". You need
         the official Spotify client or spotifyd running as the device it plays on, and **Premium** to play.
       - It is **unmaintained**: last release v0.25.0 in 2021-08, last push 2024-04, Rust. So don't embed
         it; it isn't usable on Android anyway.
       - The maintained successor, `aome510/spotify_player` (active, ~7k stars), embeds librespot for real
         streaming. That makes it unofficial streaming, the ToS grey area noted above.
     - **Plan derived from it:**
       - **Hub-owned Spotify integration:** the owner creates one Developer Dashboard app. The hub does the
         OAuth Authorization Code + PKCE flow (redirect to the hub's own `/api/spotify/callback`, reached
         from the web page) and keeps the refresh token server-side, write-only. Hub tools:
         search/play/queue/pause/skip/volume/now-playing/**list devices**/**transfer playback**.
       - **Every client gets music control through the hub for free:** desktop, web page, Android.
       - **Where the sound comes out = any Spotify Connect device:**
         - the official Spotify app on the PC or phone;
         - the hub can **transfer playback** to the owner's **Amazon Echo devices**. With Spotify linked in
           the Alexa app, Echos appear as Spotify Connect devices ("play it on the kitchen Echo"), so no app
           has to run on the Echo at all.
       - **Android app:** control via the hub. For playing on the phone itself, start or hand off to the
         official Spotify app (App Remote SDK, or a Connect transfer to the phone's own Spotify device).
       - **Fire OS 5 (older Echo devices):**
         - Fire OS 5 is Android 5.1 (API 22), found on screened Echos (Echo Show 1st/2nd gen, Echo Spot).
         - Plain Echo speakers don't run Android apps.
         - Stock screened Echos don't allow sideloading APKs, so "the Android app on an Echo" likely needs
           a developer/rooted device. Treat it as stretch.
         - The Connect-transfer route covers playback on every Echo regardless.
         - If the Android app should still install on API 22, set `minSdk 22` from the start and check that
           each dependency supports it (gomobile/libtailscale, the Spotify App Remote SDK, the audio/VAD libs).
           Otherwise target API 26+.
     - **Verify when this starts:** the Developer Dashboard's current development-mode rules (user cap,
       Premium requirements for the app owner, quota/extension policy) and current Web API endpoint
       availability. Spotify has tightened these over 2024–2026.
   - **spotifyd as the desktop playback device** (owner pointer, 2026-11-05; github.com/Spotifyd/spotifyd):
     - **What it is:** a lightweight Rust daemon built on librespot that **streams audio itself** and
       shows up as a **Spotify Connect device**. That makes it the missing playback half: the hub's Web API
       tools control it like any other device ("play lo-fi" → transfer/play on the device "Riko").
     - **Health:**
       - spotifyd v0.4.2 (2025-11-19), last push 2026-05, ~10.8k stars, GPL-3.0 (run as a separate
         process, not linked into our code, so no licence entanglement).
       - librespot v0.8.0 (2025-11-10), pushed 2026-10.
       - Packaged in Arch `extra` (spotifyd 0.4.2-1).
       - Release builds for Linux x86_64/aarch64/armv7 and macOS. **No Android or Windows builds.**
     - **Requirements and caveats:**
       - **Premium** is required.
       - librespot is an **unofficial** Spotify client, so it's a ToS grey area. It's widely used, but this
         is the owner's call, which they've effectively made by pointing at it.
       - Audio goes to PulseAudio/PipeWire, so her music and her voice share the speakers. The desktop
         should duck spotifyd while she speaks: through spotifyd's MPRIS volume over D-Bus, or a Web API
         volume set on that device.
     - **Desktop design:**
       - `desktop.music.spotifyd: off | managed | external`:
         - `managed`: desktop.py starts and stops a spotifyd child process, with device name = persona
           name or "Riko" and the PipeWire backend. Its credentials are cached by spotifyd's own OAuth
           login (`spotifyd authenticate`, a one-time browser flow) under ~/.cache/spotifyd, never by Riko.
         - `external`: the owner runs it as a systemd user service (`systemctl --user enable --now
           spotifyd`) and the desktop only targets it by device name.
       - The now-playing popup reads state from the hub (Web API `GET /me/player`, which also names the active device; D1.1) or locally from
         spotifyd's MPRIS. Prefer MPRIS on desktop: instant, no polling quota.
     - **Elsewhere:**
       - **eve:** no speakers, so not useful there.
       - **Android:** use the official Spotify app as the Connect device (spotifyd has no Android build;
         a librespot Android port would be further unofficial work).
       - **Echos:** use their built-in Connect support. spotifyd isn't needed there.
     - **Future: our own Android build of the spotifyd idea** (owner, 2026-11-05: "a copy that does work
       on android"). Goal: the Riko Android app is itself a Spotify Connect device (plays audio in-app, no
       official Spotify app needed). Starting points, checked 2026-11-05:
       - **Rust route (preferred):** build the rust **librespot** crate (v0.8.0, actively maintained) for
         Android with `cargo-ndk` as a small JNI library: the Connect receiver, Spotify login, and an audio
         sink. librespot's built-in backends are desktop ones, so write an Android sink (Oboe/AAudio via
         the `oboe` or `cpal` crate, which support Android). Ship it inside the app with a foreground media
         service + MediaSession, so lock-screen/notification controls work, it survives backgrounding,
         and audio focus ducks it under her voice. Benefit: the same code base as spotifyd/librespot on
         desktop.
       - **JVM route:** **librespot-java** (Apache-2.0, last push 2025-11, 422 stars) runs on the JVM, and
         the old **devgianlu/librespot-android** wrapper (45 stars, last push 2023-01, no licence file)
         shows it working on Android. It's simpler to integrate in a Kotlin app, but the JVM port lags the
         Rust one on protocol changes, and the stale wrapper isn't a dependency to rely on (the missing
         licence alone rules out copying it).
       - **Fire OS 5 / API 22:** Oboe needs API 16+ (AAudio 26+, OpenSL ES fallback below), and cargo-ndk
         can target API 21+. So an in-app Connect receiver is feasible on old Fire OS hardware, which an
         installed Spotify app may not be. That's the real reason to do this rather than rely on the
         official app.
       - **Caveats:**
         - It's unofficial (same ToS grey area as spotifyd) and needs Premium.
         - Spotify periodically changes auth (e.g. login5/AP changes); upstream librespot follows them,
           so pin to a released version and track upstream.
         - It's GPL-free: librespot is MIT, so it can be embedded. Re-check at build time.
       - **Order:** after the hub Spotify integration and the basic Android app exist. Prototype as a
         standalone Android "Riko Speaker" app first, which is easier to test on an Echo Show / old Fire
         device, then fold it into the main app.
   - **Tidal:** the official Tidal developer platform / player SDKs (Web and Android), which need
     developer access approval; otherwise control via Tidal Connect. **Owner created TIDAL API
     credentials 2026-11-28; plan = docs/ANDROID.md "Tidal" (hub round T1, Android round T2), credentials in
     eve's hub `.env` as `RIKO_TIDAL_CLIENT_ID` / `RIKO_TIDAL_CLIENT_SECRET`.**
     **Show playback moved to Music Assistant + in-app Sendspin player (docs/MUSIC_ASSISTANT.md, DONE 2026-12-02).**
   - Shape: hub tools (`music_play(query, service?)`, `music_control(pause|resume|next|prev|volume)`,
     `now_playing()`) with OAuth tokens stored server-side (write-only, refresh handled by the hub);
     the desktop shows the popup from a `now_playing` event; she ducks or pauses music while she speaks.
3. **Calling other models** (OpenAI, Claude, Gemini, OpenRouter): docs/TOOLS.md §C. **Plan only; do not
   implement until the owner says go.** Exception released 2026-12-08: the cloud model as the orchestrator
   for building her own tools (docs/TOOL_FORGE.md, rounds TF1 + TF2).
4. **Optional: Riko as Home Assistant's conversation agent** for HA's own voice devices (Voice PE, phone
   app). Offered, not chosen. Would need an OpenAI-compatible chat endpoint on the hub.
5. ~~**Optional: "only when I say her name"** filter for always-listen mode~~ — **DONE 2026-11-09**,
   see Done (2026-11-09) above.
6. **She creates her own animations** (owner request), for whichever avatar is active at the time.
   **Tier 1 DONE 2026-11-11 — LLM-authored keyframes per docs/SELF_ANIMATION.md** (create/keep/delete/list/adapt
   tools, model-scoped storage, preview-then-keep, web Animations section; owner live test pending). **Tier 2
   DONE 2026-11-19 — text-to-motion on eve** (docs/SELF_ANIMATION.md rounds M1/M2): MoMask service `riko-motion`
   on eve :8003 → standard VRMA → hub `generate_animation` tool (draft/preview/keep like keyframes, plays on every
   model) → desktop cache → page. The page's VRMA playback was fixed on the way (proved with a Blender-exported
   reference clip on 3 rigs), which also fixes owner drop-in `.vrma` clips. Hub deployed with
   `RIKO_MOTION_URL/KEY`. Owner live test: restart `uv run desktop.py`, ask her to "make up a little bow / a
   stretch / a wave", then "keep it".
   - **Shape:** she authors a named animation as data: keyframes of VRM humanoid bone rotations,
     expressions and timing, in the same format as the built-in gestures in `client/js/gestures.js`.
     She can then play it later through an action tag (`[act:my_bow]`) or a tool, like the built-ins.
   - **Per avatar:** animations are stored on the hub against the persona *and* the VRM model
     (by file hash), because proportions and VRM0/VRM1 axes differ (e.g. Furina's garment skinning,
     docs/BODY.md). Switching model shows only that model's set; she can "adapt" one from another
     model by retargeting the humanoid bones.
   - **How she makes them (two tiers):**
     1. *LLM-authored keyframes*: a `create_animation(name, description)` tool where the model writes
        compact keyframe JSON (a few poses plus timings). It is checked against joint limits and
        timing, then smoothed with the existing IK/motion code. This works today with no new models.
     2. *Text-to-motion on eve* (later): a motion model generates full-body motion from text, which is
        retargeted to the VRM humanoid and saved as VRMA. Candidate models to evaluate when this starts:
        MoMask, T2M-GPT, MotionGPT, HY-Motion. It needs GPU time on eve alongside the LLM and TTS.
   - **Safety and quality:** clamp to joint limits; keep the feet planted unless the animation is a
     walk; check for limbs passing through her body against the model's colliders. She previews new
     animations to the owner first, and they're kept only after the owner agrees (or a setting allows
     auto-keep). She can't overwrite the built-ins. Animations are listed, renamed and deleted in a web
     page section.
   - **Hooks that already exist:** the gesture/pose sampler (`samplePose`/`sampleGesture`,
     `mirrorPose`), `director.js`, action tags (`hub/body.py`), and the persona `appearance` field.
7. **Touch and posing: interacting with her body, not just moving her** (owner request). **DONE 2026-11-11 —
   docs/TOUCH.md** (limb grab with IK, pat/poke/tickle + hub `/api/touch` reactions, sit on the screen edge;
   owner live test pending). **Follow-on DONE 2026-11-19 — sit on top of a window** (docs/TOUCH.md round T2,
   Hyprland; `desktop.touch.sit_on_windows`). Owner live check: tile two windows top/bottom, drag her hips onto
   the lower window's top → she sits there; lift → stands; drag down through it → slips to the next edge;
   close/fullscreen/move that window → she stands within ~2 s. Original plan kept below.
   - **Sit on the screen edge:** drag her down so her legs go past the bottom of the screen, and she
     sits on the edge with her legs dangling off-screen. Lift her back up and she stands again.
     Detection: during a window drag, if the hips come within a small margin of the bottom of the
     screen, blend into a sitting pose with the hips pinned to the edge. The same could work later for
     sitting on top of a window, using the window rectangles from desktop awareness.
   - **Grab and move a limb:** click and hold her hand (or foot or head), drag to move it, and let go
     for it to spring back. Picking works by casting a ray from the cursor against the model to find
     the nearest humanoid bone (hand, lower arm, foot, head). While held, two-bone IK (`client/js/ik.js`,
     already used for gestures) follows the cursor within joint limits; on release it eases back
     through the director.
   - **Reactions:** head pats, pokes and grabs are sent to the hub as small events (e.g.
     `touch {part:'head', kind:'pat'}`), so she can react in character with an expression, a line or
     a little move. Owner-tunable, including off, and rate-limited so it doesn't spam the LLM.
   - **Click versus drag:** a short press-and-move on her body stays a window drag (the current
     behaviour). A press held still for about 250 ms on a limb grabs the limb. A modifier key (not
     Super) could force one or the other.
   - **Constraints:** works in the roam strip (she's clickable there; everything else is click-through).
     Poses must respect Furina-style garment skinning (docs/BODY.md): move limbs by their own bones,
     never the neck/chest for "look" motions. Mobile and web clients could get touch versions later.
8. **True on-device wake word** (follow-on from the name gate, done 2026-11-09). The name gate today
   is a TEXT filter: every VAD utterance is still sent to eve's ASR and gated on the finished
   transcript, so TV chatter costs a transcription round-trip even when she ignores it. A real wake
   word would decide on-device before any audio leaves the PC — candidate: **openWakeWord**
   (small ONNX models, custom persona-word training from a handful of spoken samples, runs on CPU
   next to the existing Silero VAD on the reader thread). Decide per-persona wake models vs one
   shared "hey riko", and how it composes with `listen.name_gate` (the wake word could replace the
   text gate entirely, or arm it).
9. **Read aloud: full narration of a document, note or book** (owner request 2026-11-13). The mirror
   of dictation (docs/TYPING.md): she can type what he says, so she should also read a whole text out
   loud. **DONE 2026-11-19 (round R1 + R1-fix) — contract `docs/READ_ALOUD.md`**; hub deployed to eve
   (reading routes, `/api/tts` `speed` verified live: 1.5× = 5.04 s → 3.36 s and ASR still transcribes it
   word-perfect). Reading section in the History tab (default, owner skipped the question). Owner live test
   pending: restart `uv run desktop.py`, then "read me <a note/file>", pause/resume/next chapter, "carry on
   with my book" after a restart.
   - **Sources** (all on the PC, so this is a DESKTOP client tool, like the typing tools):
     - the active or a named **Obsidian** note (`obsidian_read`, Local REST API);
     - the file open in **Kate** (active document from `kate_tabs()` / window title → read the file
       from disk; warn if the tab has unsaved changes, because disk ≠ screen);
     - a **file path** he gives or she finds (`find_file`);
     - a document **provided** in chat or on the web page (upload → hub → desktop).
     - "Read me chapter 3 of <book>" resolves through the same paths.
   - **Formats:** txt, md (strip markup with the speech cleaner), epub (spine order, chapter titles from
     the TOC), docx, odt, rtf, html, pdf (text layer only; scanned PDFs/OCR out of scope at first),
     legacy .doc (needs a converter such as LibreOffice headless, owner-installed, or antiword; tool
     error with setup steps when missing). DRM-protected ebooks are out of scope. Pick extractor
     libraries by testing them on real files (licence, maintenance, no network).
   - **Narration:** extracted text → chapters → paragraphs → the speech cleaner (no URLs, footnote
     marks, markdown; tables/code read as a short description or skipped). Unlike a chat reply, a book
     can't be one Breeze request: stream it per paragraph/section with the next chunk synthesized
     ahead, so there are no gaps and paragraph prosody holds. This is a documented exception to the
     "one request per reply" rule. The bubble shows the current sentence/paragraph (not the whole
     book), the chat history gets one line ("Reading *Title*, chapter 2"), not the text. Music ducks
     as for speech. Her persona voice by default; a narration speed setting.
   - **Controls:** pause/resume/stop, skip/back a paragraph, next/previous chapter, "where are we?" —
     by voice (hub intents, not LLM-only, per the acting-reliably rule), tray item, app shortcuts
     (no Super), `riko-ctl read pause|resume|stop`. Speaking to her (push-to-talk / always-listen
     barge-in) pauses the reading. Ending a chat reply doesn't resume it unless he asks.
   - **Remembers the place:** a persistent bookmark per document (key = content hash plus last path,
     so a moved file still matches; position = chapter + paragraph + sentence offset), saved on
     pause/stop/app exit and every few paragraphs. It survives restarts. "Carry on with my book" /
     "continue reading <title>" resumes a sentence or two before the stop point. A `reading_list` tool
     shows in-progress documents with their progress.
   - **Owner decisions (2026-11-13):**
     - **Bookmarks live on the HUB** (one owner-wide store, shared by all personas, keyed by content hash +
       title/last path), so they follow him to other clients. The web page shows them in a
       **"Reading" section in History or Memory**: title, source, chapter/position, last read, with
       resume/delete (the owner is fine with either tab). They never enter the LLM's long-term memory
       facts or the chat transcript beyond the one-line "Reading …" entry.
     - **Her own persona voice** (the active persona's Breeze voice), no separate narrator voice.
     - **No chat between chapters:** she reads straight through until the end, a stop/pause, or he
       speaks.
     - **No size limit:** extraction and hashing must stream (chapter by chapter, never the whole
       book in memory or in one hub request), and only the bookmark plus the chunks being spoken go
       to the hub.
10. **Android ↔ desktop: one Riko on both, phone hands PC work to the desktop app** (owner request
    2026-11-18; part of item 1). The phone and every running desktop app already share memory, history
    and personas through the hub. They must also *talk to each other*: when he asks the phone for
    something only a PC can do ("open that on my PC", "run the backup script", "type this into
    Obsidian", "what's on my screen?"), the phone gets it done through a desktop app that is running
    on any PC on the LAN **or the tailnet**, and reports back. Plan only, no contract yet. A future
    `docs/HANDOFF.md` will define it.
    - **What exists already:** the hub's client tool channel (docs/API.md "Client tool channel"). A
      desktop registers its tools (`desktop__open_url`, `run_command`, typing, desktop sense, music),
      and the model can call them from ANY chat turn, including one that started on the phone. So the
      basic "phone asks, PC does" path is the hub routing a desktop tool call while the phone is the
      speaker. The new work is in the gaps below.
    - **Several PCs:** today two desktops with the same `kind` would both register `desktop__*` tools
      and collide. Each desktop registers a stable, owner-named device ("desk-pc", "laptop"), and
      device-targeted calls carry a `device` argument. The model sees a short online-device list
      (name, host, last seen, what it can do), and "on my laptop" resolves by name. With no device
      named: the most recently active PC (input idle time from desktop sense), else ask.
    - **Approvals when he's away from the PC:** an `ask`-gated desktop tool currently waits for a
      prompt on the PC, which he can't see from the sofa. The phone shows the approval (the
      `approval_needed` event already carries `client_id`, `tool`, `summary`) and answers it; whichever
      device answers first wins, and the other's prompt closes. `danger` tools and the hard refusals in
      `riko/commands/policy.py` stay refused: approving remotely must never widen what runs.
    - **Who speaks, who moves:** one reply plays on ONE device: the one he addressed (the phone, if the
      turn came from the phone). The desktop runs the tool silently, or with a small visible cue (a
      glance/gesture, a toast) so anyone at the PC sees why something opened. "Come over to the PC" /
      "carry on on the phone" moves the conversation (voice + avatar) between devices.
    - **Phone → PC data:** share-sheet "send to PC" (link, text, photo, file) lands as a desktop tool call
      (open link, put on clipboard, save to ~/Downloads, with the existing approval rules). PC → phone:
      "send this to my phone" puts it in the phone's chat as an attachment or link.
    - **No PC online:** say so plainly, never pretend. Offer (owner decision) to queue it ("do it when my PC
      is next on", with an expiry, shown in the web page) and/or Wake-on-LAN through the hub to a named
      PC, then wait for it to register.
    - **Finding the desktop: the hub first, a direct path later.** Both apps reach the hub (LAN directly,
      tailnet via the embedded node, item 1), so the hub is the rendezvous: no new inbound port on the
      PC, one auth model, all logs in one place. A **direct phone ↔ PC path** for when the hub is down
      (eve off) is a later phase: discovery by mDNS/DNS-SD (`_riko._tcp`) on the LAN and the tailnet
      peer list (MagicDNS names) off it, a pairing step (QR on the desktop tray, per-device key in
      Android Keystore), and only read/act tools, never `danger`.
    - **Acceptance (when it's built):** a phone turn calls a desktop tool on the named PC; two desktops
      online at once don't collide; an `ask` tool is approved from the phone and the PC prompt closes;
      a refused command stays refused when "approved" from the phone; the reply is spoken once; with
      the PC off she says so (and queues/wakes only if the owner chose that). Test with two fake desktop
      clients against a scratch hub, not the owner's live apps.
    - **Needs from the owner, when this starts:** may the phone approve `ask` tools (recommended: yes,
      `danger` never); queue vs Wake-on-LAN vs neither when no PC is on; the device names; whether the
      direct no-hub path is wanted at all.
11. **Homelab control: Linux servers, Proxmox, OPNsense via MCP** (owner request 2026-11-18). She can
    check on and (later) manage the home servers: "is the NAS up?", "why is eve slow?", "restart the
    Jellyfin container", "which device is hammering the firewall?". **DONE 2026-11-22 (deployed; waiting for the owner's accounts/keys)**:
    contract and owner decisions in `docs/HOMELAB.md` (riko-ops on eve :8004 — Nemu was out of RAM/swap;
    Homelab tab on the hub page for the keys; remote actions via `run_command(host=…)`). Research done
    2026-11-18 (below).
    - **Shape: a separate "riko-ops" service, not more servers inside the hub container.** One small
      compose project (on eve or a Proxmox LXC) runs the chosen MCP servers with **streamable HTTP**
      transport behind a bearer key; the hub's existing MCP client (R2-M, `hub/mcpmanager.py`, which
      already supports `transport: "http"`) connects to it like the Home Assistant server. Why: the
      Proxmox token, OPNsense key and SSH keys live only in that service's `.env`, not in the hub; it can
      be restarted, updated or switched off on its own; and a broken third-party server can't take the
      hub down. Tools show up as `mcp_<server>__<tool>`; anything without a `readOnlyHint` is `act`
      (asks) by default.
    - **Read-only first, enforced by the target, not by trusting the MCP server:** a PVEAuditor-role
      Proxmox API token, an OPNsense API user in a read-only privilege group, a dedicated non-root SSH
      user (no sudo) on each Linux host. Write access is a later, per-target owner decision, with `ask`
      on every mutating tool.
    - **Candidates, launched and listed 2026-11-18** (initialize + `list_tools`, one real call where
      possible; repo health from `gh api`):

      | Target | Server | Health | What the probe showed |
      |---|---|---|---|
      | Linux (diagnostics) | `rhel-lightspeed/linux-mcp-server` 1.8.0 (PyPI, `uvx linux-mcp-server`) | Red Hat, Apache-2.0, 323★, released 2026-10-28 | 23 tools, **all `readOnly`** (journal, logs, services, processes, ports, disks, CPU/mem, files); remote hosts over SSH keys, `host` argument per call; a real `get_system_information(host=localhost)` worked. RHEL-focused, but plain systemd/procfs on Debian/Arch too. **Recommended** for Linux status. |
      | Linux (actions) | `tufantunc/ssh-mcp` 2.26.0 (npm) | MIT, 889★, released 2026-11-12 | 15 tools (`read-command` allow-listed, `run-command`, `privileged-command`, SFTP); refuses every call until a config file exists; claims command classification + role×host-group policy + approval + audit. **Code not yet reviewed:** its classifier must be read before use (READMEs of command MCPs often over-claim). Alternative: run actions through Riko's own adversarially tested `riko/commands/policy.py` with a `host=` target, so one policy covers PC and servers. |
      | Proxmox VE | `RekklesNA/ProxmoxMCP-Plus` 0.7.2 (PyPI, `uvx proxmox-mcp-plus`) | MIT, 662★, released 2026-11-18, active | 65 tools with read/write annotations (nodes, VMs, LXCs, snapshots, backups, storage, logs, jobs). Command execution is `deny_all` by default, but the high-risk gate (`delete_vm`, `rollback_snapshot`, …) defaults to `audit_only` (logs, doesn't block) — set `high_risk_mode: enforce` and use `MCP_TOOL_ALLOWLIST`. Needs a real host to start. **Recommended**, with a PVEAuditor token first. |
      | Proxmox (alt.) | `GethosTheWalrus/proxmox-mcp` 1.4.4 | 237★, active, **licence unclear (NOASSERTION)** | Larger tool list incl. node services/apt; not probed because of the licence. |
      | OPNsense | `vespo92/OPNSenseMCP` 0.11.0 (npm `opnsense-mcp-server`) | MIT, 98★, last release 2026-04 | 144 tools (rules, NAT over SSH, VLANs, DHCP, DNS blocklist, HAProxy, ACME, `cli_execute`), **none annotated read-only**. The README's `OPNSENSE_READ_ONLY` safety mode is **not in the published 0.11.0** (it is under "Unreleased" in the changelog; with it set the server still listed all 144 tools, and the package has no such code). Only usable with a read-only OPNsense API user, no SSH credentials, or from source once that ships. |
      | OPNsense (alt.) | `coreyhines/opnsense-mcp` 1.3.2 (git only) | MIT, 12★, active | 15 grouped tools (ARP, DHCP, logs, rules, routing, WireGuard, diagnostics), includes write tools, no read-only switch; `mcp_start.sh` sources `~/.env`. Smaller and readable; same rule: read-only API user. |

    - **Recommendation:** riko-ops with linux-mcp-server + ProxmoxMCP-Plus (auditor token, enforce,
      allowlist) + one OPNsense server against a read-only API user; pinned versions; Home Assistant stays
      on its own MCP. Later: a few named actions (restart a service/container, start/stop a VM) as `ask`
      tools, rather than a general remote shell. Before wiring any of them, read the code path of every
      tool that executes commands.
    - **Hooks into the rest:** results are spoken through the speech cleaner (no raw JSON/IPs aloud; "eve
      is at 92% memory" not a table); a status question from the phone works the same (it's hub-side);
      optional later: a slow health watch that tells him when a host goes down.
    - **Needs from the owner, when this starts:** where riko-ops runs (eve or an LXC), the list of hosts
      and which may ever get write access, OPNsense/Proxmox versions, and whether remote actions go
      through ssh-mcp or Riko's own command policy.

12. **Dancing to music** (owner request 2026-11-24): she dances along while music plays on her own desktop
    player (the "Riko" Connect device). Contract: docs/DANCE.md. **D1 DONE + live-tested 2026-11-24; D2 (arms, sway, one-knee bends, hands_up_sway) DONE, owner live test pending:** preset groove moves
    at a fixed, configurable tempo, gentle sway while she talks/listens, yields to gestures/grabs/walks,
    tray toggle. **Tier 2 (later):** beat/tempo sync by listening to the player's own PipeWire stream
    (Spotify no longer gives tempo/beat data to new apps), a prompt line so she knows she's dancing.

## Quick wins

6. **Works offline** (done 2026-11-10): three.js 0.179.1, @pixiv/three-vrm 3.4.1 and
   @pixiv/three-vrm-animation 3.5.5 are vendored under `client/vendor/` (pinned files, MIT
   licence texts, SHA-256 manifest in `client/vendor/README.md`); the import map and every
   module import now resolve locally — `tests/test_client_vendor.py` fails if a runtime URL
   or a hash drifts back in. Still networked **on purpose**: weather (Open-Meteo), web
   search, the LLM, Spotify (internet, via the hub) and the hub/TTS/ASR servers on the LAN
   (eve). The avatar page itself, the VRM models and the fonts (system fonts, none to fetch)
   need no network.
7. **Hub backups**: nightly copy of `~/AI/Docker/riko-hub/data` (and `breeze-tts/data/voices`, the ASR
   model is re-downloadable) to the owner's Duplicati on Nemu, or a simple dated tarball with rotation. Owner to
   confirm the target.
   Status 2026-11-10: **DONE — tooling built AND running.** `scripts/backup_hub.sh` (eve) + `scripts/backup_pull.sh`
   (PC) + systemd user timers (`scripts/systemd/`) + docs/BACKUPS.md. Installed: `riko-backup.timer` on eve
   (03:20, linger on) and `riko-backup-pull.timer` on the PC (04:40), both enabled; first archives taken and
   verified (archive extracted, `PRAGMA integrity_check` = ok, 2,131 messages). Rotation keeps 14. Snapshots use
   the sqlite3 backup API inside the hub container (the image has no sqlite3 CLI). Remaining owner step: point
   Duplicati on Nemu at `~/Backups/riko-hub` on this PC.

## Owner's steps

8. Fill in each persona's **Appearance** on the hub web page.
9. Push / open a PR: everything is on the local branch `feat/local-desktop`, nothing is pushed yet.

## Loose ends

10. The status pill text during tool use is a stopgap: give the page a first-class `status(text=…)`.
11. The thinking-pose fingers only curl on rigs that have weighted finger bones (the sample avatar doesn't).
12. Test-run warnings (MCP SDK ping deprecation, FastAPI `on_event`); silence or migrate.
13. **DONE 2026-11-12 — Hops bend the legs** (owner request): docs/SELF_ANIMATION.md "Hops bend the legs"
    (planted crouch, airborne tuck, doc-time landing cushion; hop cookbook + lint on the hub). Deployed + pushed.
    **Owner to check live:** restart `uv run desktop.py`, ask her to hop / play `victory_leap` — knees should
    bend on the crouch, tuck in the air and absorb the landing. Report anything odd on his avatar.
14. **DONE 2026-11-12 — Greeting uses the persona's own line** (hub fix, deployed to eve): the greeting-audio
    cache key had no greeting text, so a clip cached while Jahoda's greeting was still empty (the voice-preview
    line "Hey senpai, this is how I sound…") replayed on every start/switch. PUT persona now drops cached
    persona audio when the greeting changes (regression test in tests/test_hub_voice.py). Owner to confirm on
    the next switch to Jahoda.
15. **DONE 2026-11-13 — Speech bubble above the head, not over the face**: the bubble rides her live head
    (client/js/bubble.js: above the head > on the torso below the chin > top), never over the face band
    (gated per frame by the capture harness `bubble` scenario). Owner decision 2026-11-13 REVISED after the
    first design visibly moved her: instead of growing the window while a bubble shows, the desktop window
    is PERMANENTLY taller — `desktop.bubble_headroom` px (default 160) of empty, click-through band above
    her head from launch, constant px across scroll-zoom; the bubble is `above` on its FIRST frame and no
    hyprctl dispatch happens between show and hide (`riko/bubble_room.py` + `/control/bubble-room` deleted;
    rules: docs/TOUCH.md "Speech bubble headroom: the permanent band"; evidence
    docs/evidence/bubble_placement_sample.png — hidden/1-line/6-line/after-hide, body px identical).
    **Not yet seen live** (children may never drive the real compositor): owner to restart desktop.py and
    check (a) she and the bubble never move when she talks, (b) clicks through the empty band reach the
    window behind, (c) behaviour at the very top of a monitor (the band may clamp on scale-up, never on
    talk), (d) no flicker on multi-sentence replies. Any glitch: first check the desktop log for unexpected
    `window.resize` dispatches while a bubble is up — there should be none.
16. **Reduce memory use** (owner report 2026-11-12): loading the desktop assistant uses over 1 GB of RAM,
    which is too high. First measure: per-process RSS/PSS of desktop.py and its web-view (renderer, GPU,
    utility) with the owner's avatar vs the sample avatar, idle and after a few minutes of chat. Then cut
    the biggest costs, e.g. avatar textures (downscale/compress, free CPU copies after GPU upload), Chromium
    flags/process model, Python-side imports and caches. Set a target from the measurements and keep a
    repeatable measurement script.
    Round 1 merged 2026-11-14 (headless renderer 1047 -> 95 MB with Furina; details `docs/MEMORY.md`).
    Live check 2026-11-14 (Jahoda, after some chat): total PSS **2.15 GB -> 807 MB** (renderer 1685 -> 338 MB;
    desktop.py 410 MB unchanged). Left for a round 2 to reach <= 700 MB: the browser process's 213 MB
    `[anon]` (in-process GPU/Mesa side) and the renderer's 135 MB `[heap]`; ~8 MB/switch residual.
17. **Converted Genshin VRMs (PMX → VRM 0.0 + 1.0)** — reference, done 2026-11-12, outside this repo: pipeline
    in the owner's local pmx2vrm scripts (Blender + mmd_tools + VRM add-on; sphere-only colliders because the
    owner's Godot viewer, godot-vrm, mis-projects capsules). Remaining known minor issues: Sandrone skirt grazes
    the thighs by up to ~15 mm on long strides, Lauma 7–9 mm; long ribbons skip arm colliders (may pass through
    an arm on big arm motions).

18. **Furina's VRM has no expressions** (found 2026-11-14 during memory work): her VRM 0.x file registers
    zero expressions (`expressionManager` empty), so happy/sad/blink and other expression changes are silent
    no-ops for her. Check her blend-shape groups in the PMX->VRM pipeline (mmd_tools morphs -> VRM
    BlendShapeMaster presets), re-export, and verify headlessly that each preset moves morphs.

19. **Show dashboard page: a Home Assistant Lovelace dashboard instead of pinned tiles** (owner idea
    2026-11-30). Settings choice per dashboard page: "pinned tiles" (today) or "HA dashboard" with a picked
    dashboard path (e.g. a small `/dashboard-show/0` the owner builds in HA for 960x480). Open points: the
    Show needs its own HA login for the WebView (a dedicated non-admin HA user; the hub cannot simply proxy the
    HA frontend because it uses HA's websocket API and its own auth), kiosk view without HA's sidebar/header,
    WebView memory on a 1 GB device (one WebView already runs the avatar), and a fallback to tiles when HA is
    unreachable.
20. Flaky (pre-existing, ~1 in 4 runs, also on base): `tests/test_reading_narrator.py::test_fast_path_phrases_only_while_open` —
    `resume reading` routes (True, None) after the narrator stopped on a `.chunk-0.tmp` -> `chunk-0.wav` rename race
    (FileNotFoundError). Seen 2026-12-11; needs a look at the narrator's chunk cache writes.
