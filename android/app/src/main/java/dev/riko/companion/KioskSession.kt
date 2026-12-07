package dev.riko.companion

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.widget.Toast
import dev.riko.companion.asr.AsrClient
import dev.riko.companion.asr.Vocabulary
import dev.riko.companion.audio.FocusGuard
import dev.riko.companion.audio.MediaFocus
import dev.riko.companion.audio.VoicePlayer
import dev.riko.companion.audio.WavEncoder
import dev.riko.companion.avatar.AvatarPane
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.ClientId
import dev.riko.companion.core.Diag
import dev.riko.companion.core.Prewarm
import dev.riko.companion.hub.ChatResult
import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.Persona
import dev.riko.companion.hub.shouldPlayTimerTurn
import dev.riko.companion.listen.Corrections
import dev.riko.companion.listen.FollowWindow
import dev.riko.companion.listen.ListenMode
import dev.riko.companion.listen.ListenPolicy
import dev.riko.companion.listen.NameGate
import dev.riko.companion.listen.NoiseFilter
import dev.riko.companion.listen.TranscriptFilter
import dev.riko.companion.listen.parseAliasText
import dev.riko.companion.music.AndroidClientTools
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import org.json.JSONObject

/**
 * Everything that talks to the hub for the kiosk shell (docs/ANDROID.md A1):
 * startup probe → register + heartbeat → greeting (once per process) →
 * events long-poll → push-to-talk turns → persona switch reflected everywhere.
 * All network work runs on Dispatchers.IO; UI callbacks come back on the
 * main thread. Errors show as chips, never crash.
 */
class KioskSession(private val context: Context, private val ui: Ui) {
    interface Ui {
        fun onBubble(text: String)

        /**
         * The shown line has audio coming (or playing): the text-only hide
         * timer pauses — the bubble must not vanish mid-sentence
         * (BubbleTiming, docs/ANDROID.md A3).
         */
        fun onBubbleVoiceStart() {}

        /** Her voice for the current line reached ended/error/stopped. */
        fun onBubbleVoiceEnd() {}

        fun onChip(text: String)
        fun onPersona(name: String, personaId: String)
        fun onConnection(state: String) // online | offline | unauthorized | ""
        fun onBusy(busy: Boolean)       // she is thinking/speaking: hold the mic

        /** A5: the startup greeting just played — presence starts its
         *  greet cooldown from now (persisted). */
        fun onGreetingShown() {}

        /** A7: "yes?" — the wake phrase had nothing after it (bubble+chime). */
        fun onYesPrompt() {}

        /**
         * A7g: the second-stage ASR-name check verdicted a wake fire for
         * this persona (true = the transcript names her). The shell parks the
         * wake window audio and stores it tagged accepted/rejected when
         * "Save wake attempts for tuning" is on.
         */
        fun onWakeVerdict(personaId: String, accepted: Boolean) {}

        /** A3: avatar_version of the active persona (drives the pane cache key). */
        fun onPersonaVersion(version: Int) {}

        /**
         * DIM1: a hub turn with `origin: "timer"` is playing with voice on
         * this device — the owner hears/sees what rang, so the kiosk shell
         * wakes a dimmed screen with it (docs/ANDROID.md "Round DIM1").
         */
        fun onTimerTurnVoiced() {}

        /** A3: the live avatar pane, when the kiosk shell has one. */
        fun avatarPane(): AvatarPane? = null

        /**
         * UX1: the page's own bubble is about to show the current line —
         * the shell retires its strip bubble so only ONE bubble is ever up.
         */
        fun onBubbleTakenByPage() {}
    }

    private val settings: AppSettings get() = Riko.settings
    private val main = Handler(Looper.getMainLooper())
    private var scope: CoroutineScope? = null
    private var loopJob: Job? = null
    private var heartbeatJob: Job? = null
    private var eventsJob: Job? = null
    private var requestsJob: Job? = null
    private val player: VoicePlayer = Riko.player

    /**
     * TL1: true while a clip is playing THROUGH the avatar page (the
     * MediaPlayer fallback reports itself via [VoicePlayer.isSpeaking]).
     */
    private val pageClipPlaying = java.util.concurrent.atomic.AtomicBoolean(false)

    @Volatile
    private var stateVersion = -1

    @Volatile
    private var activePersona: Persona? = null

    @Volatile
    private var personaNames: List<String> = emptyList()

    /** Full roster (keywords included) for the wake-word name gate (A2). */
    @Volatile
    private var allPersonas: List<Persona> = emptyList()

    /**
     * The wake gate's follow-up window (name_gate.py FollowWindow): every
     * accepted utterance re-arms it, a persona switch closes it.
     */
    @Volatile
    private var gateWindow = FollowWindow(AppSettings.DEFAULT_FOLLOW_UP_SECONDS.toDouble())

    /**
     * A7: true while the activity runs a controller WITH an on-device wake
     * pipeline (heads loaded). The controller then pre-gates every emitted
     * segment — the text gate must not double-gate it. False (no head for
     * any persona) keeps the A2 name-text gate as the only gate.
     */
    @Volatile
    var wakeActive = false

    /**
     * TL1 (owner incident 2026-12-07): the events cursor NEVER rewinds to 0
     * on a re-register — `events(0)` re-reads the hub's whole ring and re-plays
     * the last timer turn every 15 s. -1 = never synced in this process: the
     * events loop first syncs it to the hub's current `last` without replaying
     * the backlog.
     */
    @Volatile
    private var eventsLast = -1L

    /** TL1: the hub URL the long-poll jobs were started for (restart on change). */
    @Volatile
    private var loopsForUrl: String? = null

    @Volatile
    private var heartbeatSeconds = 30

