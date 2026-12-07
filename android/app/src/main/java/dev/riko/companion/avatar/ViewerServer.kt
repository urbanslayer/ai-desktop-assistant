package dev.riko.companion.avatar

import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.Inet4Address
import java.net.ServerSocket
import java.net.Socket
import java.security.SecureRandom
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Everything the avatar page asks its viewer server for (riko/viewer.py
 * subset, docs/ANDROID.md A3 "Avatar pane"). The pane's WebView loads the
 * shared `client/index.html` from this server with `?android=1`, so the page
 * behaves exactly like on the desktop: same GET/POST routes, same bodies.
 *
 * The seam (docs/ANDROID.md): a loopback HTTP/1.1 server on 127.0.0.1 and a
 * RANDOM port, guarded by a per-launch token. The token rides on the page
 * URL (`&t=`) and is handed to the WebView as a `rtk` cookie on that first
 * answer; every later fetch (page polls, /control POSTs, the audio element,
 * the snapshot POST) carries the cookie automatically — a POST body is NOT
 * reachable through WebViewAssetLoader/shouldInterceptRequest, so a real
 * socket is the only seam that covers the page's traffic.
 */
interface ViewerHost {
    /** Static page bytes under the merged asset dir "page/" (null → 404). */
    fun readStatic(path: String): ByteArray?

    /** Reply clips staged by the app (audio root; null → 404). */
    fun readAudio(name: String): ByteArray?

    /** GET /settings — desktop settings the page reads, Android-shaped. */
    fun settingsJson(): JSONObject

    /** The ACTIVE persona's avatar bytes (null → 503, the page retries). */
    fun avatarBytes(): ByteArray?

    /**
     * OOM1 (Echo Show 5, ~77 MB heap): the active avatar as a cached FILE —
     * when non-null the server streams it to the socket in fixed chunks
     * instead of ever materialising the whole VRM (a ~60 MB `readBytes`
     * killed the app). Takes precedence over [avatarBytes].
     */
    fun avatarFile(): File? = null

    /** OOM1: a staged reply clip as a file on disk — streamed when non-null,
     *  [readAudio] stays the fallback. */
    fun audioFile(name: String): File? = null

    /**
     * GET /dance-state — MA6b live readout (docs/DANCE.md D3 shape):
     * `{updated, page, verdict}` = the page's last dance summary + the app's
     * "her player is playing" verdict. `{}` when the host has none.
     */
    fun danceStateJson(): JSONObject = JSONObject()

    /** The page's chat input box: POST /say {text}. */
    fun onSay(text: String)

    /** POST /control/<cmd>; the returned object is the reply body. */
    fun onControl(cmd: String, body: JSONObject): JSONObject?

    /** One /next poll landed. ready = the page's voice gate (r=1). */
    fun onPagePoll(ready: Boolean)

    /** POST /done {reason, clip} matching the clip currently queued. */
    fun onClipDone(reason: String, clip: String?)
}

class ViewerServer(private val host: ViewerHost) {

    /** Per-launch secret: only this WebView (via its cookie) may use us. */
    val token: String = ByteArray(16).also { SecureRandom().nextBytes(it) }
        .joinToString("") { "%02x".format(it) }

    private val serverSocket = ServerSocket(0, 16, Inet4Address.getByName("127.0.0.1"))
    val port: Int = serverSocket.localPort
    private val running = AtomicBoolean(true)
    private val pool = Executors.newCachedThreadPool { r ->
        Thread(r, "RikoViewer").apply { isDaemon = true }
    }

    // ── the /next queues (same contract as riko/viewer.py) ──
    private val lock = ReentrantLock()
    private val clipDone = lock.newCondition()
    private val events = ArrayDeque<JSONObject>()
    private var clip: String? = null

    @Volatile
    private var lastPollNs = 0L

    @Volatile
    private var lastReadyNs = 0L

    /** Test seam (OOM1 streaming test): the largest single body chunk any
     *  file route wrote to a socket — must stay at [STREAM_CHUNK] size. */
    @Volatile
    internal var maxChunkWritten = 0

