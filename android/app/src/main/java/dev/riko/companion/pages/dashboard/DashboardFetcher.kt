package dev.riko.companion.pages.dashboard

import android.content.Context
import android.graphics.Bitmap
import dev.riko.companion.Riko
import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.media.MediaWatch
import dev.riko.companion.music.InAppNowPlaying

/** HA is up from the hub's view but down/unconfigured (tile: offline line). */
class HaOfflineException : Exception("home assistant offline")

/**
 * Everything the dashboard pages fetch — an interface so the Robolectric
 * tests drive the poll loop with a fake and count calls (the "polling stops
 * while hidden" rule), while the app runs the hub-backed one.
 * All methods block; the page only calls them on an IO thread — except the
 * in-app (MA2c) ones, which only read a volatile snapshot and are called on
 * main.
 */
interface DashboardFetcher {
    fun timers(): List<Timer>

    /** A6 layer 2: this device's media session (null = nothing / no grant). */
    fun localMedia(): LocalMedia?

    /** A6 layer 1: the hub's Spotify snapshot (null = not connected/back-off). */
    fun spotifyNow(): SpotifyNow?

    /** MA2c layer 0: the in-app Music Assistant player (null = not connected). */
    fun inAppMedia(): InAppMedia?

    /** MA2c: the in-app player's current artwork, already tile-sized. */
    fun inAppArt(): Bitmap?

    /**
     * MA2c: call [listener] on the main thread whenever the in-app player's
     * track, state or art changes (a track skip shows at once instead of on
     * the next poll). Returns the unsubscribe call.
     */
    fun watchInApp(listener: () -> Unit): () -> Unit

    /**
     * Pinned HA entities as tiles. null = nothing pinned yet (pin hint);
     * throws [HaOfflineException] when the hub can't reach HA and
     * [HubException] for hub-side failures (docs/API.md "Dashboard").
     */
    fun haTiles(): List<HaTile>?

    /** One whitelisted action (hub/dashboard.py DOMAIN_ACTIONS); fresh tile. */
    fun haAction(entityId: String, action: String): HaTile

    /**
     * Transport press for the tile's current [source]: the in-app player's
     * controller commands, the local session, or the hub's Spotify routes.
     * [playing] is what the tile shows (play/pause picks play or pause).
     */
    fun controlNowPlaying(button: String, source: NowSource, playing: Boolean)

    /** Tile artwork bytes (hub picture route or the external art URL). */
    fun fetchPicture(pathOrUrl: String): ByteArray?

    // ── MA3 (docs/MUSIC_ASSISTANT.md "MA3 Android") — defaults keep older
    //    fakes compiling; the hub-backed fetcher implements all of them. ──

    /**
     * GET /api/music-assistant/players for this client. null = the hub has
     * no such route (older hub) or no Music Assistant; throws [HubException]
     * for other hub failures.
     */
    fun maPlayers(): dev.riko.companion.hub.MaPlayers? = null

    /** This Show's own MA player name (Settings > Music). */
    fun maOwnName(): String = ""

    /** POST /api/music-assistant/control for the tile's MA player. */
    fun maControl(entityId: String, action: String): dev.riko.companion.hub.MaResult =
        throw UnsupportedOperationException("no Music Assistant control")

    /** POST /api/music-assistant/transfer: move the queue to [toEntityId]. */
    fun maTransfer(toEntityId: String, fromEntityId: String?): dev.riko.companion.hub.MaResult =
        throw UnsupportedOperationException("no Music Assistant transfer")

    // ── DB1 info strip (docs/DASHBOARD.md) — defaults = an older hub ──

    /** GET /api/dashboard/headlines; null = the hub has no such route. */
    fun headlines(): dev.riko.companion.hub.Headlines? = null

    /** GET /api/dashboard/lyrics; null = the hub has no such route. */
    fun lyrics(title: String, artist: String, album: String, durationS: Double): dev.riko.companion.hub.Lyrics? = null

    /** DELETE /api/timers/{id} (the chip tap = stop). */
    fun cancelTimer(id: Int) {}

    /** The in-app player's lyrics clock (null = no position known). */
    fun inAppLyricClock(): LyricClock? = null

    /** Main-thread callback on every new in-app position anchor. */
    fun watchInAppProgress(listener: () -> Unit): () -> Unit = {}
}