    val clientId: String get() = ClientId.ensure(settings)

    private fun hub(): HubClient = HubClient(settings.hubUrl) { Riko.secure.hubKey }
    private fun asr(): AsrClient = AsrClient(settings.asrUrl) { Riko.secure.asrKey }

    /** A6: MAY_DUCK focus around the avatar page's clip path (docs/ANDROID.md
     *  "Music on the Show"); the player fallback carries its own guard. */
    private val pageFocus by lazy { FocusGuard(MediaFocus(context)) }

    /** All suspend work on IO; the scope itself may live on Main. */
    private fun io(block: suspend kotlinx.coroutines.CoroutineScope.() -> Unit): Job? =
        scope?.launch(Dispatchers.IO) { block() }

    fun start(scope: CoroutineScope) {
        this.scope = scope
        // the follow-up window follows Settings (0 = off, name_gate rule)
        gateWindow = FollowWindow(settings.followUpSeconds.toDouble().coerceIn(0.0, 600.0))
        // the bubble hides 6 s after each clip of hers ends (A3 rule)
        player.onFinished = { post { ui.onBubbleVoiceEnd() } }
        // MA2: the Music Assistant (Sendspin) player lives with the kiosk
        // (Settings > Music "Music Assistant player", default on).
        Riko.applyMusicPlayer()
        loopJob?.cancel()
        loopJob = io {
            while (isActive) {
                val ok = connectOnce()
                delay(if (ok) 15_000 else 10_000)
            }
        }
    }

    /** Clean exit: tell the hub we are gone (docs/API.md client channel). */
    fun stop() {
        val client = hub()
        val id = clientId
        io {
            try {
                if (client.configured) client.unregister(id)
            } catch (e: Exception) { /* the hub marks us offline anyway */ }
        }
        loopJob?.cancel(); heartbeatJob?.cancel(); eventsJob?.cancel()
        requestsJob?.cancel()
        loopJob = null; heartbeatJob = null; eventsJob = null; requestsJob = null
        player.onFinished = null
        scope = null
        Riko.stopMusicPlayer()
    }

    /** Settings changed / persona switched: re-probe right away. */
    fun refreshNow() {
        io { connectOnce() }
    }

    /**
     * UX1 latency seam (docs/ANDROID.md "Latency"): a turn is ABOUT to come.
     * Debounced per source (30 s, core/Prewarm), fire-and-forget on IO —
     * presence arrival, wake word, push-to-talk press-down and VAD speech
     * start each call this; an older hub's 404 is swallowed in HubClient and
     * nothing here ever waits, so the turn itself is never delayed.
     */
    fun prewarm(source: String) {
        if (!hub().configured) return
        prewarmCtl.trigger(activePersona?.id?.ifEmpty { null }, source)
    }

    private val prewarmCtl = Prewarm(send = { persona, source ->
        io {
            try {
                // one line per real dispatch (>=30 s apart per source): the
                // reviewer needs to see the latency seam fire in logcat
                android.util.Log.i("Riko", "[prewarm] $source")
                Diag.event("prewarm", "dispatch source=$source persona=${persona ?: "-"}")
                hub().prewarm(persona, source)
            } catch (e: Exception) {
                /* fire-and-forget: never let a prewarm fail a turn */
                Diag.event("prewarm", "failed source=$source err=${e.javaClass.simpleName}")
            }
        }
    })

    // ── probe / register / heartbeat / events ───────────────

    /** One probe pass. Returns true when the hub is reachable + registered. */
    private suspend fun connectOnce(): Boolean {
        val client = hub()
        if (!client.configured) {
            post { ui.onConnection("") }
            return false
        }
        return try {
            client.health()
            post { ui.onConnection("online") }
            val body = ui.avatarPane()?.reportedActions?.let {
                it to ui.avatarPane()?.reportedExpressions.orEmpty()
            }
            // T2/MA2 (docs/API.md client tool channel): this device's
            // default music service (Settings > Music; the hub turns it into
            // one VOLATILE prompt line) and, while the Music Assistant player
            // is on, `music_player` so the hub routes TIDAL plays to it via
            // MA. The 15 s re-register picks up Settings changes.
            val hb = client.register(
                clientId, settings.deviceName, body,
                tools = AndroidClientTools.tools(),
                prefs = AndroidClientTools.prefs(settings),
                musicPlayer = AndroidClientTools.musicPlayer(settings),
            )
            if (hb > 0) heartbeatSeconds = hb
            refreshState(client)
            greetIfNeeded(client)
            // TL1 (owner incident 2026-12-07): this 15 s re-register carries
            // Settings changes but must NOT tear down healthy long-poll loops —
            // a restarted events loop with a rewound cursor replayed the hub's
            // backlog forever (the last timer turn voiced every 15 s). A job
            // restarts only when it died (crash / first connect / hub was
            // unreachable) or the hub URL changed.
            if (loopsForUrl != settings.hubUrl) {
                loopsForUrl = settings.hubUrl
                heartbeatJob?.cancel()
                eventsJob?.cancel()
                requestsJob?.cancel()
            }
            if (heartbeatJob?.isActive != true) heartbeatJob = io {
                while (isActive) {
                    delay(heartbeatSeconds * 1000L)
                    try {
                        client.heartbeat(clientId)
                    } catch (e: Exception) {
                        return@io // the connect loop re-registers
                    }
                }
            }
            if (eventsJob?.isActive != true) eventsJob = io { eventsLoop() }
            if (requestsJob?.isActive != true) requestsJob = io { requestsLoop() }
            true
        } catch (e: HubException) {
            post {
                ui.onConnection(if (e.kind == HubErrorKind.UNAUTHORIZED) "unauthorized" else "offline")
                if (e.kind == HubErrorKind.UNAUTHORIZED) ui.onChip(str(R.string.chip_hub_unauthorized))
            }
            false
        } catch (e: Exception) {
            post { ui.onConnection("offline") }
            false
        }
    }

