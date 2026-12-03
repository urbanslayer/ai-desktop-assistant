package dev.riko.companion.hub

import org.json.JSONObject

/**
 * Round DB1 (docs/DASHBOARD.md, docs/API.md "Dashboard info strip"): the
 * wire shapes the dashboard strip reads from the hub.
 */

/** One headline of GET /api/dashboard/headlines. */
data class Headline(val source: String, val title: String)

/**
 * GET /api/dashboard/headlines. [configured] false = the owner set no feeds
 * (the strip shows the hub-page hint); [refreshS] = how often asking again
 * is useful (the hub re-reads its feeds no more often).
 */
data class Headlines(
    val items: List<Headline>,
    val configured: Boolean,
    val refreshS: Int = 900,
) {
    companion object {
        fun from(o: JSONObject): Headlines {
            val arr = o.optJSONArray("items")
            val items = if (arr == null) {
                emptyList()
            } else {
                (0 until arr.length()).mapNotNull { i ->
                    arr.optJSONObject(i)?.let {
                        val title = it.optString("title").trim()
                        if (title.isEmpty()) null else Headline(it.optString("source").trim(), title)
                    }
                }
            }
            return Headlines(items, o.optBoolean("configured", items.isNotEmpty()), o.optInt("refresh_s", 900))
        }
    }
}

/** One synced lyric line: shown from [tMs] into the track. */
data class LyricLine(val tMs: Long, val line: String)

/** GET /api/dashboard/lyrics. Only [synced] lines count as "found". */
data class Lyrics(
    val found: Boolean,
    val instrumental: Boolean,
    val synced: List<LyricLine>,
) {
    val usable: Boolean get() = found && !instrumental && synced.isNotEmpty()

    companion object {
        val NONE = Lyrics(false, false, emptyList())

        fun from(o: JSONObject): Lyrics {
            val arr = o.optJSONArray("synced")
            val lines = if (arr == null) {
                emptyList()
            } else {
                (0 until arr.length()).mapNotNull { i ->
                    arr.optJSONObject(i)?.let { LyricLine(it.optLong("t_ms", 0L), it.optString("line")) }
                }.sortedBy { it.tMs }
            }
            return Lyrics(o.optBoolean("found", false), o.optBoolean("instrumental", false), lines)
        }
    }
}