    // ── clip end-to-end report (docs/READ_ALOUD.md: ended/error/stopped) ──
    private var currentClipUrl: String? = null
    private var doneReason: String? = null

    /** logcat breadcrumbs; plain unit tests have no android.util.Log — swallow. */
    private inline fun dbg(msg: String) {
        try {
            android.util.Log.d("Riko.viewer", msg)
        } catch (_: Throwable) {
        }
    }

    fun start() {
        pool.execute {
            while (running.get()) {
                val conn = try {
                    serverSocket.accept()
                } catch (e: IOException) {
                    break // socket closed by stop()
                }
                pool.execute {
                    try {
                        handle(conn)
                    } catch (e: Exception) {
                        // a wedged/aborted poll is normal on kiosk teardown
                    } finally {
                        runCatching { conn.close() }
                    }
                }
            }
        }
    }

    fun stop() {
        running.set(false)
        runCatching { serverSocket.close() }
        pool.shutdownNow()
    }

    /** The page URL: shared client page in Android low-memory mode. */
    fun pageUrl(): String =
        "http://127.0.0.1:$port/?android=1&t=$token"

    fun pushEvent(event: JSONObject) = lock.withLock { events.add(event) }

    fun pushEvents(newEvents: List<JSONObject>) = lock.withLock { events.addAll(newEvents) }

    /** The page polls /next with ?r=1 only while her voice can actually play. */
    fun pageVoiceReady(): Boolean =
        lastReadyNs > 0 && (System.nanoTime() - lastReadyNs) < 2_000_000_000L

    /** TL1: true while [playClip] has a clip queued and waits for its /done. */
    fun clipInFlight(): Boolean = lock.withLock { currentClipUrl != null }

    fun pageOpen(): Boolean =
        lastPollNs > 0 && (System.nanoTime() - lastPollNs) < 2_000_000_000L

    /**
     * Queue [url] on the next /next and block until the page reports /done
     * for it (or the timeout): the same play() contract the desktop viewer
     * gives its callers — "ended" | "error" | "stopped" | "timeout".
     */
    fun playClip(url: String, timeoutMs: Long): String = lock.withLock {
        doneReason = null
        currentClipUrl = url
        clip = url
        var leftMs = timeoutMs
        while (doneReason == null && leftMs > 0) {
            val start = System.nanoTime()
            clipDone.await(leftMs, TimeUnit.MILLISECONDS)
            leftMs -= (System.nanoTime() - start) / 1_000_000L
        }
        val r = doneReason ?: "timeout"
        doneReason = null
        currentClipUrl = null
        r
    }

    /** Cut the clip the page is playing right now (barge-in). */
    fun stopClip() {
        pushEvent(JSONObject().put("type", "command").put("cmd", "voice:stop"))
        lock.withLock {
            if (doneReason == null) {
                doneReason = "stopped"
                clipDone.signalAll()
            }
        }
    }

    private fun takeNext(ready: Boolean): Pair<String, Boolean> {
        lastPollNs = System.nanoTime()
        if (ready) lastReadyNs = lastPollNs
        host.onPagePoll(ready)
        val arr = JSONArray()
        val c: String?
        lock.withLock {
            while (events.isNotEmpty()) arr.put(events.removeFirst())
            c = clip
            clip = null
        }
        val delivered = c != null || arr.length() > 0
        return JSONObject().put("audio", c ?: JSONObject.NULL).put("events", arr).toString() to delivered
    }

    /** (basename, query) of a clip URL — what identifies one queued clip. */
    private fun clipId(url: String?): Pair<String, String> {
        val u = url?.trim().orEmpty()
        if (u.isEmpty()) return "" to ""
        val qi = u.indexOf('?')
        val path = if (qi < 0) u else u.substring(0, qi)
        val query = if (qi < 0) "" else u.substring(qi + 1)
        return path.replace('\\', '/').substringAfterLast('/') to query
    }