    private suspend fun kotlinx.coroutines.CoroutineScope.eventsLoop() {
        val client = hub()
        try {
            while (isActive) {
                if (eventsLast < 0) {
                    // TL1 first connect of this process: adopt the hub's current
                    // `last` WITHOUT replaying the ring — an `after=<huge>` read
                    // with wait=0 answers immediately with {events: [], last: N}
                    // (docs/API.md "Events long-poll"). A timer fired from now on
                    // still arrives as seq > last and plays exactly once.
                    eventsLast = client.events(Long.MAX_VALUE, waitSeconds = 0).last
                    android.util.Log.i("Riko", "[events] cursor synced to hub last=$eventsLast (no replay)")
                    continue
                }
                val page = client.events(eventsLast)
                if (page.last in 0 until eventsLast) {
                    // TL1 hub restart: `seq` is monotonic only per hub boot, so
                    // a `last` BELOW our cursor means the ring restarted. Adopt
                    // the new `last` but skip that hub's backlog (old turns were
                    // already voiced — or never belonged to this session).
                    eventsLast = page.last
                    android.util.Log.i("Riko", "[events] hub restart: cursor resynced to last=$eventsLast (backlog skipped)")
                    continue
                }
                if (page.last > 0) eventsLast = page.last
                for (ev in page.events) handleEvent(client, ev)
            }
        } catch (e: Exception) {
            // dropped: the connect loop re-enters on the next pass
        }
    }

    /**
     * T2 client-tool long-poll (docs/API.md "Client tool channel"): tool
     * calls the hub routes here (none since MA2 — only approvals). Answers always
     * go back — an unanswered call would burn the hub's 20 s wait.
     */
    private suspend fun kotlinx.coroutines.CoroutineScope.requestsLoop() {
        val client = hub()
        try {
            while (isActive) {
                val reqs = client.clientRequests(clientId)
                for (i in 0 until reqs.length()) {
                    handleToolRequest(client, reqs.optJSONObject(i) ?: continue)
                }
            }
        } catch (e: Exception) {
            // dropped: the connect loop re-registers and re-enters
        }
    }

    private suspend fun handleToolRequest(client: HubClient, req: JSONObject) {
        val requestId = req.optString("request_id")
        val tool = req.optString("tool")
        val args = req.optJSONObject("arguments") ?: JSONObject()
        // The Show has no approval dialog; anything routed here is
        // auto-approved (an owner "ask" rule still reaches the hub's log).
        val approved = if (req.optBoolean("needs_approval")) true else null
        try {
            when (tool) {
                "__approval__" ->
                    client.submitResult(clientId, requestId, true, null, null, true)
                else ->
                    client.submitResult(clientId, requestId, false, null,
                        "this device cannot run '$tool'", approved)
            }
        } catch (e: Exception) {
            runCatching {
                client.submitResult(clientId, requestId, false, null,
                    e.message ?: e.javaClass.simpleName, approved)
            }
        }
    }

    private suspend fun handleEvent(client: HubClient, ev: JSONObject) {
        when (ev.optString("type")) {
            "state_changed" -> refreshState(client)
            "turn_finished" -> if (ev.optString("origin") == "timer") {
                val reply = ev.optString("reply")
                val audioUrl = if (ev.isNull("audio_url")) null else ev.optString("audio_url")
                // TL1 belt and braces on top of the cursor: an event whose OWN
                // `time` is older than ~2 min is a ring leftover, not a live
                // ring, and one timer turn is voiced at most once per process
                // (bounded memory below) — whatever the cursor does.
                if (reply.isNotEmpty() && timerTurnFresh(ev)) {
                    // A1 who-speaks rule: play only when no embodied desktop is online.
                    val online = runCatching { client.clients() }.getOrDefault(emptyList())
                    if (shouldPlayTimerTurn(online) && claimTimerTurn(ev)) {
                        android.util.Log.i("Riko", "[events] timer turn seq=${ev.optLong("seq")} played")
                        // DIM1: a voiced timer turn counts as interaction — it
                        // wakes a dimmed screen so the owner sees what rang.
                        post { ui.onTimerTurnVoiced() }
                        post { ui.onBubble(reply) }
                        // UX1: text rides along so a live page can own the bubble
                        playAudio(client, audioUrl, text = reply)
                    } else {
                        android.util.Log.i(
                            "Riko",
                            "[events] timer turn seq=${ev.optLong("seq")} skipped" +
                                " (desktop-online-or-already-played)",
                        )
                    }
                } else if (reply.isNotEmpty()) {
                    android.util.Log.i("Riko", "[events] timer turn seq=${ev.optLong("seq")} skipped stale")
                }
            }
        }
    }

    /**
     * TL1: a timer `turn_finished` whose hub-side timestamp is older than
     * ~2 minutes is an old ring event re-delivered to us — never voice it.
     * An event without a parsable `time` (older hub) stays allowed: the
     * cursor rule and the once-per-process memory still apply.
     */
    private fun timerTurnFresh(ev: JSONObject): Boolean {
        val t = ev.optString("time")
        if (t.isEmpty()) return true
        val ms = parseHubIsoUtc(t) ?: return true
        return System.currentTimeMillis() - ms <= TIMER_TURN_MAX_AGE_MS
    }

