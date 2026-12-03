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
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * MA2 (docs/MUSIC_ASSISTANT.md): the Show's Music Assistant player — the
 * vendored SendSpinDroid engine hosted in the kiosk process (no service, no
 * MediaSession, no notification, no audio focus: her clips must never pause
 * it, and the generic MediaWatch/IdlePlayerReaper layer never sees it).
 *
 * Connections (MA2b, [ServerLink] holds the policy; Sendspin
 * `connection.md`: one method at a time, never advertise while dialling):
 *  - first: listen on 8928 and advertise `_sendspin._tcp` over NSD, so MA's
 *    Sendspin provider can discover the Show and connect (no config);
 *  - if no server connected within ~10 s (or after any disconnect, with
 *    backoff 5 s → 60 s), withdraw the advert and DIAL the Music Assistant
 *    found on `_sendspin-server._tcp` ([ServerBrowser]); MA does not
 *    reliably re-dial a player that once left it (`another_server`);
 *  - Settings > Music "Music Assistant server" set → dial only that URL.
 * At most one server connection at a time.
 *
 * Volume: the server's player volume (0–100) becomes a gain on our own
 * AudioTrack ([gainFor]); device/system volume is never touched. While any
 * of her clips plays ([LocalDuck]) the gain drops to [LocalDuck.DUCK_GAIN]
 * of it, and comes back when the duck releases. The reported `client/state`
 * volume stays the server's own — the duck is local.
 *
 * Now playing (MA2c): metadata, the server's playback state and the
 * decoded artwork go to [InAppNowPlaying] for the dashboard tile, whose
 * transport buttons come back through [control] (the Sendspin `controller`
 * role, so they work without the hub).
 *
 * Logs go to the `Riko.music` tag on state changes and errors only.
 * Call every public method on the main thread.
 */
