package dev.riko.companion.pages.dashboard

import dev.riko.companion.hub.HaEntity
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer

/**
 * Pure A6 dashboard logic (docs/ANDROID.md "Dashboard widgets"): which tile
 * sits on which page, timer remaining-time text, the now-playing source
 * preference (in-app Music Assistant player vs local media session vs the
 * hub's Spotify snapshot) and the
 * Home Assistant state → tile mapping. No Android imports on purpose, so the
 * whole mapping table runs on the plain JVM against the real hub fixture
 * shapes (tests/fixtures/ha_states_dashboard.json via the W1 whitelist).
 */

// ── tile layout (Settings > Dashboard) ──────────────────────

object TileLayout {
    const val CLOCK = "clock"
    const val NOW_PLAYING = "now_playing"
    const val TIMERS = "timers"
    const val HA = "ha"

    /** Every tile kind the layout knows, in display order. */
    val KINDS = listOf(CLOCK, NOW_PLAYING, TIMERS, HA)

    /** docs/ANDROID.md defaults: page 1 = clock + now playing + timers,
     *  page 2 = Home Assistant. */
    val DEFAULTS = mapOf(CLOCK to 1, NOW_PLAYING to 1, TIMERS to 1, HA to 2)

    /**
     * Parse the stored `clock=1;ha=2` text: unknown kinds and bad numbers
     * fall back to the default, every page number is clamped into 1..pages
     * (so a tile set to page 3 with only 1 page follows that page).
     */
    fun parse(spec: String, pages: Int): Map<String, Int> {
        val out = KINDS.associateWith { DEFAULTS.getValue(it).coerceIn(1, pages) }.toMutableMap()
        spec.split(';', '\n').forEach { part ->
            val kv = part.split('=', limit = 2)
            if (kv.size == 2 && kv[0].trim() in KINDS) {
                val p = kv[1].trim().toIntOrNull()
                if (p != null) out[kv[0].trim()] = p.coerceIn(1, pages)
            }
        }
        return out
    }

    fun format(pagesByKind: Map<String, Int>): String =
        KINDS.filter { it in pagesByKind }
            .joinToString(";") { "$it=${pagesByKind[it]}" }

    /** The tiles of one page, in KINDS order. */
    fun tilesForPage(layout: Map<String, Int>, page: Int): List<String> =
        KINDS.filter { layout[it] == page }

    /**
     * A6b no-scroll grid plan (device review): rows top-to-bottom, each row a
     * side-by-side list; [weight] sizes the row against the page height.
     * Clock + Now playing share the tall top row (clock left, now playing
     * right — the old stacked column clipped the transport buttons); the
     * short Timers strip stays compact so the grid fills the taller A6c
     * pager (content column down to the slim dots row) without stretching
     * one-line tiles. The caller reserves the floating-mic corner on the
     * bottom row (DashboardPage.buildLayout) — the weights know nothing
     * about it.
     */
    data class GridRow(val tiles: List<String>, val weight: Float)

    fun gridForPage(tiles: List<String>): List<GridRow> {
        val rest = KINDS.filter { it in tiles }.toMutableList()
        val rows = mutableListOf<GridRow>()
        if (CLOCK in rest && NOW_PLAYING in rest) {
            rows += GridRow(listOf(CLOCK, NOW_PLAYING), 1.75f)
            rest -= setOf(CLOCK, NOW_PLAYING)
        }
        for (kind in rest) {
            val weight = when (kind) {
                // 0.8 keeps the strip tall enough for its header + ~4 body
                // rows at 480 px (0.5 clipped 'No timers' on the device).
                TIMERS -> 0.8f
                CLOCK -> 0.8f
                else -> 1.05f
            }
            rows += GridRow(listOf(kind), weight)
        }
        return rows
    }
}

// ── timers ──────────────────────────────────────────────────

/**
 * Remaining-time text for a running timer (tile + tests): "45s", "12m",
 * "3h 05m", "2d 4h"; a due/past timer reads "now". `dueAtMs == 0` (no
 * parseable due_at) shows "?".
 */
fun remainingText(dueAtMs: Long, nowMs: Long): String {
    if (dueAtMs <= 0) return "?"
    val delta = dueAtMs - nowMs
    if (delta <= 0) return "now"
    val s = delta / 1000
    return when {
        s < 60 -> "${s}s"
        s < 3600 -> "${s / 60}m"
        s < 86_400 -> "%dh %02dm".format(s / 3600, (s % 3600) / 60)
        else -> "${s / 86_400}d ${s % 86_400 / 3600}h"
    }
}