    private suspend fun refreshState(client: HubClient) {
        try {
            val s = client.state()
            if (s.version != stateVersion) {
                val switched = stateVersion >= 0 &&
                    s.active.id.isNotEmpty() && activePersona?.id != s.active.id
                stateVersion = s.version
                activePersona = s.active
                personaNames = s.personas.map { it.second }
                if (switched) {
                    // a persona switch closes the follow-up window (both the
                    // app's own and a hub-side one — name_gate rule)
                    gateWindow.close()
                    // MA2: the previous persona's clip must not leave the
                    // Music Assistant player ducked.
                    dev.riko.companion.music.LocalDuck.shared.reset()
                }
                // the wake gate needs keywords for EVERY persona (A2)
                allPersonas = runCatching { client.personas() }.getOrDefault(allPersonas)
                post {
                    ui.onPersona(s.active.name, s.active.id)
                    ui.onPersonaVersion(s.active.avatarVersion)
                }
            }
        } catch (e: Exception) {
            /* next pass */
        }
    }

    /**
     * Greeting once per app process start, after the first good health probe
     * (docs/ANDROID.md): the active persona's greeting line + her voice of
     * it, never stored in history.
     */
    private suspend fun greetIfNeeded(client: HubClient) {
        if (ProcessOnce.greeted) return
        val persona = activePersona ?: return
        if (persona.id.isEmpty()) return
        ProcessOnce.greeted = true
        // A5 presence: the startup greeting starts the greet cooldown too.
        post { ui.onGreetingShown() }
        playGreeting(client, persona)
    }

    /**
     * A5 wake greeting (presence): replay the greeting line + voice once the
     * shell's cooldown allowed it — the cooldown decision lives in the
     * presence state machine, this only plays what greetIfNeeded plays.
     */
    fun greetNow() {
        io {
            val persona = activePersona ?: return@io
            if (persona.id.isEmpty()) return@io
            try {
                playGreeting(hub(), persona)
            } catch (e: Exception) {
                /* hub down: the wake still happened visually */
            }
        }
    }

    private suspend fun playGreeting(client: HubClient, persona: Persona) {
        post { if (persona.greeting.isNotEmpty()) ui.onBubble(persona.greeting) }
        try {
            val bytes = client.greetingAudio(persona.id, persona.voiceVersion)
            if (bytes == null || bytes.isEmpty()) {
                // UX1: greeting without audio while the pane is LIVE — the
                // strip bubble was suppressed for the page, so the page must
                // show the line (one bubble only, docs/ANDROID.md).
                if (settings.speechBubble && settings.avatarSide != AppSettings.AVATAR_OFF) {
                    ui.avatarPane()?.takeIf { it.state == AvatarPane.State.LIVE }
                        ?.pushSayText(persona.greeting)
                }
                return
            }
            val key = "/api/personas/${persona.id}/greeting/audio?v=${persona.voiceVersion}"
            player.store(key, bytes)
            // A3 greeting: one wave + the line, through the pane when it
            // is up (the page runs the wave with the lip-sync, like the
            // desktop); MediaPlayer only when the pane is off/dead.
            val pane = ui.avatarPane()
            if (pane == null || settings.avatarSide == AppSettings.AVATAR_OFF) {
                player.cached(key)?.let { f -> post { player.play(f) } }
            } else {
                post { ui.onBusy(true) }
                // one wave + the greeting line per app launch, and only
                // because the pane body can wave (docs/BODY.md §3 rule)
                val wave = org.json.JSONArray()
                    .put(org.json.JSONObject().put("name", "wave").put("at", 0))
                playAudio(client, key, text = persona.greeting,
                    emotion = "happy", actions = wave)
            }
        } catch (e: Exception) {
            /* no voice is fine: the bubble already shows the greeting */
        }
    }

    // ── push-to-talk turn ───────────────────────────────────

    /**
     * A finished mic clip. `source` decides everything (voice-input skill:
     * branch on the SOURCE, never the mode): "ptt" is a released hold-to-talk
     * button — intent, keeps its chips, never gated; "vad" is a VAD segment —
     * it passes the evidence noise filter before ANY status chip shows, and
     * in wake-word mode the name gate before it may reach the hub at all.
     */
    fun submitClip(pcm16: ByteArray, source: String, voicedSeconds: Double = 0.0, meanProb: Double = 0.0) {
        io {
            Diag.event("turn", "start source=$source bytes=${pcm16.size} voiced=%.2fs".format(voicedSeconds))
            try {
                runTurn(pcm16, source, voicedSeconds, meanProb)
            } catch (e: HubException) {
                Diag.event("turn", "error source=$source kind=${e.kind}")
                post { ui.onChip(e.chipText()) }
                pushUiState("idle")
            } catch (e: Exception) {
                Diag.event("turn", "error source=$source err=${e.javaClass.simpleName}")
                post { ui.onChip(str(R.string.chip_error_generic).format(e.message ?: "error")) }
                pushUiState("idle")
            } finally {
                post { ui.onBusy(false) }
            }
        }
    }

