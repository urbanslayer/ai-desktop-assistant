package dev.riko.companion.music

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.sendspindroid.coordinator.InboundConnections
import com.sendspindroid.coordinator.TransportState
import com.sendspindroid.discovery.NsdAdvertiser
import com.sendspindroid.model.PlaybackStateType
import com.sendspindroid.playback.SendSpinEngine
import com.sendspindroid.sendspin.PlaybackState as SyncPlaybackState
import com.sendspindroid.sendspin.SendSpin
import com.sendspindroid.sendspin.SyncAudioPlayer
import com.sendspindroid.sendspin.protocol.TrackMetadata
import com.sendspindroid.sendspin.transport.SendspinWebSocketServer
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.android.asCoroutineDispatcher
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * MA2 (docs/MUSIC_ASSISTANT.md): the Show's Music Assistant player — the
 * vendored SendSpinDroid engine hosted in the kiosk process (no service, no
 * MediaSession, no notification, no audio focus: her clips must never pause
 * it, and the generic MediaWatch/IdlePlayerReaper layer never sees it).
 *
 * Two connection modes, never both at once (Sendspin `connection.md`:
 * "Clients MUST NOT manually connect to servers while advertising"):
 *  - default: listen on 8928 and advertise `_sendspin._tcp` over NSD; MA's
 *    Sendspin provider discovers the Show and connects (no config at all);
 *  - fallback: Settings > Music "Music Assistant server" set → dial that
 *    `ws://host:port/path` and redial with backoff after any drop.
 *
 * Volume: the server's player volume (0–100) becomes a gain on our own
 * AudioTrack ([gainFor]); device/system volume is never touched. While any
 * of her clips plays ([LocalDuck]) the gain drops to [LocalDuck.DUCK_GAIN]
 * of it, and comes back when the duck releases. The reported `client/state`
 * volume stays the server's own — the duck is local.
 *
 * Logs go to the `Riko.music` tag on state changes and errors only.
 * Call every public method on the main thread.
 */
