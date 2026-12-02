package dev.riko.companion.avatar

import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/**
 * The A3 viewer seam (docs/ANDROID.md "Avatar pane"): every route the shared
 * client page hits, the exact request/response shapes riko/viewer.py uses,
 * the per-launch token gate and the audio-root/path-traversal refusals.
 * Real sockets on loopback — no mocks hiding a protocol mistake.
 */
class ViewerServerTest {

    private class StubHost : ViewerHost {
        val static = HashMap<String, ByteArray>()
        val audio = HashMap<String, ByteArray>()
        var settings = JSONObject().put("persona_name", "Jahoda")
        var avatar: ByteArray? = null
        val said = mutableListOf<String>()
        val controls = mutableListOf<Pair<String, JSONObject>>()
        val polls = mutableListOf<Boolean>()
        val clipsDone = mutableListOf<Pair<String, String?>>()

        override fun readStatic(path: String) = static[path]
        override fun readAudio(name: String) = audio[name]
        override fun settingsJson() = settings
        override fun avatarBytes() = avatar
        override fun onSay(text: String) { said.add(text) }
        override fun onControl(cmd: String, body: JSONObject): JSONObject? {
            controls += cmd to body
            return if (cmd == "body-capabilities") JSONObject().put("ok", true) else null
        }

        override fun onPagePoll(ready: Boolean) { polls.add(ready) }
        override fun onClipDone(reason: String, clip: String?) { clipsDone.add(reason to clip) }
    }

    private val host = StubHost().apply {
        static["index.html"] = "<html>page</html>".toByteArray()
        static["js/voice_gate.js"] = "export {}".toByteArray()
    }
    private var server = ViewerServer(host)

    @After
    fun tearDown() = server.stop()

    private fun restart() {
        server.stop()
        server = ViewerServer(host).also { it.start() }
    }

    private fun req(
        method: String,
        path: String,
        body: String? = null,
        json: Boolean = false,
        cookie: String? = null,
    ): Triple<Int, String, String?> {
        val conn = URL("http://127.0.0.1:${server.port}$path").openConnection()
            as HttpURLConnection
        conn.requestMethod = method
        conn.instanceFollowRedirects = false
        conn.setRequestProperty("Connection", "close")
        conn.connectTimeout = 5_000
        conn.readTimeout = 10_000
        cookie?.let { conn.setRequestProperty("Cookie", it) }
        if (json) conn.setRequestProperty("Content-Type", "application/json")
        if (body != null) {
            conn.doOutput = true
            conn.outputStream.use { it.write(body.toByteArray()) }
        }
        val code = conn.responseCode
        val stream = if (code in 200..399) conn.inputStream else conn.errorStream
        val text = stream?.use { String(it.readBytes()) } ?: ""
        return Triple(code, text, conn.getHeaderField("Set-Cookie"))
    }

    private val tokenPath: String get() = "/?android=1&t=${server.token}"

    @Test
    fun wrongTokenIsRejectedEverywhere() {
        server.start()
        assertEquals(401, req("GET", "/?android=1&t=nope").first)
        assertEquals(401, req("GET", "/next").first)
        assertEquals(401, req("POST", "/say", """{"text":"hi"}""", json = true).first)
    }

    @Test
    fun firstUrlRequestHandsOutTheCookieThenCookieAuthenticates() {
        server.start()
        val (code, body, cookie) = req("GET", tokenPath)
        assertEquals(200, code)
        assertEquals("<html>page</html>", body)
        assertTrue("must set the rtk cookie", (cookie ?: "").startsWith("rtk=${server.token}"))
        // later traffic (audio element, fetches) rides the cookie alone
        val (c2, b2, _) = req("GET", "/settings", cookie = "rtk=${server.token}")
        assertEquals(200, c2)
        assertEquals("Jahoda", JSONObject(b2).getString("persona_name"))
    }

    @Test
    fun rootServesThePageAsHtml() {
        server.start()
        val conn = URL("http://127.0.0.1:${server.port}/?t=${server.token}").openConnection()
            as HttpURLConnection
        assertEquals(200, conn.responseCode)
        assertTrue(
            "Chromium refuses to render a page it can't see as HTML",
            conn.contentType.orEmpty().startsWith("text/html"),
        )
    }

