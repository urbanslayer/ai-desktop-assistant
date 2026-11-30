package dev.riko.companion

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.core.Prewarm
import dev.riko.companion.hub.HubClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * UX1 latency seam: POST /api/chat/prewarm on presence arrival / wake word /
 * PTT press-down / VAD speech start — debounced 30 s per source, fire-and-
 * forget, and an older hub's 404 (or any failure) must never touch the turn.
 */
class PrewarmTest {

    @Test
    fun `each trigger source fires once, repeats inside the window are dropped`() {
        val now = AtomicLong(0)
        val sent = mutableListOf<Pair<String?, String>>()
        val p = Prewarm(clock = { now.get() }, send = { persona, source ->
            sent += persona to source
        })
        p.trigger("jahoda", "presence")
        p.trigger("jahoda", "presence")            // same source, same instant
        p.trigger("jahoda", "ptt")                 // different source: fires
        now.set(29_999)
        p.trigger("jahoda", "presence")            // still inside 30 s
        now.set(30_000)
        p.trigger("jahoda", "presence")            // window elapsed: fires again
        now.set(30_001)
        p.trigger("riko", "wake")
        assertEquals(listOf("presence", "ptt", "presence", "wake"),
            sent.map { it.second })
        assertEquals(listOf("jahoda", "jahoda", "jahoda", "riko"),
            sent.map { it.first })
    }

    @Test
    fun `a throwing send is the caller's problem to swallow (contract doc)`() {
        // KioskSession wraps its send in io{}+catch; Prewarm itself stays dumb.
        val p = Prewarm(clock = { 0 }) { _, _ -> }
        p.trigger(null, "vad")
        p.trigger(null, "vad")
    }
}

@RunWith(RobolectricTestRunner::class)
class PrewarmSessionTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private var server: MockWebServer? = null
    private var session: KioskSession? = null
    private val prewarms = AtomicInteger()
    private val prewarmBodies = mutableListOf<String>()

    private class Ui : KioskSession.Ui {
        override fun onBubble(text: String) {}
        override fun onBubbleVoiceStart() {}
        override fun onBubbleVoiceEnd() {}
        override fun onChip(text: String) {}
        override fun onPersona(name: String, personaId: String) {}
        override fun onConnection(state: String) {}
        override fun onBusy(busy: Boolean) {}
        override fun onYesPrompt() {}
    }

    private fun startHub(prewardCode: Int) {
        val s = MockWebServer()
        s.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                if (path.startsWith("/api/chat/prewarm")) {
                    prewarms.incrementAndGet()
                    synchronized(prewarmBodies) { prewarmBodies += request.body.readUtf8() }
                    return MockResponse().setResponseCode(prewardCode)
                }
                return MockResponse().setResponseCode(200)
                    .setHeader("Content-Type", "application/json")
                    .setBody("{}")
            }
        }
        s.start()
        server = s
        Riko.settings.hubUrl = s.url("/").toString()
        Riko.secure.hubKey = "test-key"
    }

    @After
    fun tearDown() {
        session?.stop()
        session = null
        server?.shutdown()
        server = null
        prewarmBodies.clear()
        prewarms.set(0)
        Riko.settings.hubUrl = ""
        Riko.secure.hubKey = "" // do not leak the key into other test classes
    }

    private fun waitPrewarms(n: Int, ms: Long = 10_000): Boolean {
        val deadline = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < deadline) {
            if (prewarms.get() >= n) return true
            Thread.sleep(50)
        }
        return prewarms.get() >= n
    }

    @Test
    fun `prewarm hits the hub route once per source and never blocks`() {
        startHub(prewardCode = 202)
        session = KioskSession(ctx, Ui()).also {
            it.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        }
        session!!.prewarm("ptt")
        session!!.prewarm("ptt")   // debounced inside the 30 s window
        session!!.prewarm("wake")  // other source: still warms
        assertTrue("hub never saw a prewarm (got ${prewarms.get()})", waitPrewarms(2))
        assertEquals(2, prewarms.get())
        val bodies = synchronized(prewarmBodies) { prewarmBodies.toList() }
        assertTrue("source missing: $bodies",
            bodies.any { it.contains("\"source\":\"ptt\"") } &&
            bodies.any { it.contains("\"source\":\"wake\"") })
        val req = generateSequence { runCatching { server!!.takeRequest(0, TimeUnit.MILLISECONDS) }.getOrNull() }
            .first { it.path.orEmpty().startsWith("/api/chat/prewarm") }
        assertEquals("POST", req.method)
        assertEquals("/api/chat/prewarm", req.path)
        // auth like every other hub call (Bearer <key>)
        assertTrue("missing auth on ${req.headers}",
            req.getHeader("Authorization")?.contains("test-key") == true)
    }

    @Test
    fun `a 404 from an older hub is swallowed and the turn keeps going`() {
        startHub(prewardCode = 404)
        session = KioskSession(ctx, Ui()).also {
            it.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        }
        session!!.prewarm("presence")
        assertTrue("older hub should still have been asked once", waitPrewarms(1))
        // and a later trigger from another source still works (nothing poisoned):
        session!!.prewarm("vad")
        assertTrue(waitPrewarms(2))
    }

    @Test
    fun `unconfigured hub prewarms nothing`() {
        Riko.settings.hubUrl = ""
        session = KioskSession(ctx, Ui()).also {
            it.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        }
        session!!.prewarm("ptt")
        Thread.sleep(300)
        assertEquals(0, prewarms.get())
    }
}
