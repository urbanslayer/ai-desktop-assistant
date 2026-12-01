package dev.riko.companion.pages.dashboard

import android.content.Context
import dev.riko.companion.Riko
import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.media.MediaWatch

/** HA is up from the hub's view but down/unconfigured (tile: offline line). */
class HaOfflineException : Exception("home assistant offline")

/**
 * Everything the dashboard pages fetch — an interface so the Robolectric
 * tests drive the poll loop with a fake and count calls (the "polling stops
 * while hidden" rule), while the app runs the hub-backed one.
 * All methods block; the page only calls them on an IO thread.
 */
interface DashboardFetcher {
    fun timers(): List<Timer>

    /** A6 layer 2: this device's media session (null = nothing / no grant). */
    fun localMedia(): LocalMedia?

    /** A6 layer 1: the hub's Spotify snapshot (null = not connected/back-off). */
    fun spotifyNow(): SpotifyNow?

    /**
     * Pinned HA entities as tiles. null = nothing pinned yet (pin hint);
     * throws [HaOfflineException] when the hub can't reach HA and
     * [HubException] for hub-side failures (docs/API.md "Dashboard").
     */
    fun haTiles(): List<HaTile>?

    /** One whitelisted action (hub/dashboard.py DOMAIN_ACTIONS); fresh tile. */
    fun haAction(entityId: String, action: String): HaTile

    /** Transport press: the local session or the hub's Spotify routes. */
    fun controlNowPlaying(button: String, local: Boolean)

    /** Tile artwork bytes (hub picture route or the external art URL). */
    fun fetchPicture(pathOrUrl: String): ByteArray?
}

class HubDashboardFetcher(private val context: Context) : DashboardFetcher {
    // Same per-call client as KioskSession (settings may change at any time).
    private fun hub(): HubClient = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }

    override fun timers(): List<Timer> = hub().timers()

    override fun localMedia(): LocalMedia? = MediaWatch.refreshNow(context)

    override fun spotifyNow(): SpotifyNow? = hub().spotifyNowPlaying()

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

    override fun controlNowPlaying(button: String, local: Boolean) {
        if (local) {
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
        runCatching { hub().fetchBytes(pathOrUrl) }.getOrNull()
}