/** The timers worth showing: still pending or firing (docs/API.md statuses). */
fun visibleTimers(timers: List<Timer>): List<Timer> =
    timers.filter { it.status == "pending" || it.status == "firing" }

/** Tile line for one timer: its label, or the prompt when it has none. */
fun timerLabel(t: Timer): String =
    t.label.ifBlank { t.prompt.trim().split("\n").firstOrNull() ?: "" }.ifBlank { "timer ${t.id}" }

// ── now playing ─────────────────────────────────────────────

/**
 * Where the tile's content (and its transport buttons) come from:
 * SENDSPIN = the in-app Music Assistant player (MA2c, controller role),
 * LOCAL = another app's media session on the Show (MediaWatch),
 * HUB = the hub's Spotify snapshot (POST /api/spotify/control).
 */
enum class NowSource { SENDSPIN, LOCAL, HUB, NONE }

/**
 * One layer of docs/ANDROID.md "Music on the Show": layer 2 is whatever
 * plays ON the Show (MediaWatch), layer 1 the hub's Spotify snapshot.
 */
data class LocalMedia(
    val title: String,
    val artist: String,
    val playing: Boolean,
    val packageName: String,
)

/**
 * MA2c: the in-app Sendspin player's track (music.InAppNowPlaying, minus
 * the bitmap so this file stays Android-free). [playing] is the server's
 * group playback state; [connected] false = no Music Assistant connection.
 */
data class InAppMedia(
    val title: String,
    val artist: String,
    val album: String = "",
    val playing: Boolean,
    val connected: Boolean = true,
)

/** What the tile renders, plus where its control buttons go. */
data class NowPlaying(
    val source: NowSource,
    val title: String = "",
    val artist: String = "",
    val playing: Boolean = false,
    /** HUB art (hub/external URL); SENDSPIN art is a bitmap, never a URL. */
    val artUrl: String = "",
    /** For the idle state: the hub's last device name, shown small (may be blank). */
    val idleDevice: String = "",
    /** SENDSPIN: the album, when the server sent one (small line). */
    val album: String = "",
) {
    val controlsLocal: Boolean get() = source == NowSource.LOCAL
    val controlsHub: Boolean get() = source == NowSource.HUB
    val controlsInApp: Boolean get() = source == NowSource.SENDSPIN
}

/**
 * Source preference (docs/ANDROID.md "Music on the Show" + MA2c in
 * docs/MUSIC_ASSISTANT.md). Anything PLAYING beats anything paused, and
 * within each band the source nearest the Show wins:
 *
 *   in-app Sendspin playing > local session playing > hub Spotify playing
 *   > in-app paused (with a title) > local paused > hub paused > empty.
 *
 * A paused source still owns its controls (so play resumes the right
 * player). The in-app player counts only while connected; paused needs a
 * title (an empty connected player is "nothing playing"). An empty hub
 * snapshot is "nothing playing", never a fabricated title.
 */
fun chooseNowPlaying(local: LocalMedia?, hub: SpotifyNow?, inApp: InAppMedia? = null): NowPlaying {
    val app = inApp?.takeIf { it.connected }
    val localKnown = local != null && (local.title.isNotBlank() || local.playing)
    val hubKnown = hub != null && hub.track.isNotBlank()
    val appIdle = app != null && !app.playing && app.title.isNotBlank()
    val localIdle = local != null && !local.playing && local.title.isNotBlank()
    val hubIdle = hub != null && !hub.playing && hub.track.isBlank()
    return when {
        app != null && app.playing ->
            NowPlaying(NowSource.SENDSPIN, app.title, app.artist, true, album = app.album)
        local != null && local.playing && localKnown ->
            NowPlaying(NowSource.LOCAL, local.title, local.artist, true)
        hub != null && hub.playing && hubKnown ->
            NowPlaying(NowSource.HUB, hub.track, hub.artists, true, hub.artUrl)
        appIdle ->
            NowPlaying(NowSource.SENDSPIN, app!!.title, app.artist, false, album = app.album)
        localIdle ->
            NowPlaying(NowSource.LOCAL, local!!.title, local.artist, false)
        // A6b device review: an empty hub snapshot (nothing playing, no track,
        // no device — the live shape of GET /api/spotify/now-playing when idle)
        // is "nothing playing", NOT a fabricated "Spotify" title. The device
        // name (when the hub knows one) rides along for the small idle line.
        hubIdle -> NowPlaying(NowSource.NONE, idleDevice = hub!!.device)
        hubKnown -> NowPlaying(NowSource.HUB, hub!!.track, hub.artists, false, hub.artUrl)
        else -> NowPlaying(NowSource.NONE)
    }
}