class SendspinPlayer(
    private val context: Context,
    private val hostFactory: () -> RikoSendspinHost,
    private val duck: LocalDuck = LocalDuck.shared,
    /** MA2c: the dashboard tile's view of this player (title/art/state). */
    private val nowStore: InAppNowPlaying = InAppNowPlaying.shared,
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

    /** Written on main; [control] may read it from the dashboard's IO thread. */
    @Volatile
    private var current: SendSpin? = null
    private var dialClient: SendSpin? = null
    private var inboundClient: SendSpin? = null
    private var inbound: InboundConnections? = null
    private var listener: SendspinWebSocketServer? = null
    private var advertiser: NsdAdvertiser? = null
    private var browser: ServerBrowser? = null
    private var link: ServerLink? = null
    private var listenPort = -1
    private var wantAdvert = false
    private var dialJob: Job? = null
    private var inboundJob: Job? = null
    private var generation = 0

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
        val l = ServerLink(
            io = LinkIo(gen, cfg, h),
            scheduler = { delayMs, block ->
                val r = Runnable { if (gen == generation) block() }
                main.postDelayed(r, delayMs)
                ServerLink.Cancellable { main.removeCallbacks(r) }
            },
        )
        link = l
        if (parseServerUrl(cfg.serverUrl) == null) {
            // Server-initiated half: a listener that only accepts while the
            // link advertises (InboundConnections stays closed otherwise).
            val server = SendspinWebSocketServer(
                onConnection = { t -> inbound?.onConnection(t, t.remoteAddress) },
            )
            listener = server
            inbound = InboundConnections(
                scope = sc,
                newClient = { newClient(cfg, h) },
                onAdmitted = { client -> main.post { if (gen == generation) onInboundAdmitted(client) } },
                lastPlaybackServerId = { null },
                storeLastPlaybackServerId = {},
            )
            advertiser = NsdAdvertiser(context) { ok ->
                if (!ok) main.post { if (gen == generation) Log.e(TAG, "NSD advertisement failed") }
            }
            sc.launch {
                val port = withContext(Dispatchers.IO) { runCatching { server.start() } }
                    .getOrElse {
                        Log.e(TAG, "cannot listen for Music Assistant: ${it.javaClass.simpleName}: ${it.message}")
                        return@launch
                    }
                if (gen != generation) {
                    withContext(Dispatchers.IO) { runCatching { server.stop() } }
                    return@launch
                }
                listenPort = port
                if (wantAdvert) advertiser?.start(cfg.name, port, SendspinWebSocketServer.DEFAULT_PATH)
            }
            // Client-initiated half: find the owner's Music Assistant.
            browser = ServerBrowser(
                context,
                onFound = { s -> if (gen == generation) link?.serverFound(s) },
                onLost = { k -> if (gen == generation) link?.serverLost(k) },
            ).also { it.start() }
        }
        l.start(cfg.name, cfg.serverUrl)
    }

    /** Tear everything down (Settings off, name change, kiosk destroyed). */
    fun stop() {
        if (config == null) return
        generation++
        config = null
        link?.stop(); link = null
        browser?.stop(); browser = null
        dialJob?.cancel(); dialJob = null
        inboundJob?.cancel(); inboundJob = null
        advertiser?.stop(); advertiser = null
        wantAdvert = false
        listenPort = -1
        inbound?.close(); inbound = null
        val l = listener
        listener = null
        val dial = dialClient
        dialClient = null
        val cur = current
        current = null
        inboundClient = null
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
        nowStore.clear()
        setStatus(STATUS_OFF)
    }

    /** What [ServerLink] asks of the real player. Main thread. */
    private inner class LinkIo(
        private val gen: Int,
        private val cfg: Config,
        private val h: RikoSendspinHost,
    ) : ServerLink.Io {
        override fun advertise(on: Boolean) {
            if (gen != generation) return
            wantAdvert = on
            if (on) {
                inbound?.open()
                if (listenPort > 0) advertiser?.start(cfg.name, listenPort, SendspinWebSocketServer.DEFAULT_PATH)
            } else {
                // spec: never advertise while using a client-initiated connection
                advertiser?.stop()
                inbound?.close()
            }
        }

        override fun dial(target: ServerLink.Target) {
            if (gen != generation) return
            val c = dialClient ?: newClient(cfg, h).also { dialClient = it }
            useClient(c)
            c.connect(target.hostPort, target.path)
            dialJob?.cancel()
            dialJob = watch(c, dialled = true)
        }

        override fun cancelDial() {
            dialJob?.cancel(); dialJob = null
            dialClient?.drop()
        }

        override fun status(line: String) {
            if (gen == generation) setStatus(line)
        }

        override fun log(line: String) {
            Log.i(TAG, line)
        }
    }

    private fun onInboundAdmitted(client: SendSpin) {
        inboundClient = client
        useClient(client)
        inboundJob?.cancel()
        inboundJob = watch(client, dialled = false)
    }

    /**
     * Follow one connection: up → [ServerLink] (which may refuse it: one
     * connection at most), ended → [ServerLink]. A watcher is started after
     * `connect()` has set `Connecting`, so the first terminal state it sees
     * belongs to this attempt (a StateFlow may skip a brief `Ready`).
     */
    private fun watch(client: SendSpin, dialled: Boolean): Job? = scope?.launch {
        val first = client.connectionState.first {
            it is TransportState.Ready || it is TransportState.Idle || it is TransportState.Failed
        }
        if (first is TransportState.Ready) {
            if (!onUp(client, dialled)) return@launch
            client.connectionState.first { it is TransportState.Idle || it is TransportState.Failed }
        } else if (first is TransportState.Failed) {
            Log.w(TAG, "connection failed: ${first.reason.javaClass.simpleName}")
        }
        val l = link ?: return@launch
        if (dialled) l.dialEnded() else l.inboundEnded()
    }

    private fun onUp(client: SendSpin, dialled: Boolean): Boolean {
        val l = link ?: return false
        val name = client.getServerName().orEmpty().ifEmpty { "Music Assistant" }
        val ok = if (dialled) l.dialConnected(name) else l.inboundConnected(name)
        if (!ok) {
            // lost the race: the other connection is the one we keep
            Log.i(TAG, "second connection to $name refused (one server at a time)")
            client.leaveForAnotherServer()
            val keep = if (dialled) inboundClient else dialClient
            if (current === client) current = keep
            engine?.client = current
            return false
        }
        if (current !== client) useClient(client)
        nowStore.setConnected(true)
        Log.i(TAG, "connected to $name as '${config?.name}' (${if (dialled) "dialled" else "server-initiated"})")
        return true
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
    }

    private fun onEnded(client: SendSpin) {
        if (client !== current) return
        engine?.endStream()
        engine?.releasePlayer()
        nowPlaying = ""
        // MA2d: a dropped connection keeps the track + cover (a reconnect
        // within the same track shows them again); stop() clears them.
        nowStore.setDisconnected()
    }

    /**
     * MA2c: a dashboard transport press (`play_pause` / `next` / `prev`)
     * as a Sendspin controller command on the live connection. False when
     * there is no connection or the server doesn't accept that command
     * right now (controller role inactive, or not in its
     * `supported_commands`) — the tile then shows an error instead of
     * pretending. Play/pause follows the server's own playback state.
     * Any thread: the library's send is thread-safe.
     */
    fun control(button: String): Boolean {
        val c = current ?: return false
        val cmd = controllerCommand(button, nowStore.snapshot.playing) ?: return false
        if (!c.canSendCommand(cmd)) {
            Log.w(TAG, "controller command '$cmd' not accepted by the server now")
            return false
        }
        c.sendCommand(cmd)
        return true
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
            if ((state == PlaybackStateType.PLAYING) != nowStore.snapshot.playing) Log.i(TAG, "server playback $state")
            engine?.applyServerPlayback(state)
            if (state == PlaybackStateType.STOPPED) nowStore.setStopped()
            else nowStore.setPlaying(state == PlaybackStateType.PLAYING)
            if (state == PlaybackStateType.PLAYING) applyGain()
        }

        override fun onMetadataUpdate(metadata: TrackMetadata, positionMs: Long) {
            val line = listOfNotNull(
                metadata.title?.ifEmpty { null },
                metadata.artist?.ifEmpty { null },
            ).joinToString(" — ")
            val title = metadata.title.orEmpty()
            val artist = metadata.artist?.ifEmpty { null } ?: metadata.albumArtist.orEmpty()
            val album = metadata.album.orEmpty()
            // DB1: the strip's lyrics clock (already extrapolated to "now" by
            // the library); null progress = the server sent none.
            val prog = metadata.progress
            main.post {
                if (client !== current) return@post
                if (line != nowPlaying) Log.i(TAG, "track: $line")
                nowPlaying = line
                nowStore.setTrack(title, artist, album)
                if (prog != null) nowStore.setProgress(positionMs, prog.trackDuration, prog.playbackSpeed)
            }
        }

        override fun onArtwork(imageData: ByteArray) {
            // Decode here (the receive thread, off main) straight to a
            // tile-sized RGB_565 bitmap; only the bitmap crosses to main, the
            // raw bytes die with this call (MA2c memory rule).
            val bmp = InAppNowPlaying.decodeArtwork(imageData)
            Log.i(TAG, "artwork ${imageData.size} B -> ${if (bmp == null) "undecodable" else "${bmp.width}x${bmp.height}"}")
            main.post { if (client === current) nowStore.setArt(bmp) }
        }

        override fun onArtworkCleared() {
            // MA2d: keep the cover for the same track (see InAppNowPlaying).
            Log.i(TAG, "artwork cleared by server")
            main.post { if (client === current) nowStore.artworkCleared() }
        }

        override fun onStreamStart(codec: String, sampleRate: Int, channels: Int, bitDepth: Int, codecHeader: ByteArray?) {
            Log.i(TAG, "stream start $codec ${sampleRate}Hz ${channels}ch ${bitDepth}bit")
            engine?.onStreamStart(codec, sampleRate, channels, bitDepth, codecHeader)
        }

        override fun onStreamClear() {
            engine?.onStreamClear()
        }

        override fun onStreamEnd() {
            // MA2d: no cover change here. MA ends the player stream on every
            // pause and resumes with a new stream/start without re-sending
            // the image, so the cover follows the track, not the stream.
            Log.i(TAG, "stream end")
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

        /**
         * Server volume (0–100) → our AudioTrack gain. Squared, so the
         * slider feels even (a linear amplitude crowds the audible range at
         * the top), times the local duck while she speaks.
         */
        /** MA2c: tile button → Sendspin controller command (null = unknown). */
        fun controllerCommand(button: String, playing: Boolean): String? = when (button) {
            "play_pause" -> if (playing) "pause" else "play"
            "next" -> "next"
            "prev" -> "previous"
            else -> null
        }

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