class HubDashboardFetcher(
    private val context: Context,
    private val inApp: InAppNowPlaying = InAppNowPlaying.shared,
) : DashboardFetcher {
    // Same per-call client as KioskSession (settings may change at any time).
    private fun hub(): HubClient = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }

    override fun timers(): List<Timer> = hub().timers()

    override fun localMedia(): LocalMedia? = MediaWatch.refreshNow(context)

    override fun spotifyNow(): SpotifyNow? = hub().spotifyNowPlaying()

    override fun inAppMedia(): InAppMedia? = inAppMediaOf(inApp.snapshot)

    override fun inAppArt(): Bitmap? = inApp.snapshot.art

    override fun watchInApp(listener: () -> Unit): () -> Unit {
        inApp.addListener(listener)
        return { inApp.removeListener(listener) }
    }

    override fun haTiles(): List<HaTile>? {
        val status = hub().dashboardHaStatus()
        if (!status.configured || !status.reachable) throw HaOfflineException()
        val states = try {
            hub().dashboardHaStates()
        } catch (e: HubException) {
            // 502/503 on the proxy means HA itself is the problem.
            if (e.httpCode == 502 || e.httpCode == 503) throw HaOfflineException() else throw e
        }
        if (states.isEmpty()) return null
        return states.map(::haTile)
    }

    override fun haAction(entityId: String, action: String): HaTile =
        haTile(hub().dashboardHaAction(entityId, action))

    override fun controlNowPlaying(button: String, source: NowSource, playing: Boolean) {
        if (source == NowSource.SENDSPIN) {
            // MA2c: the Sendspin controller role on our own connection — no
            // hub needed. (The hub's /api/spotify/control has no device
            // argument, so it can't reach Music Assistant: no hub fallback.)
            val ok = Riko.musicPlayerAllowed && Riko.sendspin.control(button)
            if (!ok) throw Exception("music assistant control unavailable")
        } else if (source == NowSource.LOCAL) {
            // T2: without the listener grant (or a live MediaController) the
            // AudioManager media-key route still drives the active session —
            // play/pause/next/previous need no permission at all.
            if (!MediaWatch.transport(button) &&
                !dev.riko.companion.music.MediaKeys.dispatch(context, button)
            ) throw Exception("no local media session")
        } else {
            spotifyActionFor(button)?.let { hub().spotifyControl(it) }
        }
    }

    override fun fetchPicture(pathOrUrl: String): ByteArray? =
        if (pathOrUrl.startsWith("/api/music-assistant/")) {
            // MA3 art proxy: bounded read; failures reach the page's log.
            hub().fetchImage(pathOrUrl)
        } else {
            runCatching { hub().fetchBytes(pathOrUrl) }.getOrNull()
        }

    /** MA3: an older hub answers 404 — remember that for a while instead of
     *  asking on every poll (and log it once). */
    private var maUnsupportedUntil = -1L

    override fun maPlayers(): dev.riko.companion.hub.MaPlayers? {
        val now = android.os.SystemClock.elapsedRealtime()
        if (maUnsupportedUntil >= 0 && now < maUnsupportedUntil) return null
        val client = hub()
        if (!client.configured) return null
        return try {
            client.maPlayers(dev.riko.companion.core.ClientId.ensure(Riko.settings)).also {
                maUnsupportedUntil = -1L
            }
        } catch (e: HubException) {
            if (e.httpCode == 404 || e.httpCode == 503) {
                if (maUnsupportedUntil < 0) {
                    android.util.Log.i("Riko.music", "hub has no Music Assistant players (${e.httpCode}); retry in 5 min")
                }
                maUnsupportedUntil = now + MA_UNSUPPORTED_RETRY_MS
                null
            } else {
                throw e
            }
        }
    }

    override fun maOwnName(): String = Riko.settings.maPlayerName

    override fun maControl(entityId: String, action: String): dev.riko.companion.hub.MaResult =
        hub().maControl(entityId, action, clientId = dev.riko.companion.core.ClientId.ensure(Riko.settings))

    override fun maTransfer(toEntityId: String, fromEntityId: String?): dev.riko.companion.hub.MaResult =
        hub().maTransfer(toEntityId, fromEntityId, dev.riko.companion.core.ClientId.ensure(Riko.settings))

    /** DB1: an older hub 404s the strip routes — ask again in 5 min. */
    private var stripUnsupportedUntil = -1L

    private fun <T> stripCall(block: (HubClient) -> T): T? {
        val now = android.os.SystemClock.elapsedRealtime()
        if (stripUnsupportedUntil >= 0 && now < stripUnsupportedUntil) return null
        val client = hub()
        if (!client.configured) return null
        return try {
            block(client).also { stripUnsupportedUntil = -1L }
        } catch (e: HubException) {
            if (e.httpCode == 404) {
                if (stripUnsupportedUntil < 0) {
                    android.util.Log.i("Riko.strip", "hub has no dashboard strip routes (404); retry in 5 min")
                }
                stripUnsupportedUntil = now + MA_UNSUPPORTED_RETRY_MS
                null
            } else {
                throw e
            }
        }
    }

    override fun headlines(): dev.riko.companion.hub.Headlines? = stripCall { it.headlines() }

    override fun lyrics(title: String, artist: String, album: String, durationS: Double): dev.riko.companion.hub.Lyrics? =
        stripCall { it.lyrics(title, artist, album, durationS) }

    override fun cancelTimer(id: Int) {
        hub().cancelTimer(id)
    }

    override fun inAppLyricClock(): LyricClock? {
        val p = inApp.progress ?: return null
        val s = inApp.snapshot
        if (!s.connected) return null
        val now = inApp.clockMs()
        return LyricClock(p.positionAt(now, s.playing), now, s.playing, p.durationMs, if (s.playing) -1L else inApp.idleSinceMs)
    }

    override fun watchInAppProgress(listener: () -> Unit): () -> Unit {
        inApp.addProgressListener(listener)
        return { inApp.removeProgressListener(listener) }
    }

    companion object {
        const val MA_UNSUPPORTED_RETRY_MS = 5 * 60_000L
    }
}

/** MA2c: store snapshot → the pure model (null while not connected). */
internal fun inAppMediaOf(s: InAppNowPlaying.Snapshot): InAppMedia? =
    if (!s.connected) null else InAppMedia(s.title, s.artist, s.album, s.playing, connected = true)