    private fun reportDone(body: ByteArray) {
        var reason = "ended"
        var clipId: String? = null
        if (body.isNotEmpty()) {
            val o = runCatching { JSONObject(String(body)) }.getOrNull()
            if (o != null) {
                reason = o.optString("reason", "ended").ifEmpty { "ended" }
                clipId = if (o.isNull("clip")) null else o.optString("clip")
            }
        }
        var mine = false
        lock.withLock {
            // a late report for a clip already replaced/cut: harmless, ignore
            if (clipId != null && currentClipUrl != null &&
                clipId(clipId) != clipId(currentClipUrl)
            ) return
            if (doneReason == null) {
                doneReason = reason
                clipDone.signalAll()
                mine = true
            }
        }
        if (mine) host.onClipDone(reason, clipId)
    }

    // ── HTTP plumbing ────────────────────────────────────────

    private fun handle(conn: Socket) {
        conn.soTimeout = 30_000
        val input = conn.getInputStream()
        val out = BufferedOutputStream(conn.getOutputStream())
        while (running.get()) {
            val requestLine = readLine(input) ?: return
            if (requestLine.isEmpty()) continue // tolerate a stray CRLF
            val parts = requestLine.split(" ")
            if (parts.size < 2) return
            val method = parts[0]
            val rawPath = parts[1].substringBefore('?')
            val rawQuery = parts[1].substringAfter('?', "")
            val headers = HashMap<String, String>()
            while (true) {
                val h = readLine(input) ?: return
                if (h.isEmpty()) break
                val i = h.indexOf(':')
                if (i > 0) headers[h.substring(0, i).lowercase()] = h.substring(i + 1).trim()
            }
            val body = when {
                headers["transfer-encoding"]?.contains("chunked") == true -> readChunked(input)
                else -> readN(input, headers["content-length"]?.toIntOrNull() ?: 0)
            }
            val keepAlive = headers["connection"]?.lowercase()?.contains("close") != true
            val stay = route(method, rawPath, rawQuery, headers, body, out)
            out.flush()
            if (!stay || !keepAlive) return
        }
    }