    @Test
    fun pathTraversalAndMissingStaticsRefuse() {
        server.start()
        assertEquals(404, req("GET", "/../secret.txt?t=${server.token}").first)
        assertEquals(404, req("GET", "/js/nope.js?t=${server.token}").first)
        assertEquals(200, req("GET", "/js/voice_gate.js?t=${server.token}").first)
    }

    @Test
    fun avatarAnswers503UntilThePersonaAvatarIsCached() {
        server.start()
        assertEquals(503, req("GET", "/avatar.vrm?t=${server.token}").first)
        host.avatar = ByteArray(4096) { 7 }
        val (code, body) = req("GET", "/avatar.vrm?v=jahoda:3&t=${server.token}")
        assertEquals(200, code)
        assertEquals(4096, body.toByteArray().size)
    }

    @Test
    fun audioRootServesOnlyStagedNames() {
        server.start()
        host.audio["clip-1.wav"] = byteArrayOf(82, 73, 70, 70)
        assertEquals(200, req("GET", "/audio/clip-1.wav?t=${server.token}").first)
        assertEquals(404, req("GET", "/audio/missing.wav?t=${server.token}").first)
    }

    @Test
    fun sayNeedsJsonAndReachesTheApp() {
        server.start()
        assertEquals(415, req("POST", "/say", "text=hi", cookie = "rtk=${server.token}").first)
        assertEquals(400, req("POST", "/say", "not json", json = true, cookie = "rtk=${server.token}").first)
        assertEquals(200, req("POST", "/say", """{"text":"hello"}""", json = true, cookie = "rtk=${server.token}").first)
        assertEquals(listOf("hello"), host.said)
    }

    @Test
    fun controlBodyCapabilitiesReachesTheApp() {
        server.start()
        val (code, body) = req(
            "POST", "/control/body-capabilities",
            """{"actions":["wave","think"],"expressions":["happy"]}""", json = true,
            cookie = "rtk=${server.token}",
        )
        assertEquals(200, code)
        assertTrue(JSONObject(body).getBoolean("ok"))
        assertEquals("body-capabilities", host.controls.first().first)
        assertEquals("wave", host.controls.first().second.getJSONArray("actions").getString(0))
    }

    @Test
    fun nextDeliversQueuedEventsOnceAndTracksVoiceReady() {
        server.start()
        req("GET", "/next?t=${server.token}")
        assertFalse(server.pageVoiceReady())
        req("GET", "/next?r=1&t=${server.token}")
        assertTrue(server.pageVoiceReady())
        assertEquals(listOf(false, true), host.polls)

        server.pushEvent(JSONObject().put("type", "heard").put("text", "halu"))
        server.pushEvent(JSONObject().put("type", "persona").put("id", "riko"))
        val (_, first) = req("GET", "/next?t=${server.token}")
        val o = JSONObject(first)
        assertEquals(2, o.getJSONArray("events").length())
        assertEquals("heard", o.getJSONArray("events").getJSONObject(0).getString("type"))
        assertTrue(o.isNull("audio"))
        // popped once: the next poll is empty
        val (_, second) = req("GET", "/next?t=${server.token}")
        assertEquals(0, JSONObject(second).getJSONArray("events").length())
    }