/** Spotify control action for a transport button press. */
fun spotifyActionFor(button: String): String? = when (button) {
    "play_pause" -> "toggle"
    "next" -> "next"
    "prev" -> "previous"
    else -> null
}

// ── Home Assistant tiles ────────────────────────────────────

/**
 * One dashboard tile built from a pinned entity item. `enabled` is false for
 * `unavailable`/`unknown` states (HA can't act on those; the tile greys out
 * and only shows the state text).
 */
sealed class HaTile {
    abstract val entityId: String
    abstract val name: String
    abstract val stateText: String
    open val enabled: Boolean get() = true

    /** light / switch / fan / input_boolean — one toggle. */
    data class Toggle(
        override val entityId: String,
        override val name: String,
        val on: Boolean,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** scene / script — a single "Run" press (turn_on). */
    data class Run(
        override val entityId: String,
        override val name: String,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** sensor / binary_sensor — value + unit, read-only. */
    data class Sensor(
        override val entityId: String,
        override val name: String,
        /** value + unit joined, or the plain state when there is no unit. */
        val value: String,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** climate — current + target, read-only on the Show. */
    data class Climate(
        override val entityId: String,
        override val name: String,
        val current: String,
        val target: String,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** cover — open / close / stop + position. */
    data class Cover(
        override val entityId: String,
        override val name: String,
        val position: Int?,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** media_player — title/artist + proxied picture + transport. */
    data class Media(
        override val entityId: String,
        override val name: String,
        val title: String,
        val artist: String,
        val picturePath: String,
        val playing: Boolean,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** weather — temperature + humidity, read-only. */
    data class Weather(
        override val entityId: String,
        override val name: String,
        val temperature: String,
        val humidity: String,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()

    /** Anything else: name + state, no controls. */
    data class Other(
        override val entityId: String,
        override val name: String,
        override val stateText: String,
        override val enabled: Boolean = true,
    ) : HaTile()
}

private val DEAD_STATES = setOf("unavailable", "unknown")

/**
 * Map one hub tile item (docs/API.md "Dashboard", attrs already whitelisted
 * per domain) to a tile. The attribute names here mirror hub/dashboard.py's
 * ATTR_WHITELIST exactly — the unit tests feed real fixture shapes.
 */
fun haTile(e: HaEntity): HaTile {
    val dead = e.state in DEAD_STATES
    val base = e.state.ifEmpty { "unknown" }
    val attrs = e.attrs
    fun attrStr(key: String): String? =
        if (attrs.isNull(key)) null else attrs.opt(key)?.toString()?.takeIf { it.isNotBlank() && it != "null" }

    if (dead) {
        return when (e.domain) {
            "sensor", "binary_sensor" -> HaTile.Sensor(e.entityId, e.name, "—", base, enabled = false)
            else -> HaTile.Other(e.entityId, e.name, base, enabled = false)
        }
    }
    return when (e.domain) {
        "light", "switch", "fan", "input_boolean" ->
            HaTile.Toggle(e.entityId, e.name, on = e.state == "on", stateText = base)

        "scene", "script" ->
            HaTile.Run(e.entityId, e.name, stateText = base)

        "sensor", "binary_sensor" -> {
            val unit = attrStr("unit_of_measurement").orEmpty()
            val numeric = e.state.toFloatOrNull() != null
            val value = if (numeric && unit.isNotEmpty()) "${e.state} $unit" else e.state
            HaTile.Sensor(e.entityId, e.name, value, base)
        }

        "climate" -> HaTile.Climate(
            entityId = e.entityId,
            name = e.name,
            current = attrStr("current_temperature") ?: "—",
            target = attrStr("temperature") ?: "—",
            stateText = base,
        )

        "cover" -> HaTile.Cover(
            entityId = e.entityId,
            name = e.name,
            position = attrs.optInt("current_position", -1).takeIf { it >= 0 },
            stateText = base,
        )

        "media_player" -> HaTile.Media(
            entityId = e.entityId,
            name = e.name,
            title = attrStr("media_title") ?: base,
            artist = attrStr("media_artist").orEmpty(),
            picturePath = attrStr("entity_picture").orEmpty(),
            playing = e.state == "playing",
            stateText = base,
        )

        "weather" -> HaTile.Weather(
            entityId = e.entityId,
            name = e.name,
            temperature = attrStr("temperature") ?: "—",
            humidity = attrStr("humidity") ?: "—",
            stateText = base,
        )

        else -> HaTile.Other(e.entityId, e.name, base)
    }
}