    /** Returns false when the connection must close after this response. */
    private fun route(
        method: String,
        path: String,
        query: String,
        headers: Map<String, String>,
        body: ByteArray,
        out: OutputStream,
    ): Boolean {
        val queryToken = query.split('&')
            .firstOrNull { it.startsWith("t=") }?.removePrefix("t=")
        val cookieOk = headers["cookie"]?.split(';', ';')
            ?.map { it.trim() }?.any { it == "rtk=$token" } == true
        val tokenOk = cookieOk || queryToken == token
        // UX1 log-flood fix (reviewer: 14 lines/second from the page's 150 ms
        // /next polling drowned the turn logs): an authenticated idle poll is
        // noise — /next request lines log ONLY on auth failure, and the
        // response line logs only when the poll actually carried audio/events
        // (see the /next branch below). Everything else logs as before.
        val isPoll = method == "GET" && path == "/next"
        if (!(isPoll && tokenOk)) dbg("$method ${path.take(80)} auth=$tokenOk")
        // Hand the WebView its cookie on the URL-tokened first request only:
        // every later request then authenticates as same-origin traffic.
        val cookie = if (queryToken == token) "rtk=$token; Path=/" else null
        if (!tokenOk) {
            send(out, 401, "application/json", """{"error":"wrong token"}""".toByteArray())
            return true
        }
        if (method == "GET") {
            when {
                path == "/next" -> {
                    val ready = query.split('&').any { it == "r=1" }
                    val (body, delivered) = takeNext(ready)
                    // one line ONLY when the poll carried her line (UX1)
                    if (delivered) dbg("/next -> say/clip")
                    send(out, 200, "application/json", body.toByteArray(), cookie,
                        log = false)
                }
                path == "/settings" ->
                    send(out, 200, "application/json", host.settingsJson().toString().toByteArray(), cookie)
                path == "/avatar.vrm" -> {
                    // OOM1: stream the cached file in chunks; a ~60 MB VRM
                    // must never enter a byte array on this 1 GB target.
                    val f = host.avatarFile()?.takeIf { it.isFile }
                    if (f != null) {
                        sendFile(out, 200, "model/gltf-binary", f, cookie)
                    } else {
                        val bytes = host.avatarBytes()
                        if (bytes == null) {
                            send(out, 503, "application/json",
                                """{"error":"no avatar cached yet"}""".toByteArray(), cookie)
                        } else {
                            send(out, 200, "model/gltf-binary", bytes, cookie)
                        }
                    }
                }
                path == "/animations.json" || path == "/custom-animations.json" ->
                    // A3: .vrma drop-ins live on the desktop; reply-carried
                    // inline animations still play (registered from the say).
                    send(out, 200, "application/json", """{"animations":[]}""".toByteArray(), cookie)
                path == "/dance-state" ->
                    send(out, 200, "application/json", host.danceStateJson().toString().toByteArray(), cookie)
                path.startsWith("/custom-vrma/") ->
                    send(out, 404, "application/json", "{}".toByteArray(), cookie)
                path.startsWith("/audio/") -> {
                    val name = path.substringAfterLast('/')
                    val ok = NAME_OK.matches(name)
                    val f = if (ok) host.audioFile(name)?.takeIf { it.isFile } else null
                    if (f != null) {
                        sendFile(out, 200, "audio/wav", f, cookie) // OOM1: streamed
                    } else {
                        val bytes = if (ok) host.readAudio(name) else null
                        if (bytes == null) send(out, 404, "text/plain", "not found".toByteArray(), cookie)
                        else send(out, 200, "audio/wav", bytes, cookie)
                    }
                }
                else -> {
                    val p = when (val raw = path.removePrefix("/")) {
                        "", "/" -> "index.html"
                        else -> raw
                    }
                    val bytes = if (!p.contains("..")) host.readStatic(p) else null
                    if (bytes == null) send(out, 404, "text/plain", "not found".toByteArray(), cookie)
                    else send(out, 200, mimeFor(p), bytes, cookie)
                }
            }
            return true
        }
        if (method == "POST") {
            if (path == "/done") {
                reportDone(body)
                send(out, 200, "application/json", "{}".toByteArray(), cookie)
                return true
            }
            // Everything else changes state, so insist on JSON (viewer.py).
            if (!headers["content-type"].orEmpty().startsWith("application/json")) {
                send(out, 415, "application/json",
                    """{"error":"send application/json"}""".toByteArray(), cookie)
                return true
            }
            val o = try {
                JSONObject(if (body.isEmpty()) "{}" else String(body))
            } catch (e: Exception) {
                send(out, 400, "application/json",
                    """{"error":"bad json"}""".toByteArray(), cookie)
                return true
            }
            when {
                path == "/say" -> {
                    val text = o.optString("text").trim()
                    if (text.isNotEmpty()) host.onSay(text)
                    send(out, 200, "application/json", """{"ok":true}""".toByteArray(), cookie)
                }
                path.startsWith("/control/") -> {
                    val cmd = path.removePrefix("/control/")
                    val result = try {
                        host.onControl(cmd, o)
                    } catch (e: Exception) {
                        JSONObject().put("error", "${e.javaClass.simpleName}: ${e.message}")
                    }
                    send(out, 200, "application/json",
                        (result ?: JSONObject().put("ok", true)).toString().toByteArray(), cookie)
                }
                else -> send(out, 404, "application/json",
                    """{"error":"not found"}""".toByteArray(), cookie)
            }
            return true
        }
        send(out, 405, "text/plain", "method".toByteArray(), cookie)
        return true
    }

    private fun send(
        out: OutputStream,
        status: Int,
        contentType: String,
        body: ByteArray,
        setCookie: String? = null,
        log: Boolean = true,
    ) {
        val sb = headerBlock(status, contentType, body.size.toLong(), setCookie)
        out.write(sb.toString().toByteArray())
        out.write(body)
        if (log) dbg("→ $status ${contentType.substringBefore(';')} ${body.size}B")
    }