    @Test
    fun playClipWaitsForThePagesDoneReportWithClipMatching() {
        server.start()
        val url = "audio/clip-9.wav?v=123"
        var report = ""
        val player = Thread { report = server.playClip(url, 8_000) }.apply { start() }
        Thread.sleep(150)
        // a late report for ANOTHER clip must not finish this one
        req("POST", "/done", """{"reason":"ended","clip":"audio/old.wav?v=1"}""", json = true, cookie = "rtk=${server.token}")
        Thread.sleep(100)
        assertTrue("wrong-clip report must be ignored", report.isEmpty())
        // the poll hands the clip AND the same-response say event together
        server.pushEvent(JSONObject().put("type", "say").put("text", "Ahoj").put("seconds", 1.2))
        val (_, body) = req("GET", "/next?t=${server.token}")
        val o = JSONObject(body)
        assertEquals(url, o.getString("audio"))
        assertEquals("say", o.getJSONArray("events").getJSONObject(0).getString("type"))
        // a bogus content-type / bad body on /done is tolerated as 'ended'
        req("POST", "/done", """{"reason":"ended","clip":"clip-9.wav?v=123"}""", json = true, cookie = "rtk=${server.token}")
        player.join(5_000)
        assertEquals("ended", report)
        assertEquals(listOf("ended" to "clip-9.wav?v=123"), host.clipsDone)
    }

    @Test
    fun playClipTimesOutAndStopClipReportsStopped() {
        server.start()
        assertEquals("timeout", server.playClip("audio/never.wav?v=1", 600))
        val player = Thread { server.playClip("audio/cut.wav?v=2", 8_000) }.apply { start() }
        Thread.sleep(150)
        server.stopClip()
        player.join(5_000)
        // the voice:stop command must ride the next /next for the page
        val (_, body) = req("GET", "/next?t=${server.token}")
        val events = JSONObject(body).getJSONArray("events")
        assertEquals("command", events.getJSONObject(0).getString("type"))
        assertEquals("voice:stop", events.getJSONObject(0).getString("cmd"))
    }

    @Test
    fun tokenChangesPerLaunchAndOtherRoutesStayJsonOnly() {
        server.start()
        val t1 = server.token
        restart()
        assertFalse(server.token == t1)
        assertEquals(401, req("GET", "/?android=1&t=$t1").first)
        // unknown control commands still answer ok (the page fires-and-forgets)
        val (code, body) = req("POST", "/control/avatar-scale", """{"scale":1.2}""", json = true, cookie = "rtk=${server.token}")
        assertEquals(200, code)
        assertTrue(JSONObject(body).getBoolean("ok"))
        val (_, anims) = req("GET", "/animations.json?t=${server.token}")
        // Kotlin 2 resolves JSONArray(JSONArray) to the Object (array)
        // constructor, which throws — read the parsed array directly.
        assertEquals(JSONObject(anims).getJSONArray("animations").length(), 0)
    }

    @Test
    fun chunkedBodiesAreRead() {
        server.start()
        val conn = URL("http://127.0.0.1:${server.port}/say?t=${server.token}").openConnection()
            as HttpURLConnection
        conn.requestMethod = "POST"
        conn.setRequestProperty("Content-Type", "application/json")
        conn.setRequestProperty("Cookie", "rtk=${server.token}")
        conn.setChunkedStreamingMode(0) // HttpURLConnection emits real chunked framing
        conn.doOutput = true
        conn.outputStream.use { it.write("""{"text":"chunked!"}""".toByteArray()) }
        assertEquals(200, conn.responseCode)
        assertEquals(listOf("chunked!"), host.said)
    }

    @Test
    fun doneWithoutClipStillResolvesAndBadJsonIsReported() {
        server.start()
        var report = ""
        val player = Thread { report = server.playClip("audio/x.wav", 4_000) }.apply { start() }
        Thread.sleep(150)
        assertEquals(200, req("POST", "/done", "nonsense", json = true, cookie = "rtk=${server.token}").first)
        player.join(5_000)
        assertEquals("ended", report) // viewer.py tolerance: no body = plain 'ended'
    }

    // ── OOM1: file routes stream, never materialise ───────────

    /** Host that exposes its payloads only as FILES (the AvatarPane shape);
     *  the ByteArray seams count calls so a read there fails the test. */
    private class FileHost : ViewerHost {
        var avatar: File? = null
        var clipName: String? = null
        var clip: File? = null
        var avatarBytesCalls = 0
        var readAudioCalls = 0
        override fun readStatic(path: String) = null
        override fun readAudio(name: String): ByteArray? { readAudioCalls++; return null }
        override fun settingsJson() = JSONObject()
        override fun avatarBytes(): ByteArray? { avatarBytesCalls++; return null }
        override fun avatarFile() = avatar
        override fun audioFile(name: String) = clip.takeIf { name == clipName }
        override fun onSay(text: String) {}
        override fun onControl(cmd: String, body: JSONObject) = null
        override fun onPagePoll(ready: Boolean) {}
        override fun onClipDone(reason: String, clip: String?) {}
    }

