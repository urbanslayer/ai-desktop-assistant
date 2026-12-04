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

    /**
     * DB1 (docs/DASHBOARD.md): the full-width info strip (timers chips +
     * lyrics + headlines ticker) replaced the Timers tile everywhere.
     */
    const val STRIP = "strip"

    /** Pre-DB1 kind name: a saved `timers=N` migrates to `strip=N`. */
    const val TIMERS = "timers"
    const val HA = "ha"

    /** Every tile kind the layout knows, in display order. */
    val KINDS = listOf(CLOCK, NOW_PLAYING, STRIP, HA)

    /** docs/ANDROID.md defaults: page 1 = clock + now playing + the strip,
     *  page 2 = Home Assistant. */
    val DEFAULTS = mapOf(CLOCK to 1, NOW_PLAYING to 1, STRIP to 1, HA to 2)

    /**
     * Parse the stored `clock=1;ha=2` text: unknown kinds and bad numbers
     * fall back to the default, every page number is clamped into 1..pages
     * (so a tile set to page 3 with only 1 page follows that page). DB1: a
     * legacy `timers=N` is read as `strip=N` (an explicit `strip=` wins).
     */
    fun parse(spec: String, pages: Int): Map<String, Int> {
        val out = KINDS.associateWith { DEFAULTS.getValue(it).coerceIn(1, pages) }.toMutableMap()
        var stripSeen = false
        spec.split(';', '\n').forEach { part ->
            val kv = part.split('=', limit = 2)
            if (kv.size != 2) return@forEach
            val key = kv[0].trim()
            val kind = if (key == TIMERS) STRIP else key
            if (kind !in KINDS) return@forEach
            if (key == TIMERS && stripSeen) return@forEach
            val p = kv[1].trim().toIntOrNull() ?: return@forEach
            out[kind] = p.coerceIn(1, pages)
            if (key == STRIP) stripSeen = true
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
     * right). DB1: the info strip is a FIXED-height row ([fixedDp]) spanning
     * the full width of row 1 — a fixed height means swapping lyric lines or
     * ticker text never changes its measured size (no page relayout); rows
     * after it share the rest by weight. The caller reserves the
     * floating-mic corner on a bottom row that is NOT the strip
     * (DashboardPage.buildLayout).
     */
    data class GridRow(val tiles: List<String>, val weight: Float, val fixedDp: Int = 0)

    /** DB1: the strip's fixed height (header-less: chips + two lyric lines). */
    const val STRIP_DP = 76

    fun gridForPage(tiles: List<String>): List<GridRow> {
        val rest = KINDS.filter { it in tiles }.toMutableList()
        val rows = mutableListOf<GridRow>()
        if (CLOCK in rest && NOW_PLAYING in rest) {
            rows += GridRow(listOf(CLOCK, NOW_PLAYING), 1.75f)
            rest -= setOf(CLOCK, NOW_PLAYING)
        }
        for (kind in rest) {
            rows += when (kind) {
                STRIP -> GridRow(listOf(kind), 0f, fixedDp = STRIP_DP)
                CLOCK -> GridRow(listOf(kind), 0.8f)
                else -> GridRow(listOf(kind), 1.05f)
            }
        }
        // A page holding ONLY fixed rows still needs something to fill it:
        // the last fixed row then sits at the top and the page stays calm.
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

/**
 * DB1 chip text: the label (≤ 14 chars) + a compact remaining time — m:ss
 * under an hour ("Pasta 4:12"), else the tile's "1h 05m" style; a due or
 * ringing timer reads "now".
 */
fun chipText(t: Timer, nowMs: Long): String {
    val label = timerLabel(t).let { if (it.length > 14) it.take(13).trimEnd() + "…" else it }
    return "$label ${chipRemaining(t.dueAtMs, nowMs, ringing = t.status == "firing")}"
}

fun chipRemaining(dueAtMs: Long, nowMs: Long, ringing: Boolean = false): String {
    if (ringing) return "now"
    if (dueAtMs <= 0) return "?"
    val delta = dueAtMs - nowMs
    if (delta <= 0) return "now"
    val s = (delta + 999) / 1000
    return if (s < 3600) "%d:%02d".format(s / 60, s % 60) else remainingText(dueAtMs, nowMs)
}

// ── DB1 info strip ──────────────────────────────────────────

/** What the strip's main lane shows (chips are independent of it). */
enum class StripMode { LYRICS, HEADLINES, EMPTY }

/** docs/DASHBOARD.md priorities 2–4 for the lane. */
fun stripMode(lyricsReady: Boolean, headlineCount: Int): StripMode = when {
    lyricsReady -> StripMode.LYRICS
    headlineCount > 0 -> StripMode.HEADLINES
    else -> StripMode.EMPTY
}

/** Index of the line showing at [posMs] (-1 = before the first line). */
fun lyricIndexAt(lines: List<dev.riko.companion.hub.LyricLine>, posMs: Long): Int {
    var lo = 0
    var hi = lines.size - 1
    var ans = -1
    while (lo <= hi) {
        val mid = (lo + hi) ushr 1
        if (lines[mid].tMs <= posMs) {
            ans = mid
            lo = mid + 1
        } else {
            hi = mid - 1
        }
    }
    return ans
}

/** ms until the line after [index] starts (null = no later line). */
fun msUntilNextLine(lines: List<dev.riko.companion.hub.LyricLine>, index: Int, posMs: Long): Long? =
    lines.getOrNull(index + 1)?.let { (it.tMs - posMs).coerceAtLeast(0L) }

/**
 * The ticker's one line: "Source · Headline" joined by a wide separator,
 * capped so a long feed list can't build a huge TextView.
 */
fun tickerText(items: List<dev.riko.companion.hub.Headline>, maxChars: Int = 3000): String {
    val sb = StringBuilder()
    for (h in items) {
        val piece = if (h.source.isBlank()) h.title else "${h.source} · ${h.title}"
        if (sb.isNotEmpty()) {
            if (sb.length + piece.length + 5 > maxChars) break
            sb.append("     ")
        }
        sb.append(piece.take(maxChars))
    }
    return sb.toString()
}

/**
 * Playback position anchor for the lyrics clock: [posMs] at [atElapsedMs]
 * (elapsedRealtime), extrapolated while [playing].
 */
data class LyricClock(
    val posMs: Long,
    val atElapsedMs: Long,
    val playing: Boolean,
    /** DB2: track length (0 = unknown → no progress bar). */
    val durationMs: Long = 0L,
    /** DB2: elapsedRealtime when the source stopped playing (-1 = unknown / playing). */
    val idleSinceMs: Long = -1L,
) {
    fun positionAt(elapsedMs: Long): Long {
        val p = if (playing) posMs + (elapsedMs - atElapsedMs).coerceAtLeast(0L) else posMs
        return if (durationMs > 0) p.coerceIn(0L, durationMs) else p.coerceAtLeast(0L)
    }

    /** DB2: progress-bar fill 0..1, or null when the duration is unknown. */
    fun fractionAt(elapsedMs: Long): Float? =
        if (durationMs <= 0) null else (positionAt(elapsedMs).toFloat() / durationMs).coerceIn(0f, 1f)
}

/**
 * MA remote player → lyrics clock: HA's position is the position AT its
 * updated stamp (wall clock); convert to an elapsedRealtime anchor.
 */
fun maLyricClock(p: dev.riko.companion.hub.MaPlayer, wallNowMs: Long, elapsedNowMs: Long): LyricClock? {
    val pos = p.positionS ?: return null
    val base = (pos * 1000).toLong()
    val since = if (p.positionUpdatedAtMs > 0 && p.playing) (wallNowMs - p.positionUpdatedAtMs).coerceAtLeast(0L) else 0L
    val durationMs = ((p.durationS ?: 0.0) * 1000).toLong().coerceAtLeast(0L)
    // DB2: HA stamps media_position_updated_at when the player pauses, so a
    // paused player's stamp is (about) when it stopped playing.
    val idleSince = if (!p.playing && p.positionUpdatedAtMs > 0) {
        elapsedNowMs - (wallNowMs - p.positionUpdatedAtMs).coerceAtLeast(0L)
    } else {
        -1L
    }
    return LyricClock(base + since, elapsedNowMs, p.playing, durationMs, idleSince)
}

/**
 * DB2 (docs/DASHBOARD.md): how long a paused source keeps its lyric line
 * on the strip before the lane falls back to headlines.
 */
const val LYRIC_PAUSE_HOLD_MS = 5 * 60_000L

/**
 * DB2: may the strip show lyrics for this source? Only while it PLAYS; a
 * pause holds the line for up to [holdMs] after it stopped ([idleSinceMs],
 * elapsedRealtime; -1 = unknown = hold), and never once the source has
 * [ended] (queue finished / player idle, transferred away, disconnected).
 */
fun lyricsAllowed(
    playing: Boolean,
    ended: Boolean,
    idleSinceMs: Long,
    nowMs: Long,
    holdMs: Long = LYRIC_PAUSE_HOLD_MS,
): Boolean = when {
    playing -> true
    ended -> false
    idleSinceMs < 0 -> true
    else -> nowMs - idleSinceMs < holdMs
}

/**
 * DB2: the in-app (Sendspin) player has ENDED when the hub's MA players
 * answer reports this Show's own player (matched by name) idle/off/standby:
 * Music Assistant keeps the last track's metadata after a queue ends, and
 * its Sendspin pause is the same `stopped` state, so the in-app snapshot
 * alone can't tell "paused" from "finished". Unknown (no answer, player not
 * listed, unavailable) = not ended.
 */
fun ownMaPlayerEnded(players: dev.riko.companion.hub.MaPlayers?, ownName: String): Boolean {
    val p = players?.players?.firstOrNull { samePlayerName(it.name, ownName) } ?: return false
    return p.state == "idle" || p.state == "off" || p.state == "standby"
}

/**
 * DB2: when the strip may ask for headlines again. While the last answer
 * was unconfigured / empty / missing, a short retry (so feeds added on the
 * hub show within ~a minute); else the hub's own refresh_s (floor 60 s).
 */
fun headlinesIntervalMs(last: dev.riko.companion.hub.Headlines?): Long =
    if (last == null || !last.configured || last.items.isEmpty()) {
        HEADLINES_RETRY_MS
    } else {
        last.refreshS.coerceAtLeast(60) * 1000L
    }

const val HEADLINES_RETRY_MS = 60_000L

// ── now playing ─────────────────────────────────────────────

/**
 * Where the tile's content (and its transport buttons) come from:
 * SENDSPIN = the in-app Music Assistant player (MA2c, controller role),
 * LOCAL = another app's media session on the Show (MediaWatch),
 * HUB = the hub's Spotify snapshot (POST /api/spotify/control),
 * MA = (MA3) a Music Assistant player the hub reports as this client's
 * `active` one — typically after the queue moved to another player (TV,
 * PC); its buttons go through POST /api/music-assistant/control.
 */
enum class NowSource { SENDSPIN, MA, LOCAL, HUB, NONE }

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

/**
 * MA3: the hub's `active` Music Assistant player for this client (from
 * GET /api/music-assistant/players), minus everything the tile doesn't use.
 * [own] = it is this Show's in-app player (matched by name), whose richer
 * in-app snapshot then wins.
 */
data class MaNow(
    val entityId: String,
    val name: String,
    val state: String,
    val title: String,
    val artist: String = "",
    val album: String = "",
    val hasArt: Boolean = false,
    val own: Boolean = false,
) {
    val playing: Boolean get() = state == "playing"
    val paused: Boolean get() = state == "paused"
}

/** Case/space-insensitive player-name match (the hub's MA1 rule). */
fun samePlayerName(a: String, b: String): Boolean {
    fun norm(s: String) = s.lowercase().filter { !it.isWhitespace() }
    return a.isNotBlank() && norm(a) == norm(b)
}

/**
 * MA3: the tile's MA layer from the players answer: the `active` player
 * while it is playing or paused (with a title), else null. [ownName] is
 * this Show's MA player name (Settings > Music).
 */
fun maNowOf(players: dev.riko.companion.hub.MaPlayers?, ownName: String): MaNow? {
    if (players == null || players.active.isBlank()) return null
    val p = players.byId(players.active) ?: return null
    if (!(p.playing || p.paused)) return null
    if (p.title.isBlank() && !p.playing) return null
    return MaNow(
        entityId = p.entityId,
        name = p.name,
        state = p.state,
        title = p.title,
        artist = p.artist,
        album = p.album,
        hasArt = p.hasArt,
        own = samePlayerName(p.name, ownName),
    )
}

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
    /** MA: the Music Assistant player entity the buttons control. */
    val entityId: String = "",
    /** MA: that player's name, shown small ("on Living room TV"). */
    val playerName: String = "",
) {
    val controlsMa: Boolean get() = source == NowSource.MA
    val controlsLocal: Boolean get() = source == NowSource.LOCAL
    val controlsHub: Boolean get() = source == NowSource.HUB
    val controlsInApp: Boolean get() = source == NowSource.SENDSPIN
}

/**
 * Source preference (docs/ANDROID.md "Music on the Show" + MA2c/MA3 in
 * docs/MUSIC_ASSISTANT.md). Anything PLAYING beats anything paused, and
 * within each band the source nearest the Show wins:
 *
 *   in-app Sendspin playing > hub MA active playing > local session playing
 *   > hub Spotify playing > MA active paused (another player) > in-app
 *   paused (with a title) > MA active paused (own) > local paused > hub
 *   paused > empty.
 *
 * MA3: after the queue moved to another player, the in-app player may
 * still hold the old title, paused — so a paused OTHER active MA player
 * beats in-app paused (the contract's "in-app isn't playing but the hub
 * reports an active MA player that is playing or paused → show it"). When
 * the active MA player IS this Show's own and the in-app player is
 * connected, the in-app snapshot (bitmap art, controller role) wins.
 *
 * A paused source still owns its controls (so play resumes the right
 * player). The in-app player counts only while connected; paused needs a
 * title (an empty connected player is "nothing playing"). An empty hub
 * snapshot is "nothing playing", never a fabricated title.
 */
fun chooseNowPlaying(
    local: LocalMedia?,
    hub: SpotifyNow?,
    inApp: InAppMedia? = null,
    ma: MaNow? = null,
): NowPlaying {
    val app = inApp?.takeIf { it.connected }
    // The in-app player already shows its own MA player.
    val maUse = ma?.takeIf { !(it.own && app != null) }
    fun maNow(m: MaNow) = NowPlaying(
        NowSource.MA, m.title, m.artist, m.playing,
        artUrl = if (m.hasArt) {
            dev.riko.companion.hub.MaPlayer(m.entityId, m.name, m.state)
                .artPath(artVersion(m.title, m.artist))
        } else {
            ""
        },
        album = m.album,
        entityId = m.entityId,
        playerName = m.name,
    )
    val localKnown = local != null && (local.title.isNotBlank() || local.playing)
    val hubKnown = hub != null && hub.track.isNotBlank()
    val appIdle = app != null && !app.playing && app.title.isNotBlank()
    val localIdle = local != null && !local.playing && local.title.isNotBlank()
    val hubIdle = hub != null && !hub.playing && hub.track.isBlank()
    return when {
        app != null && app.playing ->
            NowPlaying(NowSource.SENDSPIN, app.title, app.artist, true, album = app.album)
        maUse != null && maUse.playing -> maNow(maUse)
        local != null && local.playing && localKnown ->
            NowPlaying(NowSource.LOCAL, local.title, local.artist, true)
        hub != null && hub.playing && hubKnown ->
            NowPlaying(NowSource.HUB, hub.track, hub.artists, true, hub.artUrl)
        maUse != null && !maUse.own -> maNow(maUse)
        appIdle ->
            NowPlaying(NowSource.SENDSPIN, app!!.title, app.artist, false, album = app.album)
        maUse != null -> maNow(maUse)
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

/** MA3: art-cache version for a track (the art URL changes with the track). */
fun artVersion(title: String, artist: String): String =
    Integer.toHexString("$title\u0000$artist".hashCode())

/**
 * MA3: hub control action (POST /api/music-assistant/control) for a tile
 * button on an MA player. play/pause is explicit from what the tile shows,
 * so a stale tile never toggles the wrong way twice.
 */
fun maActionFor(button: String, playing: Boolean): String? = when (button) {
    "play_pause" -> if (playing) "pause" else "play"
    "next" -> "next"
    "prev" -> "previous"
    else -> null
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