    /**
     * OOM1: same headers as [send] (Content-Length from `File.length()`), but
     * the body streams from disk in [STREAM_CHUNK] chunks — a ~60 MB VRM
     * never enters a byte array, only the 64 KB buffer does.
     */
    private fun sendFile(
        out: OutputStream,
        status: Int,
        contentType: String,
        file: File,
        setCookie: String? = null,
    ) {
        val len = file.length()
        val sb = headerBlock(status, contentType, len, setCookie)
        out.write(sb.toString().toByteArray())
        val buf = ByteArray(STREAM_CHUNK)
        file.inputStream().use { input ->
            while (true) {
                val n = input.read(buf)
                if (n <= 0) break
                if (n > maxChunkWritten) maxChunkWritten = n
                out.write(buf, 0, n)
            }
        }
        dbg("→ $status ${contentType.substringBefore(';')} ${len}B streamed")
    }

    private fun headerBlock(
        status: Int,
        contentType: String,
        contentLength: Long,
        setCookie: String?,
    ): StringBuilder {
        val sb = StringBuilder("HTTP/1.1 $status ${reasonFor(status)}\r\n")
        sb.append("Content-Type: $contentType\r\n")
        sb.append("Content-Length: $contentLength\r\n")
        sb.append("Cache-Control: no-store\r\n")
        if (setCookie != null) sb.append("Set-Cookie: $setCookie\r\n")
        sb.append("\r\n")
        return sb
    }

    private fun reasonFor(status: Int): String = when (status) {
        200 -> "OK"; 400 -> "Bad Request"; 401 -> "Unauthorized"
        404 -> "Not Found"; 405 -> "Method Not Allowed"; 415 -> "Unsupported Media Type"
        500 -> "Internal Server Error"; 503 -> "Service Unavailable"; else -> "OK"
    }

    companion object {
        private val NAME_OK = Regex("[A-Za-z0-9._-]+")

        /** OOM1: fixed copy buffer for streamed file bodies. */
        internal const val STREAM_CHUNK = 64 * 1024

        fun mimeFor(path: String): String = when (path.substringAfterLast('.', "")) {
            "html" -> "text/html; charset=utf-8"
            "js", "mjs" -> "text/javascript; charset=utf-8"
            "json" -> "application/json"
            "css" -> "text/css"
            "wasm" -> "application/wasm"
            "png" -> "image/png"
            "jpg", "jpeg" -> "image/jpeg"
            "svg" -> "image/svg+xml"
            "glb", "vrm", "vrma" -> "model/gltf-binary"
            "wav" -> "audio/wav"
            "txt" -> "text/plain; charset=utf-8"
            else -> "application/octet-stream"
        }

        fun readLine(input: InputStream): String? {
            val buf = ByteArrayOutputStream(128)
            var b = input.read()
            if (b == -1) return null
            while (b != -1 && b != '\n'.code) {
                if (b != '\r'.code) buf.write(b)
                b = input.read()
            }
            return buf.toString("ISO-8859-1")
        }

        fun readN(input: InputStream, size: Int): ByteArray {
            if (size <= 0) return ByteArray(0)
            val out = ByteArrayOutputStream(size)
            var left = size
            val chunk = ByteArray(minOf(size, 65536))
            while (left > 0) {
                val n = input.read(chunk, 0, minOf(left, chunk.size))
                if (n <= 0) break
                out.write(chunk, 0, n)
                left -= n
            }
            return out.toByteArray()
        }

        fun readChunked(input: InputStream): ByteArray {
            val out = ByteArrayOutputStream()
            while (true) {
                val line = readLine(input) ?: break
                val size = line.substringBefore(';').trim().toIntOrNull(16) ?: break
                if (size <= 0) {
                    readLine(input) // trailing CRLF
                    break
                }
                out.write(readN(input, size))
                readLine(input) // CRLF after each chunk
            }
            return out.toByteArray()
        }
    }
}