    private suspend fun runTurn(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) {
        post { ui.onBusy(true) }
        val isVad = source == "vad"
        val isWake = source == "wake" || source == "wake_follow"
        if (source == "ptt" && WavEncoder.secondsOf(pcm16.size) < WavEncoder.MIN_SECONDS) {
            Diag.event("turn", "dropped: ptt clip too short")
            post { ui.onChip(str(R.string.chip_clip_too_short)) }
            return
        }
        if (pcm16.isEmpty() || pcm16.all { it == 0.toByte() }) {
            Diag.event("turn", "dropped: empty/silent clip source=$source")
            if (!isVad && !isWake) post { ui.onChip(str(R.string.chip_mic_muted)) }
            return
        }
        val wav = WavEncoder.encode(pcm16)
        if (!isVad && !isWake) {
            post { ui.onChip(str(R.string.chip_thinking)) }
            // A7d: the page mirrors it — her thinking expression from the
            // moment the released clip is in flight (owner: no feedback for
            // 30+ s while the hub LLM warms up).
            pushUiState("thinking")
        }
        if (isWake) pushUiState("thinking")   // no indicator for VAD-only turns
        val prompt = Vocabulary.prompt(
            activePersona?.name ?: "", personaNames, settings.vocabulary,
        )
        Diag.event("asr", "start bytes=${wav.size} source=$source")
        val asrT0 = System.currentTimeMillis()
        val heard0 = try {
            asr().transcribe(wav, prompt)
        } catch (e: Exception) {
            Diag.event(
                "asr",
                "end fail ms=${System.currentTimeMillis() - asrT0} " +
                    "err=${(e as? HubException)?.kind ?: e.javaClass.simpleName}",
            )
            throw e
        }
        Diag.event(
            "asr",
            "end ok ms=${System.currentTimeMillis() - asrT0} chars=${heard0.text.length} " +
                "segments=${heard0.segments.size}",
        )
        val fixes = ArrayList<String>()
        val heard = Corrections.apply(heard0.text, fixes)
        fixes.forEach { android.util.Log.i("Riko", "[asr] corrected $it") }
        if (isWake) {
            // A7: the on-device head ALREADY filtered and addressed — no
            // evidence filter, no text gate. Strip "hey <name>" from the
            // pre-roll clip; an emptied transcript means the caller said
            // only the phrase: "yes?" + chime + 6 s listen (docs/ANDROID.md).
            runWakeTurn(heard, source)
            return
        }
        if (isVad) {
            // evidence noise filter BEFORE any status (docs/ANDROID.md A2):
            // ignored utterances are logcat-only, never a chip, never a bubble
            val why = NoiseFilter.reason(heard, heard0.segments, voicedSeconds, meanProb)
            if (why != null) {
                android.util.Log.i("Riko", "[asr] vad segment ignored ($why): \"$heard\"")
                Diag.event("asr", "vad ignored reason=$why chars=${heard.length}")
                return
            }
            if (!nameGateAccepts(heard)) {
                android.util.Log.i("Riko", "[asr] ignored (no name): \"$heard\"")
                Diag.event("namegate", "reject chars=${heard.length}")
                return
            }
        } else if (TranscriptFilter.emptyReason(heard) != null) {
            Diag.event("asr", "ptt transcript empty after filter")
            post { ui.onChip(str(R.string.chip_heard_nothing)) }
            pushUiState("idle")
            return
        }
        if (isVad) post { ui.onChip(str(R.string.chip_thinking)) }
        onHeardByUi(heard) // the pane echoes it like the desktop viewer does
        sendText(heard, voice = true)
    }

    /**
     * A7: transcript of a wake-armed clip ("wake") or the post-"yes?"
     * follow-up ("wake_follow"). A7g: a "wake" fire is only trusted when
     * the clip's own transcript addresses the fired persona (fuzzy NameGate
     * match incl. the ASR mishearings) — video speech in the room fires the
     * head (owner: two false turns, 2026-12-01), and only the words tell it
     * apart. A fire without the name is dropped silently: no "yes?", no
     * chat, no bubble. The "wake_follow" after "yes?" keeps
     * "name not required": the wake that OPENED it was already verified.
     * Late-fire replay clips arrive as "wake" and pass the same check.
     */
    private suspend fun runWakeTurn(
        heard: String,
        source: String,
        debugVerdictOnly: Boolean = false,
    ) {
        val firedId = lastWakePersonaId.ifEmpty { activePersona?.id ?: "" }
        val names = namesForPersona(firedId)
        if (source == "wake" && !NameGate.wakeNameMatches(heard, names)) {
            Diag.event(
                "wake",
                "rejected: name not in transcript (chars=${heard.length}, " +
                    "score=%.2f)".format(lastWakeScore),
            )
            post { ui.onWakeVerdict(firedId, false) }
            if (debugVerdictOnly) {
                android.util.Log.i("Riko.debug", "[debug] injected verdict=rejected, chat skipped")
            }
            return
        }
        // MEM1: the deferred persona switch. The fired head's name was just
        // VERIFIED in the transcript (A7g) — only NOW may a fire addressed
        // to another persona switch the active one (the old on-fire switch
        // paid an avatar reload + controller rebuild for TV speech). The
        // "wake_follow" after "yes?" rides whoever is active now.
        if (source == "wake" && firedId.isNotEmpty() &&
            activePersona?.id != firedId && settings.nameGateAnyPersona
        ) {
            android.util.Log.i("Riko", "[wake] verified $firedId: switching from ${activePersona?.id}")
            Diag.event("wake", "persona switch after verify -> $firedId")
            gateWindow.close()
            try {
                hub().setActive(firedId)
                activePersona = null
                refreshState(hub())
            } catch (e: Exception) {
                post {
                    ui.onChip(
                        (e as? HubException)?.chipText()
                            ?: str(R.string.chip_error_generic).format(e.message ?: "error"),
                    )
                }
                return
            }
        }
        val stripped = NameGate.stripVocative(heard, names)
        if (TranscriptFilter.emptyReason(stripped) != null) {
            if (source == "wake") {
                // the name WAS there and nothing after it: a real wake asking
                // for attention — "yes?" + chime + 6 s listen (docs/ANDROID.md)
                post { ui.onWakeVerdict(firedId, true) }
                android.util.Log.i("Riko", "[wake] phrase only — yes? + 6 s listen")
                Diag.event("wake", "turn: phrase only — yes? + listen window")
                post { ui.onYesPrompt() }
            } else {
                android.util.Log.i("Riko", "[wake] follow-up unheard: \"$heard\"")
                Diag.event("wake", "turn: follow-up unheard chars=${heard.length}")
                // A7d (owner: PTT "didn't respond" with no sign of life):
                // the wake-follow slot was spent on an unheard utterance —
                // say so instead of dying silently.
                post { ui.onChip(str(R.string.chip_didnt_catch)) }
                pushUiState("idle")
            }
            return
        }
        if (source == "wake") {
            Diag.event("wake", "turn accepted chars=${stripped.length} name verified")
            post { ui.onWakeVerdict(firedId, true) }
            if (debugVerdictOnly) {
                // MEM1 security (owner: debug build is the Show's daily app):
                // a transcript injected through DebugWakeReceiver may exercise
                // the A7g verdict + persona switch ONLY — the hub chat turn a
                // real wake would open here is skipped, so a stray broadcast
                // can never drive Home Assistant through a fake "turn off the
                // lights"-style transcript.
                android.util.Log.i("Riko.debug", "[debug] injected verdict=accepted, chat skipped")
                return
            }
        } else {
            Diag.event("wake", "turn accepted chars=${stripped.length} name not required")
        }
        gateWindow.restart()
        post { ui.onChip(str(R.string.chip_thinking)) }
        onHeardByUi(stripped)
        sendText(stripped, voice = true)
    }

