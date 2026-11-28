package dev.riko.companion

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.widget.Toast
import dev.riko.companion.asr.AsrClient
import dev.riko.companion.asr.Vocabulary
import dev.riko.companion.audio.VoicePlayer
import dev.riko.companion.audio.WavEncoder
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.ClientId
import dev.riko.companion.hub.ChatResult
import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.Persona
import dev.riko.companion.hub.shouldPlayTimerTurn
import dev.riko.companion.listen.ListenMode
import dev.riko.companion.listen.ListenPolicy
import dev.riko.companion.listen.TranscriptFilter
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
        fun onChip(text: String)
        fun onPersona(name: String, personaId: String)
        fun onConnection(state: String) // online | offline | unauthorized | ""
        fun onBusy(busy: Boolean)       // she is thinking/speaking: hold the mic
    }

    private val settings: AppSettings get() = Riko.settings
    private val main = Handler(Looper.getMainLooper())
    private var scope: CoroutineScope? = null
    private var loopJob: Job? = null
    private var heartbeatJob: Job? = null
    private var eventsJob: Job? = null
    private val player: VoicePlayer = Riko.player

    @Volatile
    private var stateVersion = -1

    @Volatile
    private var activePersona: Persona? = null

    @Volatile
    private var personaNames: List<String> = emptyList()

    @Volatile
    private var eventsLast = 0L

    @Volatile
    private var heartbeatSeconds = 30

    val clientId: String get() = ClientId.ensure(settings)

    private fun hub(): HubClient = HubClient(settings.hubUrl) { Riko.secure.hubKey }
    private fun asr(): AsrClient = AsrClient(settings.asrUrl) { Riko.secure.asrKey }

    /** All suspend work on IO; the scope itself may live on Main. */
    private fun io(block: suspend kotlinx.coroutines.CoroutineScope.() -> Unit): Job? =
        scope?.launch(Dispatchers.IO) { block() }

    fun start(scope: CoroutineScope) {
        this.scope = scope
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
        loopJob = null; heartbeatJob = null; eventsJob = null
        scope = null
    }

    /** Settings changed / persona switched: re-probe right away. */
    fun refreshNow() {
        io { connectOnce() }
    }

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
            val hb = client.register(clientId, settings.deviceName)
            if (hb > 0) heartbeatSeconds = hb
            refreshState(client)
            greetIfNeeded(client)
            eventsLast = 0
            heartbeatJob?.cancel()
            heartbeatJob = io {
                while (isActive) {
                    delay(heartbeatSeconds * 1000L)
                    try {
                        client.heartbeat(clientId)
                    } catch (e: Exception) {
                        return@io // the connect loop re-registers
                    }
                }
            }
            eventsJob?.cancel()
            eventsJob = io { eventsLoop() }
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
                val page = client.events(eventsLast)
                if (page.last > 0) eventsLast = page.last
                for (ev in page.events) handleEvent(client, ev)
            }
        } catch (e: Exception) {
            // dropped: the connect loop re-enters on the next pass
        }
    }

    private suspend fun handleEvent(client: HubClient, ev: JSONObject) {
        when (ev.optString("type")) {
            "state_changed" -> refreshState(client)
            "turn_finished" -> if (ev.optString("origin") == "timer") {
                val reply = ev.optString("reply")
                val audioUrl = if (ev.isNull("audio_url")) null else ev.optString("audio_url")
                // A1 who-speaks rule: play only when no embodied desktop is online.
                val online = runCatching { client.clients() }.getOrDefault(emptyList())
                if (reply.isNotEmpty() && shouldPlayTimerTurn(online)) {
                    post { ui.onBubble(reply) }
                    playAudio(client, audioUrl)
                }
            }
        }
    }

    private suspend fun refreshState(client: HubClient) {
        try {
            val s = client.state()
            if (s.version != stateVersion) {
                stateVersion = s.version
                activePersona = s.active
                personaNames = s.personas.map { it.second }
                post { ui.onPersona(s.active.name, s.active.id) }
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
        post { if (persona.greeting.isNotEmpty()) ui.onBubble(persona.greeting) }
        try {
            val bytes = client.greetingAudio(persona.id, persona.voiceVersion)
            if (bytes != null && bytes.isNotEmpty()) {
                val key = "/api/personas/${persona.id}/greeting/audio?v=${persona.voiceVersion}"
                val file = player.cached(key) ?: player.store(key, bytes)
                post { player.play(file) }
            }
        } catch (e: Exception) {
            /* no voice is fine: the bubble already shows the greeting */
        }
    }

    // ── push-to-talk turn ───────────────────────────────────

    /**
     * A finished mic clip (release of the hold-to-talk button).
     * < 0.3 s is a mis-press, pure zeros is the hardware mic mute,
     * then WAV → ASR → POST /api/chat (voice:true) → bubble + her voice.
     */
    fun submitClip(pcm16: ByteArray, source: String = "ptt") {
        io {
            try {
                runTurn(pcm16, source)
            } catch (e: HubException) {
                post { ui.onChip(e.chipText()) }
            } catch (e: Exception) {
                post { ui.onChip(str(R.string.chip_error_generic).format(e.message ?: "error")) }
            } finally {
                post { ui.onBusy(false) }
            }
        }
    }

    private suspend fun runTurn(pcm16: ByteArray, source: String) {
        post { ui.onBusy(true) }
        if (source == "ptt" && WavEncoder.secondsOf(pcm16.size) < WavEncoder.MIN_SECONDS) {
            post { ui.onChip(str(R.string.chip_clip_too_short)) }
            return
        }
        if (pcm16.isEmpty() || pcm16.all { it == 0.toByte() }) {
            post { ui.onChip(str(R.string.chip_mic_muted)) }
            return
        }
        val wav = WavEncoder.encode(pcm16)
        post { ui.onChip(str(R.string.chip_thinking)) }
        val prompt = Vocabulary.prompt(
            activePersona?.name ?: "", personaNames, settings.vocabulary,
        )
        val heard = asr().transcribe(wav, prompt).text
        if (TranscriptFilter.emptyReason(heard) != null) {
            post { ui.onChip(str(R.string.chip_heard_nothing)) }
            return
        }
        sendText(heard, voice = true)
    }

    /** The single chat path: POST /api/chat, bubble shows `reply`, play audio. */
    suspend fun sendText(text: String, voice: Boolean) {
        val client = hub()
        val result: ChatResult = try {
            client.chat(text, voice)
        } catch (e: HubException) {
            post { ui.onChip(e.chipText()) }
            return
        }
        post { ui.onBubble(result.reply) }
        if (result.switched) {
            activePersona = null // force a full refresh
            refreshState(client)
        }
        playAudio(client, result.audioUrl)
    }

    private fun playAudio(client: HubClient, audioUrl: String?) {
        if (audioUrl.isNullOrEmpty()) return
        val cached = player.cached(audioUrl)
        if (cached != null) {
            post { ui.onBusy(true); player.play(cached) }
            return
        }
        io {
            try {
                val bytes = client.fetchAudio(audioUrl)
                if (bytes.isNotEmpty()) {
                    val file = player.store(audioUrl, bytes)
                    post { ui.onBusy(true); player.play(file) }
                }
            } catch (e: Exception) {
                /* silence allowed: the bubble still shows the reply */
            }
        }
    }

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

    /** The mode the shell actually runs (A1: always push-to-talk). */
    fun effectiveMode(): ListenMode = ListenPolicy.effectiveMode(settings.listenMode)

    fun toast(message: String) =
        main.post { Toast.makeText(context, message, Toast.LENGTH_SHORT).show() }

    private fun str(res: Int): String = context.getString(res)

    private fun post(block: () -> Unit) = main.post(block)
}
