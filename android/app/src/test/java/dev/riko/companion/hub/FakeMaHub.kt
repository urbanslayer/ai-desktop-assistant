package dev.riko.companion.hub

import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.json.JSONArray
import org.json.JSONObject

/**
 * MA3 fake hub, built from the contract's route shapes
 * (docs/MUSIC_ASSISTANT.md "MA3 hub") and the reviewer's live capture
 * (7 favourite playlists, `library://playlist/<n>` uris). It enforces the
 * bearer key, records every request, and refuses what the real hub
 * refuses (unknown playlist ids, non-MA entities, uris outside the list).
 *
 * Contract-built: replace the shapes with a real capture once the MA3 hub
 * routes are deployed.
 */
class FakeMaHub(private val key: String = "test-key") : Dispatcher() {
    val requests = mutableListOf<RecordedRequest>()
    val bodies = mutableListOf<Pair<String, JSONObject>>()

    var playlists = (1..7).map { n ->
        JSONObject().put("id", "$n").put("uri", "library://playlist/$n").put("name", "Favourite $n")
            .put("has_image", n != 7)
    }

    val players = mutableListOf(
        player("media_player.riko_show", "Riko Show", "playing", "Lion", "May'n"),
        player("media_player.living_room_tv", "Living room TV", "idle"),
        player("media_player.kitchen", "Kitchen", "unavailable"),
    )

    /** `active` as the contract leaves it open: a string or an object. */
    var activeAsObject = false
    var active = "media_player.riko_show"

    /** Bytes served for covers/art (a real tiny PNG by default). */
    var imageBytes: ByteArray = PNG_1X1
    var imageType = "image/png"

    /** Routes answer 404 like an older hub without MA3. */
    var oldHub = false

    companion object {
        fun player(id: String, name: String, state: String, title: String = "", artist: String = "") =
            JSONObject().put("entity_id", id).put("name", name).put("state", state)
                .put("title", title).put("artist", artist).put("album", "")
                .put("has_art", title.isNotEmpty()).put("shuffle", false).put("repeat", "off")
                .put("volume", 0.15)

        /** 1x1 opaque PNG. */
        val PNG_1X1: ByteArray = java.util.Base64.getDecoder().decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
        )
    }

    private fun json(o: Any, code: Int = 200) =
        MockResponse().setResponseCode(code).setHeader("Content-Type", "application/json").setBody(o.toString())

    private fun detail(code: Int, text: String) = json(JSONObject().put("detail", text), code)

    override fun dispatch(request: RecordedRequest): MockResponse {
        requests += request
        if (request.getHeader("Authorization") != "Bearer $key") return detail(401, "bad key")
        val url = request.requestUrl!!
        val path = url.encodedPath
        if (!path.startsWith("/api/music-assistant/")) return detail(404, "Not Found")
        if (oldHub) return detail(404, "Not Found")
        val body = request.body.readUtf8().let { if (it.isBlank()) JSONObject() else JSONObject(it) }
        if (request.method == "POST") bodies += path to body
        val segs = path.removePrefix("/api/music-assistant/").split("/")
        return when {
            request.method == "GET" && segs == listOf("playlists") ->
                json(JSONObject().put("playlists", JSONArray(playlists)))

            request.method == "GET" && segs.size == 3 && segs[0] == "playlists" && segs[2] == "image" -> {
                val p = playlists.firstOrNull { it.getString("id") == segs[1] }
                    ?: return detail(404, "unknown playlist")
                if (!p.getBoolean("has_image")) return detail(404, "no image")
                MockResponse().setResponseCode(200).setHeader("Content-Type", imageType)
                    .setBody(Buffer().write(imageBytes))
            }

            request.method == "POST" && segs == listOf("play") -> {
                val id = body.optString("playlist_id")
                val p = playlists.firstOrNull { it.getString("id") == id }
                    ?: return detail(404, "not a favourite playlist")
                val shuffled = body.optBoolean("shuffle", false)
                active = "media_player.riko_show"
                json(
                    JSONObject().put("ok", true).put(
                        "line",
                        "Playing your playlist “${p.getString("name")}” on Riko Show" + if (shuffled) ", shuffled" else "",
                    ),
                )
            }

            request.method == "GET" && segs == listOf("players") -> {
                val o = JSONObject().put("players", JSONArray(players))
                o.put("active", if (activeAsObject) JSONObject().put("entity_id", active) else active)
                json(o)
            }

            request.method == "GET" && segs.size == 3 && segs[0] == "players" && segs[2] == "art" -> {
                if (players.none { it.getString("entity_id") == segs[1] }) return detail(404, "not an MA player")
                MockResponse().setResponseCode(200).setHeader("Content-Type", imageType)
                    .setBody(Buffer().write(imageBytes))
            }

            request.method == "POST" && segs == listOf("transfer") -> {
                val to = body.optString("to_entity_id")
                val target = players.firstOrNull { it.getString("entity_id") == to }
                    ?: return detail(404, "not an MA player")
                val from = body.optString("from_entity_id").ifBlank { "media_player.riko_show" }
                val src = players.first { it.getString("entity_id") == from }
                target.put("state", "playing").put("title", src.optString("title")).put("artist", src.optString("artist"))
                src.put("state", "idle")
                active = to
                json(JSONObject().put("ok", true).put("line", "Moved the music to ${target.getString("name")}."))
            }

            request.method == "POST" && segs == listOf("control") -> {
                val id = body.optString("entity_id")
                val p = players.firstOrNull { it.getString("entity_id") == id }
                    ?: return detail(404, "not an MA player")
                when (body.optString("action")) {
                    "pause" -> p.put("state", "paused")
                    "play" -> p.put("state", "playing")
                    "next", "previous", "toggle", "shuffle", "repeat", "volume" -> {}
                    else -> return detail(422, "bad action")
                }
                json(JSONObject().put("ok", true).put("line", "Done."))
            }

            else -> detail(404, "Not Found")
        }
    }
}