    /**
     * A7: the on-device head for this persona fired. MEM1 (owner incident
     * 2026-12-01 12:55Z): a false TV fire for a NON-active persona used to
     * switch persona here — BEFORE the A7g ASR-name check had even seen the
     * transcript — which reloaded the avatar, force-rebuilt the whole listen
     * controller (new ORT sessions) and prewarmed the wrong persona; the
     * memory spike helped the low-memory killer take Riko itself. Now a fire
     * has ZERO side effects here: it only records WHO fired for the
     * second-stage verification; [runWakeTurn] switches persona after the
     * transcript verified the name. A rejected fire ends as a log line.
     */
    fun onWakeAddressed(personaId: String, score: Float = 0f) {
        lastWakePersonaId = personaId
        lastWakeScore = score
    }

    /** A7g: the fire the current wake turn came from (reader thread writes). */
    @Volatile
    private var lastWakePersonaId = ""

    @Volatile
    private var lastWakeScore = 0f

    /** Everything that answers to one persona by id (roster > active > loaded). */
    private fun namesForPersona(personaId: String): List<String> {
        val p = allPersonas.firstOrNull { it.id == personaId } ?: activePersona
            ?: return personaNames
        return NameGate.personaNames(
            p.name, p.keywords, aliasesForActive()[p.id] ?: emptyList(),
        )
    }

    /** A7: the follow-up window right now (the controller's composition hook). */
    fun followUpOpen(): Boolean = gateWindow.isOpen()

    /**
     * The wake-word gate on the final transcript (name_gate.py semantics):
     * the active persona's name / keyword / alias anywhere opens it; a
     * DIFFERENT persona's name switches to her first (existing switch path),
     * then the text still goes to her; follow-ups without a name ride the
     * window. Non-WAKE_WORD modes and push-to-talk clips never come here.
     */
    private suspend fun nameGateAccepts(text: String): Boolean {
        if (ListenPolicy.effectiveMode(settings.listenMode) != ListenMode.WAKE_WORD) {
            gateWindow.restart()   // always mode: every filtered segment is a turn
            Diag.event("namegate", "accept path=always-mode")
            return true
        }
        if (wakeActive) {
            // A7: an on-device head fired (or the follow-up window was open)
            // before this clip was even submitted — addressed by the HEAD.
            gateWindow.restart()
            Diag.event("namegate", "accept path=wake-head (name not required)")
            return true
        }
        val active = activePersona
        val entries = NameGate.buildEntries(
            allPersonas.map { Triple(it.id, it.name, it.keywords) },
            active?.id ?: "",
            aliasesForActive(),
        )
        if (entries.isEmpty()) return true // no roster yet: don't swallow audio
        val mention = NameGate.findMention(text, entries)
        when {
            mention.active != null -> gateWindow.restart()
            mention.other != null && settings.nameGateAnyPersona -> {
                android.util.Log.i("Riko", "[asr] addressed ${mention.other.name}: switching")
                gateWindow.close()
                try {
                    hub().setActive(mention.other.id)
                    activePersona = null
                    refreshState(hub())
                } catch (e: Exception) {
                    post { ui.onChip((e as? HubException)?.chipText() ?: str(R.string.chip_error_generic).format(e.message ?: "error")) }
                    return false
                }
            }
            gateWindow.isOpen() -> gateWindow.restart()
            else -> return false
        }
        return true
    }

    /** Settings aliases: plain entries answer to the ACTIVE persona. */
    private fun aliasesForActive(): Map<String, List<String>> {
        val raw = parseAliasText(settings.nameAliases)
        if (raw[""].isNullOrEmpty()) return raw
        val out = raw.toMutableMap()
        val activeId = activePersona?.id ?: ""
        if (activeId.isNotEmpty()) {
            out[activeId] = (out[activeId] ?: emptyList()) + out.getValue("")
        }
        out.remove("")
        return out
    }

