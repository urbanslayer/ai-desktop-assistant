package dev.riko.companion.hub

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * The hub's HTTP API (docs/API.md) over OkHttp. Every method blocks; callers
 * run them on Dispatchers.IO. Timeouts per docs/ANDROID.md: chat 300 s,
 * everything else 5–10 s (long-polls get their own longer read timeout).
 *
 * Auth: `Authorization: Bearer *** on every api call except
 * GET /api/health; no key configured → send nothing (docs/API.md "Auth").
 */
class HubClient(
    private val baseUrl: String,
    baseClient: OkHttpClient? = null,
    private val keyProvider: () -> String,
) {
    private val base: OkHttpClient = (baseClient ?: OkHttpClient())
        .newBuilder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .build()

    private val root: String = baseUrl.trim().trimEnd('/')
    private val key: String get() = keyProvider().trim()

    /** chat: minutes, not seconds (the LLM may think / run tools). */
    private val chatClient by lazy {
        base.newBuilder().readTimeout(300, TimeUnit.SECONDS).build()
    }

    /** Events long-poll: wait ≤ 30 s server-side, read timeout above that. */
    private val pollClient by lazy {
        base.newBuilder().readTimeout(45, TimeUnit.SECONDS).build()
    }

    /** Regular calls: 10 s read. */
    private val callClient by lazy {
        base.newBuilder().readTimeout(10, TimeUnit.SECONDS).build()
    }

    /** First audio fetch synthesises hub-side and can take a while. */
    private val audioClient by lazy {
        base.newBuilder().readTimeout(120, TimeUnit.SECONDS).build()
    }

    val configured: Boolean get() = root.isNotEmpty()

    private fun url(path: String) =
        if (root.isEmpty()) throw HubException(
            HubErrorKind.NOT_CONFIGURED, message = "no hub URL"
        ) else root + path

    private fun Request.Builder.authorize(): Request.Builder =
        if (key.isNotEmpty()) header("Authorization", "Bearer $key") else this

    private inline fun execute(client: OkHttpClient, request: Request, check: Boolean = true): Response {
        val response = try {
            client.newCall(request).execute()
        } catch (e: IOException) {
            throw classifyIo(e)
        }
        if (check && !response.isSuccessful) {
            val detail = try {
                response.use { detailOf(it.body?.string()) }
            } catch (e: Exception) {
                "HTTP ${response.code}"
            }
            throw classify(response.code, detail)
        }
        return response
    }

    private fun detailOf(body: String?): String {
        if (body.isNullOrBlank()) return ""
        return try {
            JSONObject(body).optString("detail").ifEmpty { body.take(160) }
        } catch (e: Exception) {
            body.take(160)
        }
    }

    private fun getJson(client: OkHttpClient, path: String, auth: Boolean = true): JSONObject {
        val builder = Request.Builder().url(url(path)).get()
        if (auth) builder.authorize()
        execute(client, builder.build()).use { resp ->
            return parseJson(readBody(resp))
        }
    }

    private fun postJson(
        client: OkHttpClient,
        path: String,
        body: JSONObject?,
    ): JSONObject {
        val json = body?.toString() ?: "{}"
        val request = Request.Builder()
            .url(url(path))
            .post(json.toRequestBody(JSON_MEDIA))
            .authorize()
            .build()
        execute(client, request).use { resp ->
            return parseJson(readBody(resp))
        }
    }

    private fun readBody(resp: Response): String =
        try {
            resp.body?.string() ?: ""
        } catch (e: IOException) {
            throw classifyIo(e)
        }

    private fun parseJson(text: String): JSONObject =
        try {
            JSONObject(text)
        } catch (e: Exception) {
            throw HubException(
                HubErrorKind.BAD_RESPONSE,
                message = "hub sent non-JSON (${text.take(60)})"
            )
        }

    // ── routes (docs/API.md) ────────────────────────────────

    /** GET /api/health — the only route with no auth. */
    fun health(): Boolean {
        val o = getJson(callClient, "/api/health", auth = false)
        return o.optBoolean("ok", false)
    }

    fun state(): StateSnapshot =
        StateSnapshot.from(getJson(callClient, "/api/state"))

    /** GET /api/personas → [Persona, …] in creation order. */
    fun personas(): List<Persona> {
        val text = execute(callClient, Request.Builder().url(url("/api/personas")).get().authorize().build())
            .use { readBody(it) }
        val arr = try {
            JSONArray(text)
        } catch (e: Exception) {
            throw HubException(HubErrorKind.BAD_RESPONSE, message = "personas not a list")
        }
        return (0 until arr.length()).mapNotNull { i ->
            arr.optJSONObject(i)?.let(Persona::from)
        }
    }

    /** POST /api/active {"persona": id} → the new State. */
    fun setActive(personaId: String): StateSnapshot =
        StateSnapshot.from(postJson(callClient, "/api/active", JSONObject().put("persona", personaId)))

    /**
     * A7 (docs/ANDROID.md): `GET /api/personas/<id>/wakeword` → the trained
     * head ONNX, ETag-cached; 404 means the persona has no head. Raw status
     * is returned instead of throwing so the cache layer can branch on
     * 200/304/404; transport errors still throw HubException.
     */
    class WakewordFetch(val status: Int, val etag: String?, val bytes: ByteArray?)

    fun fetchWakewordHead(personaId: String, etag: String?): WakewordFetch {
        val builder = Request.Builder().url(url("/api/personas/$personaId/wakeword")).get()
            .authorize()
        if (etag != null) builder.header("If-None-Match", etag)
        execute(callClient, builder.build(), check = false).use { resp ->
            return when {
                resp.code == 304 -> WakewordFetch(304, etag, null)
                resp.code == 404 -> WakewordFetch(404, null, null)
                !resp.isSuccessful -> throw classify(resp.code, detailOf(resp.body?.string()))
                else -> WakewordFetch(200, resp.header("ETag"), resp.body?.bytes())
            }
        }
    }

    /**
     * POST /api/chat. `voice: true` marks speech-recognition text
     * (docs/API.md). May take minutes on tool turns → chatClient.
     */
    fun chat(text: String, voice: Boolean, source: String = "android"): ChatResult {
        val body = JSONObject()
            .put("text", text)
            .put("source", source)
            .put("voice", voice)
        return ChatResult.from(postJson(chatClient, "/api/chat", body))
    }

    /**
     * UX1 latency seam: `POST /api/chat/prewarm {persona?, source}` (hub W-lane
     * route, 202 answer; docs/ANDROID.md "Latency"). Fire-and-forget: EVERY
     * failure — including 404 from an older hub — is swallowed here, this
     * call must never break or delay a turn. Callers debounce (core/Prewarm).
     */
    fun prewarm(persona: String?, source: String) {
        if (!configured) return
        val body = JSONObject().put("source", source)
        if (!persona.isNullOrEmpty()) body.put("persona", persona)
        val request = Request.Builder()
            .url(url("/api/chat/prewarm"))
            .post(body.toString().toRequestBody(JSON_MEDIA))
            .authorize()
            .build()
        try {
            execute(callClient, request, check = false).close()
        } catch (e: Exception) {
            // never throws: a dead hub is exactly when prewarm is optional
        }
    }

    /** GET /api/events?after=&wait= — the param is `wait`, NOT `timeout`. */
    fun events(after: Long, waitSeconds: Int = 25): EventsPage {
        val path = "/api/events?after=$after&wait=$waitSeconds"
        return EventsPage.from(getJson(pollClient, path))
    }

    /** POST /api/clients/{id}/register — kind "android".
     *  A3: when the avatar pane reported its gesture library, tell the hub
     *  (the desktop registers the same `body` shape, docs/API.md), so the
     *  prompt offers reply actions she can actually perform.
     *  T2: `tools` carries the client tools this device can run right now
     *  (docs/API.md "Client tool channel") and `prefs` the per-device
     *  preferences the hub turns into one volatile prompt line
     *  (music_default). MA2: `musicPlayer` = the in-app Music Assistant
     *  player, `{"kind":"sendspin","name":…}` (docs/MUSIC_ASSISTANT.md). */
    fun register(
        clientId: String,
        name: String,
        body: Pair<List<String>, List<String>>? = null,
        tools: List<JSONObject> = emptyList(),
        prefs: JSONObject? = null,
        musicPlayer: JSONObject? = null,
    ): Int {
        val reg = JSONObject()
            .put("name", name)
            .put("kind", "android")
            .put("tools", JSONArray(tools))
        if (prefs != null && prefs.length() > 0) reg.put("prefs", prefs)
        if (musicPlayer != null) reg.put("music_player", musicPlayer)
        if (body != null && body.first.isNotEmpty()) {
            reg.put(
                "body",
                JSONObject()
                    .put("actions", JSONArray(body.first))
                    .put("expressions", JSONArray(body.second)),
            )
        }
        val o = postJson(callClient, "/api/clients/$clientId/register", reg)
        return o.optInt("heartbeat_seconds", 30)
    }

    fun heartbeat(clientId: String) {
        postJson(callClient, "/api/clients/$clientId/heartbeat", JSONObject())
    }

    /** DELETE /api/clients/{id} — on clean exit. */
    fun unregister(clientId: String) {
        val request = Request.Builder().url(url("/api/clients/$clientId")).delete().authorize().build()
        execute(callClient, request).close()
    }

    /** GET /api/clients/{id}/requests?wait= — long-poll for tool calls to
     *  run here (docs/API.md "Client tool channel", round T2). */
    fun clientRequests(clientId: String, waitSeconds: Int = 25): JSONArray {
        val o = getJson(pollClient, "/api/clients/$clientId/requests?wait=$waitSeconds")
        return o.optJSONArray("requests") ?: JSONArray()
    }

    /** POST /api/clients/{id}/results — answer one tool request. */
    fun submitResult(
        clientId: String,
        requestId: String,
        ok: Boolean,
        result: JSONObject? = null,
        error: String? = null,
        approved: Boolean? = null,
    ) {
        val body = JSONObject()
            .put("request_id", requestId)
            .put("ok", ok)
        if (result != null) body.put("result", result)
        if (error != null) body.put("error", error)
        if (approved != null) body.put("approved", approved)
        postJson(callClient, "/api/clients/$clientId/results", body)
    }

    /** GET /api/clients — who is online (who-speaks rule for timer turns). */
    fun clients(): List<ClientInfo> {
        val o = getJson(callClient, "/api/clients")
        val arr = o.optJSONArray("clients") ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            arr.optJSONObject(i)?.let(ClientInfo::from)
        }
    }

    /**
     * GET an audio URL root-path (e.g. `/api/messages/42/audio?v=3`) with the
     * key → WAV bytes. Cache by URL (docs/API.md "Voice & audio").
     */
    fun fetchAudio(pathOrUrl: String): ByteArray {
        val path = if (pathOrUrl.startsWith("/")) pathOrUrl else url(pathOrUrl).let { pathOrUrl }
        val full = if (path.startsWith("/")) url(path) else path
        val request = Request.Builder().url(full).get().authorize().build()
        execute(audioClient, request).use { resp ->
            return try {
                resp.body?.bytes() ?: ByteArray(0)
            } catch (e: IOException) {
                throw classifyIo(e)
            }
        }
    }

    /**
     * GET /api/personas/{id}/greeting/audio?v=<voice_version> (the greeting
     * cache key, docs/API.md). Returns WAV bytes, or null when the hub has
     * no TTS for this greeting (409/503 just mean "nothing to play").
     */
    fun greetingAudio(personaId: String, voiceVersion: Int): ByteArray? =
        try {
            fetchAudio("/api/personas/$personaId/greeting/audio?v=$voiceVersion")
        } catch (e: HubException) {
            if (e.httpCode == 409 || e.httpCode == 503 || e.kind == HubErrorKind.UNAVAILABLE) null else throw e
        }

    /**
     * GET /api/personas/{id}/avatar — the active persona's VRM bytes (A3).
     * Streaming to a caller-owned file, so a 60 MB rig is never buffered
     * twice on a 1 GB device (docs/ANDROID.md memory note). Plain
     * HttpURLConnection on purpose: no OkHttp response-body buffering.
     */
    fun fetchPersonaAvatar(
        personaId: String,
        etag: String?,
        sink: java.io.File,
    ): AvatarFetch {
        if (!configured) throw HubException(HubErrorKind.NOT_CONFIGURED, message = "no hub URL")
        val conn = java.net.URL(url("/api/personas/$personaId/avatar")).openConnection()
            as java.net.HttpURLConnection
        return try {
            conn.connectTimeout = 8_000
            conn.readTimeout = 60_000
            conn.instanceFollowRedirects = true
            if (key.isNotEmpty()) conn.setRequestProperty("Authorization", "Bearer $key")
            if (!etag.isNullOrEmpty()) conn.setRequestProperty("If-None-Match", etag)
            when (val code = conn.responseCode) {
                304 -> AvatarFetch(notModified = true, bytes = ByteArray(0), etag = etag ?: "")
                in 200..299 -> {
                    val out = sink.absolutePath + ".part"
                    java.io.File(out).outputStream().use { raw ->
                        java.io.BufferedOutputStream(raw).use { out2 ->
                            conn.inputStream.use { it.copyTo(out2) }
                        }
                    }
                    val part = java.io.File(out)
                    if (!part.renameTo(sink)) {
                        part.delete()
                        throw HubException(HubErrorKind.BAD_RESPONSE, message = "cannot store avatar")
                    }
                    AvatarFetch(
                        notModified = false,
                        bytes = ByteArray(0),
                        etag = conn.getHeaderField("ETag") ?: "",
                    )
                }
                else -> {
                    val body = runCatching { conn.errorStream?.readBytes()?.decodeToString() }.getOrNull()
                    throw HubException(
                        if (code == 401 || code == 403) HubErrorKind.UNAUTHORIZED else HubErrorKind.SERVER,
                        httpCode = code,
                        message = detailOf(body),
                    )
                }
            }
        } catch (e: java.io.IOException) {
            throw classifyIo(e)
        } finally {
            conn.disconnect()
        }
    }

    data class AvatarFetch(val notModified: Boolean, val bytes: ByteArray, val etag: String)

    // ── A6 dashboard routes (docs/API.md Timers / Spotify / Dashboard) ──

    /** GET /api/timers — every recent timer, newest first (docs/API.md). */
    fun timers(): List<Timer> {
        val arr = getJson(callClient, "/api/timers").optJSONArray("timers") ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            arr.optJSONObject(i)?.let(Timer::from)
        }
    }

    /** DB1: DELETE /api/timers/{id} — stop a pending or ringing timer (the
     *  strip's chip tap; 409 = it already ended). */
    fun cancelTimer(id: Int) {
        val request = Request.Builder().url(url("/api/timers/$id")).delete().authorize().build()
        execute(callClient, request).close()
    }

    /** DB1: GET /api/dashboard/headlines (docs/API.md "Dashboard info strip"). */
    fun headlines(): Headlines = Headlines.from(getJson(callClient, "/api/dashboard/headlines"))

    /** DB1: GET /api/dashboard/lyrics — synced lines via the hub's lrclib cache. */
    fun lyrics(title: String, artist: String, album: String, durationS: Double): Lyrics {
        val q = StringBuilder("/api/dashboard/lyrics?title=").append(pathSegment(title))
            .append("&artist=").append(pathSegment(artist))
        if (album.isNotBlank()) q.append("&album=").append(pathSegment(album))
        if (durationS > 0) q.append("&duration=").append(String.format(java.util.Locale.ROOT, "%.1f", durationS))
        return Lyrics.from(getJson(callClient, q.toString()))
    }

    /**
     * GET /api/spotify/now-playing. null = 409 (not connected) or 429 (inside
     * Spotify quota back-off) — both are normal "no snapshot here" answers
     * (docs/API.md); 401 and every other error still throws.
     */
    fun spotifyNowPlaying(): SpotifyNow? =
        try {
            SpotifyNow.from(getJson(callClient, "/api/spotify/now-playing"))
        } catch (e: HubException) {
            if (e.httpCode == 409 || e.httpCode == 429) null else throw e
        }

    /**
     * POST /api/spotify/control {action}. action ∈ play|pause|toggle|next|
     * previous|seek (docs/API.md); the fresh snapshot in the answer is
     * ignored — the tile re-reads on the next poll.
     */
    fun spotifyControl(action: String) {
        postJson(callClient, "/api/spotify/control", JSONObject().put("action", action))
    }

    /** GET /api/dashboard/ha/status — never errors (docs/API.md). */
    fun dashboardHaStatus(): HaStatus {
        val o = getJson(callClient, "/api/dashboard/ha/status")
        return HaStatus(o.optBoolean("configured", false), o.optBoolean("reachable", false))
    }

    /** GET /api/dashboard/ha/states — pinned entities in pinned order. */
    fun dashboardHaStates(): List<HaEntity> {
        val arr = getJson(callClient, "/api/dashboard/ha/states").optJSONArray("entities")
            ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            arr.optJSONObject(i)?.let(HaEntity::from)
        }
    }

    /**
     * POST /api/dashboard/ha/action — one whitelisted action on a PINNED
     * entity; the answer's fresh `state` item drives the tile at once
     * (docs/API.md "Dashboard").
     */
    fun dashboardHaAction(entityId: String, action: String, value: Double? = null): HaEntity {
        val body = JSONObject().put("entity_id", entityId).put("action", action)
        if (value != null) body.put("value", value)
        return HaEntity.from(postJson(callClient, "/api/dashboard/ha/action", body).optJSONObject("state") ?: JSONObject())
    }

    /**
     * GET a hub-root path with the key → bytes (A6 media tile artwork:
     * `/api/dashboard/ha/picture/<entity_id>`; the same auth + cache-free
     * GET as the audio path).
     */
    fun fetchBytes(pathOrUrl: String): ByteArray = fetchAudio(pathOrUrl)

    // ── MA3 Music Assistant routes (docs/MUSIC_ASSISTANT.md "MA3 hub") ──

    /** play/transfer wait for the hub to confirm the player state (~2 s
     *  settle hub-side), so they get a longer read than regular calls. */
    private val maClient by lazy {
        base.newBuilder().readTimeout(30, TimeUnit.SECONDS).build()
    }

    /** GET /api/music-assistant/playlists?favorite=1 → the owner's favourites. */
    fun maPlaylists(favorite: Boolean = true): List<MaPlaylist> {
        val o = getJson(callClient, "/api/music-assistant/playlists" + if (favorite) "?favorite=1" else "")
        val arr = o.optJSONArray("playlists") ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            arr.optJSONObject(i)?.let(MaPlaylist::from)?.takeIf { it.id.isNotBlank() }
        }
    }

    /**
     * POST /api/music-assistant/play {playlist_id, shuffle, client_id}: plays
     * on THIS client's remembered MA player (the Show's own), shuffle set
     * before play and verified by the hub.
     */
    fun maPlay(playlistId: String, shuffle: Boolean, clientId: String): MaResult {
        val body = JSONObject().put("playlist_id", playlistId).put("shuffle", shuffle)
        if (clientId.isNotBlank()) body.put("client_id", clientId)
        return MaResult.from(postJson(maClient, "/api/music-assistant/play", body))
    }

    /** GET /api/music-assistant/players?client_id= — `active` is per client. */
    fun maPlayers(clientId: String): MaPlayers {
        val q = if (clientId.isBlank()) "" else "?client_id=${pathSegment(clientId)}"
        return MaPlayers.from(getJson(callClient, "/api/music-assistant/players$q"))
    }

    /** POST /api/music-assistant/transfer {to_entity_id, from_entity_id?, client_id}. */
    fun maTransfer(toEntityId: String, fromEntityId: String?, clientId: String): MaResult {
        val body = JSONObject().put("to_entity_id", toEntityId)
        if (!fromEntityId.isNullOrBlank()) body.put("from_entity_id", fromEntityId)
        if (clientId.isNotBlank()) body.put("client_id", clientId)
        return MaResult.from(postJson(maClient, "/api/music-assistant/transfer", body))
    }

    /** POST /api/music-assistant/control {entity_id, action, value?} (MA players only). */
    fun maControl(entityId: String, action: String, value: Any? = null, clientId: String = ""): MaResult {
        val body = JSONObject().put("entity_id", entityId).put("action", action)
        if (value != null) body.put("value", value)
        if (clientId.isNotBlank()) body.put("client_id", clientId)
        return MaResult.from(postJson(maClient, "/api/music-assistant/control", body))
    }

    /**
     * GET a HUB-RELATIVE image path (playlist cover / player art proxy) with
     * the key, reading at most [maxBytes] (the hub caps its proxies at 2 MB;
     * anything bigger is refused here instead of buffered). Absolute URLs are
     * refused: the hub key never leaves for another host.
     */
    fun fetchImage(path: String, maxBytes: Int = MAX_IMAGE_BYTES): ByteArray {
        if (!path.startsWith("/") || path.startsWith("//")) {
            throw HubException(HubErrorKind.BAD_RESPONSE, message = "image path must be hub-relative")
        }
        val request = Request.Builder().url(url(path)).get().authorize().build()
        execute(callClient, request).use { resp ->
            val body = resp.body ?: return ByteArray(0)
            val type = body.contentType()
            if (type != null && type.type != "image") {
                throw HubException(HubErrorKind.BAD_RESPONSE, message = "not an image ($type)")
            }
            val declared = body.contentLength()
            if (declared > maxBytes) {
                throw HubException(HubErrorKind.BAD_RESPONSE, message = "image too large ($declared bytes)")
            }
            return try {
                body.byteStream().use { input ->
                    val out = java.io.ByteArrayOutputStream(if (declared in 1..maxBytes) declared.toInt() else 16_384)
                    val buf = ByteArray(16_384)
                    var total = 0
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        total += n
                        if (total > maxBytes) {
                            throw HubException(HubErrorKind.BAD_RESPONSE, message = "image too large")
                        }
                        out.write(buf, 0, n)
                    }
                    out.toByteArray()
                }
            } catch (e: IOException) {
                throw classifyIo(e)
            }
        }
    }

    companion object {
        private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()

        /** Same cap as the hub's MA3 image proxies. */
        const val MAX_IMAGE_BYTES = 2 * 1024 * 1024
    }
}