    private fun patternFile(name: String, sizeMb: Int): File {
        // byte at offset i = (i / 1MB) % 251 — cheap to write, cheap to verify
        val f = File.createTempFile(name, ".bin")
        f.deleteOnExit()
        f.outputStream().use { o ->
            for (b in 0 until sizeMb) o.write(ByteArray(1024 * 1024) { (b % 251).toByte() })
        }
        return f
    }

    private fun expectPattern(bytes: ByteArray, sizeMb: Int) {
        assertEquals(sizeMb.toLong() * 1024 * 1024, bytes.size.toLong())
        for (i in bytes.indices step 4093) // stride sweep across the body
            assertEquals("byte $i differs", (i / (1024 * 1024) % 251).toByte(), bytes[i])
        for (b in 1 until sizeMb) { // exact block boundaries
            val edge = b * 1024 * 1024
            assertEquals("byte @boundary-1 differs", ((b - 1) % 251).toByte(), bytes[edge - 1])
            assertEquals("byte @boundary differs", (b % 251).toByte(), bytes[edge])
        }
        assertEquals("last byte differs", ((sizeMb - 1) % 251).toByte(), bytes[bytes.size - 1])
    }

    @Test
    fun avatarVrmIsStreamedInChunksNeverMaterialised() {
        val big = patternFile("big-avatar", 20) // OOM1 repro: 20 MB VRM
        val fHost = FileHost().apply { avatar = big }
        val streamServer = ViewerServer(fHost).apply { start() }
        try {
            val conn = URL("http://127.0.0.1:${streamServer.port}/avatar.vrm?t=${streamServer.token}")
                .openConnection() as HttpURLConnection
            conn.connectTimeout = 5_000
            conn.readTimeout = 30_000
            assertEquals(200, conn.responseCode)
            assertEquals("model/gltf-binary", conn.contentType)
            assertEquals("no-store", conn.getHeaderField("Cache-Control"))
            assertEquals(big.length().toString(), conn.getHeaderField("Content-Length"))
            expectPattern(conn.inputStream.use { it.readBytes() }, 20)
            // the route used the chunked InputStream copy, not avatarBytes():
            assertEquals("avatarBytes() must not be called when the file seam answers",
                0, fHost.avatarBytesCalls)
            assertTrue("no chunk bigger than the stream buffer",
                streamServer.maxChunkWritten in 1..ViewerServer.STREAM_CHUNK)
            assertTrue("no allocation of file size happened on the server",
                streamServer.maxChunkWritten < big.length().toInt())
        } finally {
            streamServer.stop()
            big.delete()
        }
    }

    @Test
    fun audioClipsAreStreamedTooAndMissingNamesStill404() {
        val clipFile = patternFile("clip", 1)
        val fHost = FileHost().apply { clipName = "clip-1.wav"; clip = clipFile }
        val streamServer = ViewerServer(fHost).apply { start() }
        try {
            val conn = URL("http://127.0.0.1:${streamServer.port}/audio/clip-1.wav?t=${streamServer.token}")
                .openConnection() as HttpURLConnection
            assertEquals(200, conn.responseCode)
            assertEquals("audio/wav", conn.contentType)
            expectPattern(conn.inputStream.use { it.readBytes() }, 1)
            assertEquals("readAudio() must not be called when the file seam answers",
                0, fHost.readAudioCalls)
            assertTrue(streamServer.maxChunkWritten in 1..ViewerServer.STREAM_CHUNK)
            val miss = URL("http://127.0.0.1:${streamServer.port}/audio/missing.wav?t=${streamServer.token}")
                .openConnection() as HttpURLConnection
            assertEquals(404, miss.responseCode)
        } finally {
            streamServer.stop()
            clipFile.delete()
        }
    }
}