    /** The single chat path: POST /api/chat, bubble shows `reply`, play audio. */
    suspend fun sendText(text: String, voice: Boolean) {
        val client = hub()
        Diag.event("chat", "start chars=${text.length} voice=$voice")
        val chatT0 = System.currentTimeMillis()
        val result: ChatResult = try {
            client.chat(text, voice)
        } catch (e: HubException) {
            Diag.event(
                "chat",
                "end fail ms=${System.currentTimeMillis() - chatT0} kind=${e.kind}",
            )
            post { ui.onChip(e.chipText()) }
            pushUiState("idle")
            return
        }
        Diag.event(
            "chat",
            "end ok ms=${System.currentTimeMillis() - chatT0} switched=${result.switched} " +
                "audio=${result.audioUrl != null}",
        )
        pushUiState("speaking")
        if (result.switched) {
            // the switch posts onPersona (which clears the bubble) on main;
            // show the new reply AFTER it, or the clear wipes a fresh line
            activePersona = null // force a full refresh
            refreshState(client)
            post { ui.onBubble(result.reply) }
        } else {
            post { ui.onBubble(result.reply) }
        }
        playAudio(client, result.audioUrl, text = result.speech.ifEmpty { result.reply },
            emotion = result.emotion)
    }

    /** Her chat input box inside the avatar pane (POST /say from the page). */
    fun sayFromPage(text: String) {
        io { sendText(text, voice = true) }
    }

    /**
     * Play a reply: while the avatar pane's page is alive and its voice gate
     * is open, the clip goes THROUGH the page (docs/ANDROID.md A3: she
     * lip-syncs, bubbles and performs the reply actions itself — the exact
     * viewer.play contract of riko/viewer.py, /next + /done reports); the
     * app's own MediaPlayer remains the fallback for pane=off and failures.
     * UX1 bubble routing: a line with NO audio while the pane is LIVE goes
     * to the PAGE bubble as a clip-less say (the strip bubble stays hidden —
     * one bubble only); "Speech bubble" off passes show_text=false so the
     * page plays the clip silently-texted and the strip stays hidden too.
     */
    internal fun playAudio(
        client: HubClient,
        audioUrl: String?,
        text: String = "",
        emotion: String = "neutral",
        actions: org.json.JSONArray? = null,
    ) {
        if (audioUrl.isNullOrEmpty()) {
            // UX1: text-only line — the live page is the bubble's owner;
            // with no live page the strip already shows it via onBubble.
            if (settings.speechBubble && settings.avatarSide != AppSettings.AVATAR_OFF) {
                ui.avatarPane()?.takeIf { it.state == AvatarPane.State.LIVE }
                    ?.pushSayText(text, emotion)
            }
            return
        }
        // audio for this line is expected: pause the text-only hide timer
        post { ui.onBubbleVoiceStart() }
        val pane = ui.avatarPane()
        if (pane != null && settings.avatarSide != AppSettings.AVATAR_OFF) {
            io {
                val file = audioFile(client, audioUrl)
                if (file == null) {
                    post { ui.onBubbleVoiceEnd() } // silence = line over
                    return@io
                }
                if (pane.pageVoiceReady() || pane.awaitVoiceReady(PANE_GATE_WAIT_MS)) {
                    // UX1: the page will bubble this line from its next poll
                    // (~150 ms) — retire any strip bubble shown while loading.
                    post { ui.onBubbleTakenByPage() }
                    // A6: the page's clip path takes the same MAY_DUCK focus
                    // the MediaPlayer fallback does — from clip start to the
                    // page's /done terminal (speak() blocks until then).
                    pageFocus.onClipStart()
                    // TL1: mark the page-clip window so an avatar tap can stop it.
                    pageClipPlaying.set(true)
                    val report = try {
                        pane.speak(file, text, emotion, actions,
                            showText = settings.speechBubble)
                    } finally {
                        pageClipPlaying.set(false)
                        pageFocus.onClipEnd()
                    }
                    if (report != null) {
                        android.util.Log.d("Riko.avatar", "clip via page: $report")
                        post { ui.onBusy(false); ui.onBubbleVoiceEnd() }
                        return@io
                    }
                }
                post { ui.onBusy(true); player.play(file) } // end arrives via onFinished
            }
            return
        }
        io {
            val file = audioFile(client, audioUrl)
            if (file == null) {
                    post { ui.onBubbleVoiceEnd() } // silence = line over
                    return@io
                }
            post { ui.onBusy(true); player.play(file) } // end arrives via onFinished
        }
    }

    /** Cached-by-URL WAV, fetching once (docs/API.md audio caching rule). */
    private suspend fun audioFile(client: HubClient, audioUrl: String): java.io.File? {
        player.cached(audioUrl)?.let { return it }
        return try {
            val bytes = client.fetchAudio(audioUrl)
            if (bytes.isNotEmpty()) player.store(audioUrl, bytes) else null
        } catch (e: Exception) {
            null // silence allowed: the bubble still shows the reply
        }
    }

    /**
     * MEM1 debug seam: run the wake-turn A7g verdict for a GIVEN transcript
     * without ASR (the debug-only DebugWakeReceiver injects synthetic fires
     * so PSS can be measured around the fire/verdict path on device without
     * playing audio). Never called from release code paths. MEM1 security:
     * runs in verdict-only mode — accept/reject (+ persona switch) then stop;
     * a debug-injected transcript NEVER opens a hub chat turn.
     */
    fun debugWakeVerdict(heard: String) {
        io { runWakeTurn(heard, "wake", debugVerdictOnly = true) }
    }

    /**
     * TL1 test seam: the long-poll job identities (heartbeat, events, requests).
     * A re-register must keep the SAME jobs while they are healthy.
     */
    internal fun debugLoopJobs(): Triple<Job?, Job?, Job?> =
        Triple(heartbeatJob, eventsJob, requestsJob)

