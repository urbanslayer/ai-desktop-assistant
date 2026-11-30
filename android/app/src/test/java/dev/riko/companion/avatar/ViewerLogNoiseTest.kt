package dev.riko.companion.avatar

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.shadows.ShadowLog
import java.net.HttpURLConnection
import java.net.URL

/**
 * UX1 log flood (reviewer: `D/Riko.viewer: GET /next auth=true` + `-> 200
 * application/json 26B` ~7x/second drowned the turn's own log lines): the
 * page's 150 ms /next polling must produce NO logcat traffic while idle —
 * only polls that actually deliver audio/events log, plus errors (auth).
 */
@RunWith(RobolectricTestRunner::class)
class ViewerLogNoiseTest {

    private class StubHost : ViewerHost {
        override fun readStatic(path: String) = if (path == "index.html") "x".toByteArray() else null
        override fun readAudio(name: String) = null
        override fun settingsJson() = JSONObject()
        override fun avatarBytes() = null
        override fun onSay(text: String) {}
        override fun onControl(cmd: String, body: JSONObject) = null
        override fun onPagePoll(ready: Boolean) {}
        override fun onClipDone(reason: String, clip: String?) {}
    }

    private val server = ViewerServer(StubHost())

    @After
    fun tearDown() = server.stop()

    private fun get(path: String): Int {
        val conn = URL("http://127.0.0.1:${server.port}$path").openConnection()
            as HttpURLConnection
        conn.requestMethod = "GET"
        conn.setRequestProperty("Connection", "close")
        val code = conn.responseCode
        (if (code in 200..399) conn.inputStream else conn.errorStream)
            ?.use { it.readBytes() }
        return code
    }

    private fun viewerLogs(): List<String> =
        ShadowLog.getLogsForTag("Riko.viewer").map { it.msg }

    @Test
    fun `idle next polls log nothing, delivered polls log once`() {
        ShadowLog.clear()
        server.start()
        repeat(20) { get("/next?t=${server.token}") }   // the page, idle
        assertEquals("idle polls must be silent: ${viewerLogs()}", emptyList<String>(), viewerLogs())

        server.pushEvent(JSONObject().put("type", "say").put("text", "hi"))
        get("/next?t=${server.token}")                   // the poll that lands it
        val lines = viewerLogs()
        assertEquals("one line for the delivered poll: $lines", 1, lines.size)
        assertTrue("the line must say what went out: $lines",
            lines[0].contains("/next") && lines[0].contains("say"))
    }

    @Test
    fun `auth failures on polls still log (errors are not noise)`() {
        ShadowLog.clear()
        server.start()
        repeat(5) { get("/next?t=wrong") }
        val lines = viewerLogs()
        val polls = lines.filter { it.contains("/next") }
        assertTrue("rejected polls must still be visible: $lines", polls.size >= 5)
        assertTrue(polls.any { it.contains("auth=false") })
    }

    @Test
    fun `static and clip traffic keeps its normal breadcrumbs`() {
        ShadowLog.clear()
        server.start()
        get("/?android=1&t=${server.token}")
        assertTrue("non-/next requests still log: ${viewerLogs()}",
            viewerLogs().any { it.contains("GET /") })
    }
}
