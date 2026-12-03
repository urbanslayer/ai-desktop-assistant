package dev.riko.companion.hub

import org.json.JSONObject

/**
 * MA3 (docs/MUSIC_ASSISTANT.md "Round MA3"): the hub's Music Assistant
 * routes, parsed missing-field-tolerantly (an older or newer hub may add or
 * drop fields; nothing here throws on a shape change).
 */

/** One item of `GET /api/music-assistant/playlists?favorite=1`. */
data class MaPlaylist(
    /** Short opaque id the hub hands out (e.g. the library number). */
    val id: String,
    val uri: String,
    val name: String,
    val hasImage: Boolean,
) {
    /** Hub-relative cover path (only meaningful when [hasImage]). */
    val imagePath: String get() = "/api/music-assistant/playlists/${pathSegment(id)}/image"

    companion object {
        fun from(o: JSONObject) = MaPlaylist(
            id = o.optString("id"),
            uri = o.optString("uri"),
            name = o.optString("name"),
            hasImage = o.optBoolean("has_image", false),
        )
    }
}

/** One item of `GET /api/music-assistant/players`. */
data class MaPlayer(
    val entityId: String,
    val name: String,
    /** HA media_player state: playing | paused | idle | off | unavailable … */
    val state: String,
    val title: String = "",
    val artist: String = "",
    val album: String = "",
    val hasArt: Boolean = false,
    val shuffle: Boolean = false,
    val repeat: String = "",
    /** 0..1, or null when the hub doesn't know. */
    val volume: Double? = null,
    /** DB1: HA media_position (s) AT [positionUpdatedAtMs]; null = unknown. */
    val positionS: Double? = null,
    /** DB1: epoch ms of media_position_updated_at; 0 = unknown. */
    val positionUpdatedAtMs: Long = 0L,
    /** DB1: media_duration (s); null = unknown. */
    val durationS: Double? = null,
) {
    val playing: Boolean get() = state == "playing"
    val paused: Boolean get() = state == "paused"
    val usable: Boolean get() = state != "unavailable" && state != "unknown"

    /** Hub-relative art proxy path; [version] busts the tile's art cache
     *  on a track change (FastAPI ignores the extra query parameter). */
    fun artPath(version: String = ""): String =
        "/api/music-assistant/players/${pathSegment(entityId)}/art" +
            if (version.isEmpty()) "" else "?v=$version"

    companion object {
        fun from(o: JSONObject) = MaPlayer(
            entityId = o.optString("entity_id"),
            name = o.optString("name").ifBlank { o.optString("entity_id") },
            state = o.optString("state"),
            title = o.optStringOrEmpty("title"),
            artist = o.optStringOrEmpty("artist"),
            album = o.optStringOrEmpty("album"),
            hasArt = o.optBoolean("has_art", false),
            shuffle = o.optBoolean("shuffle", false),
            repeat = o.optStringOrEmpty("repeat"),
            volume = if (o.has("volume") && !o.isNull("volume")) {
                o.optDouble("volume", Double.NaN).takeIf { it.isFinite() }
            } else {
                null
            },
            positionS = optFinite(o, "position_s"),
            positionUpdatedAtMs = parseIsoMs(o.optStringOrEmpty("position_updated_at")),
            durationS = optFinite(o, "duration_s"),
        )

        private fun optFinite(o: JSONObject, key: String): Double? =
            if (o.has(key) && !o.isNull(key)) o.optDouble(key, Double.NaN).takeIf { it.isFinite() } else null

        /** HA's ISO-8601 stamp (microseconds, offset) → epoch ms; 0 = unparseable. */
        fun parseIsoMs(s: String): Long =
            if (s.isBlank()) {
                0L
            } else {
                try {
                    java.time.OffsetDateTime.parse(s).toInstant().toEpochMilli()
                } catch (e: Exception) {
                    try {
                        java.time.Instant.parse(s).toEpochMilli()
                    } catch (e2: Exception) {
                        0L
                    }
                }
            }
    }
}

/**
 * The players list plus `active`: the MA player most recently playing a
 * queue started from or moved by this client (blank = none). The contract
 * doesn't pin `active`'s JSON type, so both an entity-id string and a
 * player object (`{entity_id, …}`) are accepted.
 */
data class MaPlayers(val players: List<MaPlayer>, val active: String) {
    fun byId(entityId: String): MaPlayer? = players.firstOrNull { it.entityId == entityId }

    companion object {
        fun from(o: JSONObject): MaPlayers {
            val arr = o.optJSONArray("players")
            val players = if (arr == null) emptyList() else (0 until arr.length()).mapNotNull { i ->
                arr.optJSONObject(i)?.let(MaPlayer::from)?.takeIf { it.entityId.isNotBlank() }
            }
            val active = when (val a = if (o.isNull("active")) null else o.opt("active")) {
                is JSONObject -> a.optString("entity_id")
                is String -> a
                else -> ""
            }
            return MaPlayers(players, active.trim())
        }
    }
}

/** `{ok, line}` answer of play / transfer / control. */
data class MaResult(val ok: Boolean, val line: String) {
    companion object {
        fun from(o: JSONObject) = MaResult(
            ok = o.optBoolean("ok", true),
            line = o.optStringOrEmpty("line").ifBlank { o.optStringOrEmpty("detail") },
        )
    }
}

private fun JSONObject.optStringOrEmpty(key: String): String =
    if (!has(key) || isNull(key)) "" else optString(key).let { if (it == "null") "" else it }

/** One URL path segment, percent-encoded (ids are opaque to the app). */
internal fun pathSegment(s: String): String =
    java.net.URLEncoder.encode(s, "UTF-8").replace("+", "%20")