    /** Settings "Test connection": hub health + ASR reachability. */
    fun testConnection(onResult: (hubLine: String, asrLine: String) -> Unit) {
        io {
            val hubLine = try {
                if (hub().health()) str(R.string.test_hub_ok) else "hub answered not-ok"
            } catch (e: Exception) {
                if ((e as? HubException)?.kind == HubErrorKind.UNAUTHORIZED) {
                    str(R.string.hub_key_wrong) // plainly: no mystery "unauthorized"
                } else {
                    str(R.string.test_hub_fail).format((e as? HubException)?.chipText() ?: "error")
                }
            }
            val asrLine = try {
                val a = asr()
                when {
                    !a.configured -> "ASR: not set"
                    a.reachable() -> str(R.string.test_asr_ok)
                    else -> "ASR: no answer"
                }
            } catch (e: Exception) {
                str(R.string.test_asr_fail).format((e as? HubException)?.chipText() ?: "error")
            }
            post { onResult(hubLine, asrLine) }
        }
    }

    /** Persona switch from Settings (POST /api/active, then reflect everywhere). */
    fun switchPersona(personaId: String, onDone: (Boolean, String) -> Unit) {
        io {
            try {
                hub().setActive(personaId)
                activePersona = null
                refreshState(hub())
                post { onDone(true, "") }
            } catch (e: Exception) {
                post { onDone(false, (e as? HubException)?.chipText() ?: "error") }
            }
        }
    }

    fun personas(onResult: (List<Persona>, String) -> Unit) {
        io {
            try {
                val list = hub().personas()
                post { onResult(list, "") }
            } catch (e: Exception) {
                post { onResult(emptyList(), (e as? HubException)?.chipText() ?: "error") }
            }
        }
    }

    /** The mode the shell actually runs (A2: every mode runs as itself). */
    fun effectiveMode(): ListenMode = ListenPolicy.effectiveMode(settings.listenMode)

    /** A3 mirror for the pane: what the user said + rough state (page events). */
    fun onHeardByUi(text: String) {
        ui.avatarPane()?.pushHeard(text)
    }

    fun pushUiState(stateName: String) {
        ui.avatarPane()?.pushStatus(stateName)
    }

    /** TL1: true while THIS device is voicing a clip (page path or player). */
    fun isSpeaking(): Boolean =
        pageClipPlaying.get() || player.isSpeaking

    /**
     * TL1 (owner: no way to stop her talking): cut the current clip. The page
     * clip path gets the viewer's `voice:stop` + a `/done "stopped"` terminal,
     * so [playAudio] releases busy/bubble exactly like a natural clip end;
     * the MediaPlayer fallback stops through its own line-end terminal.
     * Returns true when something was actually cut.
     */
    fun stopSpeaking(): Boolean {
        val pane = ui.avatarPane()
        if (pageClipPlaying.get() && pane != null) {
            pane.stopClip()
            return true
        }
        if (player.isSpeaking) {
            player.stop() // notify=true → onFinished → ui.onBubbleVoiceEnd
            return true
        }
        return false
    }

    fun toast(message: String) =
        main.post { Toast.makeText(context, message, Toast.LENGTH_SHORT).show() }

    private fun str(res: Int): String = context.getString(res)

    private fun post(block: () -> Unit) = main.post(block)

    companion object {
        /** How long a reply waits (IO thread) for a starting pane's voice gate. */
        private const val PANE_GATE_WAIT_MS = 20_000L

        /** TL1: a timer `turn_finished` older than this is never voiced. */
        private const val TIMER_TURN_MAX_AGE_MS = 120_000L

        /** TL1: cap of the voiced-timer-turn memory (LRU, per process). */
        private const val TIMER_MEMORY = 64

        /**
         * TL1 belt and braces: keys of timer turns voiced in THIS process.
         * Even with a cursor bug re-delivering the same event, one timer turn
         * is never voiced twice. Access under the monitor (the events loop is
         * single, but stop/start and tests touch it too).
         */
        private val timerTurnsPlayed =
            object : LinkedHashMap<String, Unit>(16, 0.75f, true) {
                override fun removeEldestEntry(
                    eldest: MutableMap.MutableEntry<String, Unit>?,
                ) = size > TIMER_MEMORY
            }

        /**
         * One timer turn's identity: the hub's `message_id` is stable across a
         * hub restart (seq is not); fall back to seq, then to the timer id.
         */
        private fun timerTurnKey(ev: JSONObject): String {
            val mid = ev.optLong("message_id", -1L)
            return when {
                mid > 0 -> "m$mid"
                ev.has("seq") -> "s${ev.optLong("seq")}"
                else -> "t${ev.optJSONObject("timer")?.optInt("id", -1)}:${ev.optString("time")}"
            }
        }

        /** True for the FIRST sighting of a timer turn in this process. */
        private fun claimTimerTurn(ev: JSONObject): Boolean = synchronized(timerTurnsPlayed) {
            val k = timerTurnKey(ev)
            if (timerTurnsPlayed.containsKey(k)) false
            else { timerTurnsPlayed[k] = Unit; true }
        }

        /** Test seam: tests run in one JVM and share the process memory. */
        internal fun clearTimerTurnMemory() = synchronized(timerTurnsPlayed) {
            timerTurnsPlayed.clear()
        }
    }
}

/** Hub `now_iso()` ("YYYY-MM-DDTHH:MM:SSZ", docs/API.md) → epoch millis, null if unparseable. */
internal fun parseHubIsoUtc(text: String): Long? = try {
    java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss", java.util.Locale.US)
        .apply {
            timeZone = java.util.TimeZone.getTimeZone("UTC")
            isLenient = false
        }
        .parse(text.removeSuffix("Z"))?.time
} catch (e: Exception) {
    null
}