class SendspinPlayer(
    private val context: Context,
    private val hostFactory: () -> RikoSendspinHost,
    private val duck: LocalDuck = LocalDuck.shared,
) {
    data class Config(val name: String, val serverUrl: String, val codec: String)

    /** Plain status for Settings > Music (never contains secrets). */
    @Volatile
    var status: String = STATUS_OFF
        private set

    @Volatile
    var nowPlaying: String = ""
        private set

    val running: Boolean get() = config != null

    private val main = Handler(Looper.getMainLooper())
    private val mainDispatcher = main.asCoroutineDispatcher()

    private var config: Config? = null
    private var host: RikoSendspinHost? = null
    private var scope: CoroutineScope? = null
    private var engine: SendSpinEngine? = null
    private var current: SendSpin? = null
    private var dialClient: SendSpin? = null
    private var inbound: InboundConnections? = null
    private var listener: SendspinWebSocketServer? = null
    private var advertiser: NsdAdvertiser? = null
    private var stateJob: Job? = null
    private var generation = 0
    private var redialAttempt = 0
    private val redial = Runnable { dialAgain() }

    private var volume = 100
    private var muted = false

    /** Apply the settings: start, stop, or restart on a name/URL/codec change. */
    fun apply(enabled: Boolean, want: Config) {
        if (!enabled) {
            stop()
            return
        }
        if (config == want) return
        stop()
        start(want)
    }

    private fun start(cfg: Config) {
        val gen = ++generation
        config = cfg
        val h = hostFactory().also { host = it }
        val sc = CoroutineScope(SupervisorJob() + mainDispatcher).also { scope = it }
        engine = SendSpinEngine(
            listener = object : SendSpinEngine.Listener {
                override fun onStreamStarted() {}
                override fun onPlayerChanged(player: SyncAudioPlayer?) {
                    applyGain()
                }
                override fun onPlayerStateChanged(state: SyncPlaybackState) {}
            },
            lowMemoryMode = { true },
            playerMuted = { muted },
            mainDispatcher = mainDispatcher,
        )
        duck.listener = { d ->
            main.post {
                if (current?.isConnected == true) Log.i(TAG, if (d) "duck on (her clip)" else "duck off")
                applyGain()
            }
        }
        val dial = parseServerUrl(cfg.serverUrl)
        if (dial != null) {
            setStatus("connecting to ${dial.first}")
            val c = newClient(cfg, h)
            dialClient = c
            useClient(c)
            c.connect(dial.first, dial.second)
        } else {
            val server = SendspinWebSocketServer(
                onConnection = { t -> inbound?.onConnection(t, t.remoteAddress) },
            )
            listener = server
            inbound = InboundConnections(
                scope = sc,
                newClient = { newClient(cfg, h) },
                onAdmitted = { client -> main.post { if (gen == generation) useClient(client) } },
                lastPlaybackServerId = { null },
                storeLastPlaybackServerId = {},
            ).also { it.open() }
            setStatus(STATUS_STARTING)
            sc.launch {
                val port = withContext(Dispatchers.IO) { runCatching { server.start() } }
                    .getOrElse {
                        Log.e(TAG, "cannot listen for Music Assistant: ${it.javaClass.simpleName}: ${it.message}")
                        if (gen == generation) setStatus("error: cannot listen (${it.javaClass.simpleName})")
                        return@launch
                    }
                if (gen != generation) {
                    withContext(Dispatchers.IO) { runCatching { server.stop() } }
                    return@launch
                }
                advertiser = NsdAdvertiser(context) { ok ->
                    main.post {
                        if (gen != generation) return@post
                        if (ok) {
                            if (current?.isConnected != true) setStatus(waitingLine(cfg.name, port))
                        } else {
                            Log.e(TAG, "NSD advertisement failed")
                            setStatus("error: mDNS advertisement failed — set the server URL")
                        }
                    }
                }.also { it.start(cfg.name, port, SendspinWebSocketServer.DEFAULT_PATH) }
                setStatus(waitingLine(cfg.name, port))
            }
        }
    }

    /** Tear everything down (Settings off, name change, kiosk destroyed). */
    fun stop() {
        if (config == null) return
        generation++
        config = null
        main.removeCallbacks(redial)
        redialAttempt = 0
        stateJob?.cancel(); stateJob = null
        advertiser?.stop(); advertiser = null
        inbound?.close(); inbound = null
        val l = listener
        listener = null
        val dial = dialClient
        dialClient = null
        val cur = current
        current = null
        engine?.client = null
        engine?.release(); engine = null
        duck.listener = null
        scope?.cancel(); scope = null
        // Goodbye + socket close are blocking; never on the main thread.
        Thread({
            runCatching { dial?.destroy() }
            if (cur != null && cur !== dial) runCatching { cur.destroy() }
            runCatching { l?.stop() }
        }, "SendspinStop").start()
        host = null
        nowPlaying = ""
        setStatus(STATUS_OFF)
    }

    private fun newClient(cfg: Config, h: RikoSendspinHost): SendSpin {
        val cb = ClientCallback()
        return SendSpin(cfg.name, cb, h).also {
            cb.client = it
            it.setInitialVolume(volume, muted)
        }
    }

    private fun useClient(client: SendSpin) {
        if (current === client) return
        current = client
        engine?.client = client
        stateJob?.cancel()
        stateJob = scope?.launch {
            client.connectionState.collect { st -> onClientState(client, st) }
        }
    }

    private fun onClientState(client: SendSpin, st: TransportState) {
        if (client !== current) return
        when (st) {
            is TransportState.Ready -> {
                redialAttempt = 0
                val name = client.getServerName().orEmpty().ifEmpty { "Music Assistant" }
                Log.i(TAG, "connected to $name as '${config?.name}'")
                setStatus("connected to $name")
            }
            is TransportState.Failed -> {
                Log.w(TAG, "connection failed: ${st.reason.javaClass.simpleName}")
                setStatus("error: ${st.reason.javaClass.simpleName}")
            }
            else -> {}
        }
    }

    private fun onEnded(client: SendSpin) {
        if (client !== current) return
        engine?.endStream()
        engine?.releasePlayer()
        nowPlaying = ""
        val cfg = config ?: return
        if (dialClient === client) {
            scheduleRedial()
        } else {
            setStatus(waitingLine(cfg.name, null))
            // A server that let us go comes back by itself on "restart";
            // after "another_server" MA dials us again when playback is
            // started on this player (aiosendspin reclaim), not on mDNS.
        }
    }

    private fun scheduleRedial() {
        val delayMs = REDIAL_MS[redialAttempt.coerceAtMost(REDIAL_MS.size - 1)]
        redialAttempt++
        if (!status.startsWith("error")) setStatus("disconnected — retrying in ${delayMs / 1000} s")
        main.removeCallbacks(redial)
        main.postDelayed(redial, delayMs)
    }

    private fun dialAgain() {
        val cfg = config ?: return
        val c = dialClient ?: return
        val target = parseServerUrl(cfg.serverUrl) ?: return
        setStatus("connecting to ${target.first}")
        c.connect(target.first, target.second)
    }

    private fun applyGain() {
        val e = engine ?: return
        e.setTrackGain(gainFor(volume, duck.ducked))
    }

    private fun setStatus(s: String) {
        if (status == s) return
        status = s
        statusListener?.invoke(s)
    }

    /** Settings > Music refreshes its status row from here (main thread). */
    var statusListener: ((String) -> Unit)? = null

    private inner class ClientCallback : SendSpin.Callback {
        lateinit var client: SendSpin

        override fun onStateChanged(state: String) {
            main.post { applyServer(PlaybackStateType.fromString(state)) }
        }

        override fun onGroupUpdate(groupId: String, groupName: String, playbackState: String) {
            if (playbackState.isEmpty()) return
            main.post { applyServer(PlaybackStateType.fromString(playbackState)) }
        }

        private fun applyServer(state: PlaybackStateType) {
            if (client !== current) return
            engine?.applyServerPlayback(state)
            if (state == PlaybackStateType.PLAYING) applyGain()
        }

        override fun onMetadataUpdate(metadata: TrackMetadata, positionMs: Long) {
            val line = listOfNotNull(
                metadata.title?.ifEmpty { null },
                metadata.artist?.ifEmpty { null },
            ).joinToString(" — ")
            main.post { if (client === current) nowPlaying = line }
        }

        override fun onArtwork(imageData: ByteArray) {}
        override fun onArtworkCleared() {}

        override fun onStreamStart(codec: String, sampleRate: Int, channels: Int, bitDepth: Int, codecHeader: ByteArray?) {
            Log.i(TAG, "stream start $codec ${sampleRate}Hz ${channels}ch ${bitDepth}bit")
            engine?.onStreamStart(codec, sampleRate, channels, bitDepth, codecHeader)
        }

        override fun onStreamClear() {
            engine?.onStreamClear()
        }

        override fun onStreamEnd() {
            engine?.onStreamEnd()
        }

        override fun onAudioChunk(serverTimeMicros: Long, audioData: ByteArray) {
            engine?.onAudioChunk(serverTimeMicros, audioData)
        }

        override fun onVolumeChanged(volume: Int) {
            main.post {
                if (client !== current) return@post
                this@SendspinPlayer.volume = volume.coerceIn(0, 100)
                applyGain()
            }
        }

        override fun onMutedChanged(muted: Boolean) {
            main.post {
                if (client !== current) return@post
                this@SendspinPlayer.muted = muted
                engine?.setMuted(SyncAudioPlayer.MuteReason.PLAYER, muted)
            }
        }

        override fun onSyncOffsetApplied(offsetMs: Double, source: String) {}

        override fun onNetworkChanged() {
            engine?.onNetworkChanged()
        }

        override fun onSyncMuteChanged(muted: Boolean) {
            engine?.onSyncMuteChanged(muted)
        }

        override fun onPlayerRoleChanged(active: Boolean) {
            if (!active) main.post { if (client === current) engine?.releasePlayer() }
        }

        override fun onDisconnected(reconnect: Boolean) {
            main.post {
                Log.i(TAG, "disconnected (server reconnect=$reconnect)")
                onEnded(client)
            }
        }
    }

    companion object {
        const val TAG = "Riko.music"
        const val STATUS_OFF = "off"
        const val STATUS_STARTING = "starting"

        /** Redial backoff for the server-URL fallback. */
        val REDIAL_MS = longArrayOf(3_000, 5_000, 10_000, 20_000, 40_000, 60_000)

        private fun waitingLine(name: String, port: Int?): String =
            "waiting for Music Assistant (advertised as '$name'${port?.let { " on :$it" } ?: ""})"

        /**
         * Server volume (0–100) → our AudioTrack gain. Squared, so the
         * slider feels even (a linear amplitude crowds the audible range at
         * the top), times the local duck while she speaks.
         */
        fun gainFor(volume: Int, ducked: Boolean): Float {
            val v = volume.coerceIn(0, 100) / 100f
            val g = v * v
            return if (ducked) g * LocalDuck.DUCK_GAIN else g
        }

        /**
         * Settings > Music "Music Assistant server" → (host:port, path), or
         * null for "advertise and wait" (blank or unparseable). Accepts
         * `ws://`, `http://` or a bare `host[:port][/path]`; the default port
         * is MA's 8927 and the default path `/sendspin`.
         */
        fun parseServerUrl(raw: String): Pair<String, String>? {
            var s = raw.trim()
            if (s.isEmpty()) return null
            s = s.replace(Regex("^(wss?|https?)://", RegexOption.IGNORE_CASE), "")
            val slash = s.indexOf('/')
            val authority = if (slash >= 0) s.substring(0, slash) else s
            val path = if (slash >= 0) s.substring(slash).ifEmpty { "/sendspin" } else "/sendspin"
            if (authority.isEmpty() || authority.any { it.isWhitespace() }) return null
            val hostPort = if (authority.startsWith("[")) {
                if (authority.contains("]:")) authority else "$authority:8927"
            } else if (authority.contains(':')) {
                val port = authority.substringAfterLast(':').toIntOrNull() ?: return null
                if (port !in 1..65535) return null
                authority
            } else {
                "$authority:8927"
            }
            return hostPort to (if (path == "/") "/sendspin" else path)
        }
    }
}
