package dev.riko.companion

import android.content.Context
import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.core.AppSettings
import dev.riko.companion.hub.HubClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.text.SimpleDateFormat
import java.util.Collections
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * TL1 (owner incident 2026-12-07, docs/ANDROID.md "Round TL1"): the periodic
 * 15 s re-register rewound the events cursor to 0 and re-played the last timer
 * turn from the hub's ring forever. These drive a REAL KioskSession against a
 * scripted MockWebServer hub (docs/API.md "Events long-poll" contract).
 *
 * Rules proven here:
 *  - the cursor is synced to the hub's `last` on first connect and NEVER
 *    rewinds on a re-register (an old ring timer turn is voiced 0 times);
 *  - a timer turn published after connect is voiced exactly once, even when
 *    the hub re-delivers the same page forever (once-per-process memory);
 *  - a timer turn whose own `time` is older than ~2 min is never voiced;
 *  - a hub restart (`last` drops below the cursor) resyncs without replay.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class KioskTimerReplayTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private val main get() = shadowOf(Looper.getMainLooper())

    // ── scripted hub (docs/API.md) ───────────────────────────

    private class FakeHub : Dispatcher() {
        val registers = AtomicInteger()
        val chats = AtomicInteger()
        val eventAfters = Collections.synchronizedList(mutableListOf<Long>())

        /** What GET /api/events?after=X answers: (events, last). */
        @Volatile
        var eventsFor: (Long) -> Pair<JSONArray, Long> = { JSONArray() to 0L }

        override fun dispatch(request: RecordedRequest): MockResponse {
            val path = request.path ?: "/"
            val method = request.method ?: "GET"
            return when {
                path.startsWith("/api/health") -> ok("""{"ok":true}""")
                method == "POST" && path.contains("/register") -> {
                    registers.incrementAndGet(); ok("""{"heartbeat_seconds":30}""")
                }
                method == "POST" && path.contains("/heartbeat") -> ok("{}")
                method == "POST" && path.startsWith("/api/chat") -> {
                    chats.incrementAndGet()
                    ok("""{"reply":"ok","speech":"ok","persona":"riko","state_version":1}""")
                }
                path.startsWith("/api/state") -> ok(
                    """{"version":1,"active":{"id":"","name":""},"personas":[]}""",
                )
                path.startsWith("/api/personas") -> ok("[]")
                path == "/api/clients" -> ok("""{"clients":[]}""")
                method == "GET" && path.contains("/requests") -> {
                    Thread.sleep(40); ok("""{"requests":[]}""")
                }
                path.startsWith("/api/events") -> {
                    val after = path.substringAfter("after=").substringBefore("&").toLongOrNull()
                        ?: -7L
                    eventAfters += after
                    Thread.sleep(20) // don't let the empty long-poll starve other routes
                    val (arr, last) = eventsFor(after)
                    ok("""{"events":$arr,"last":$last}""")
                }
                else -> MockResponse().setResponseCode(404).setBody("{}")
            }
        }

        private fun ok(body: String) = MockResponse()
            .setHeader("Content-Type", "application/json").setBody(body)

        fun sawAfter(v: Long): Boolean = synchronized(eventAfters) { eventAfters.contains(v) }
    }

    private class CountingUi : KioskSession.Ui {
        @Volatile var timerVoiced = 0
        val bubbles = Collections.synchronizedList(mutableListOf<String>())
        override fun onBubble(text: String) { bubbles += text }
        override fun onChip(text: String) {}
        override fun onPersona(name: String, personaId: String) {}
        override fun onConnection(state: String) {}
        override fun onBusy(busy: Boolean) {}
        override fun onTimerTurnVoiced() { timerVoiced++ }
    }

    private lateinit var server: MockWebServer
    private lateinit var hub: FakeHub
    private var session: KioskSession? = null

    @Before
    fun setUp() {
        KioskSession.clearTimerTurnMemory()
        ProcessOnce.greeted = false
        server = MockWebServer().also { it.dispatcher = FakeHub().also { h -> hub = h } }
        server.start()
        Riko.settings.hubUrl = server.url("/").toString()
        Riko.settings.avatarSide = AppSettings.AVATAR_OFF // strip path: no WebView
        Riko.settings.speechBubble = true
    }

    @After
    fun tearDown() {
        session?.stop()
        session = null
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        server.shutdown()
    }

    /** Pump the paused main looper (KioskSession posts its UI on main) + real time. */
    private fun awaitUntil(ms: Long = 10_000, cond: () -> Boolean): Boolean {
        val deadline = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < deadline) {
            main.idleFor(30, TimeUnit.MILLISECONDS)
            Thread.sleep(30)
            if (cond()) return true
        }
        return cond()
    }

    private fun startSession(ui: KioskSession.Ui): KioskSession =
        KioskSession(ctx, ui).also { s ->
            session = s
            s.start(CoroutineScope(Dispatchers.IO))
        }

    private fun hubUrlClient(): HubClient = HubClient(Riko.settings.hubUrl) { "" }

    /** A hub `turn_finished` origin=timer event exactly like the hub publishes. */
    private fun timerEvent(seq: Long, ageSeconds: Long, messageId: Long): JSONObject {
        val fmt = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss", Locale.US)
            .apply { timeZone = TimeZone.getTimeZone("UTC") }
        return JSONObject()
            .put("seq", seq)
            .put("time", fmt.format(Date(System.currentTimeMillis() - ageSeconds * 1000)))
            .put("type", "turn_finished")
            .put("persona", "riko")
            .put("origin", "timer")
            .put("timer", JSONObject().put("id", 9).put("label", "Flight nudge"))
            .put("message_id", messageId)
            .put("reply", "Flight nudge")
            .put("audio_url", JSONObject.NULL)
    }

    private fun page(vararg events: JSONObject, last: Long): Pair<JSONArray, Long> =
        JSONArray().apply { events.forEach { put(it) } } to last

    // ── rule 1: the cursor never rewinds on a re-register ─────

    @Test
    fun `re-registering never rewinds the events cursor or replays an old timer turn`() {
        // The ring holds ONE timer turn (seq 42) whose time is only seconds old:
        // the once-per-process memory would NOT swallow it — only the cursor
        // rule keeps the kiosk silent. Any events(0) would deliver it (old bug).
        hub.eventsFor = { after ->
            if (after < 42) page(timerEvent(42, 5, 942), last = 42)
            else page(last = 42)
        }
        val ui = CountingUi()
        val s = startSession(ui)

        assertTrue("never connected", awaitUntil { hub.registers.get() >= 1 })
        assertTrue("first connect must sync the cursor with an after=huge wait=0 read",
            awaitUntil { hub.sawAfter(Long.MAX_VALUE) })
        assertTrue("cursor must sit at the hub's last", awaitUntil { hub.sawAfter(42L) })

        // the periodic re-register itself (same code path as the 15 s loop):
        repeat(4) { s.refreshNow(); Thread.sleep(150) }
        assertTrue("re-register must still happen", awaitUntil { hub.registers.get() >= 5 })
        Thread.sleep(300)

        assertEquals("old ring timer turn must never be voiced", 0, ui.timerVoiced)
        assertFalse("the cursor must never rewind to 0", hub.sawAfter(0L))
    }

    // ── rule 1b: a timer turn after connect plays exactly once ──

    @Test
    fun `a timer turn published after connect is voiced exactly once across re-registers`() {
        hub.eventsFor = { after ->
            when {
                after == Long.MAX_VALUE -> page(last = 42) // the first-sync read, pre-fire
                after >= 43 -> page(last = 43)
                after == 42L -> page(timerEvent(43, 0, 943), last = 43) // just fired
                else -> page(timerEvent(42, 5, 942), last = 42) // pre-fire ring
            }
        }
        val ui = CountingUi()
        val s = startSession(ui)

        assertTrue("the live timer turn never played", awaitUntil { ui.timerVoiced >= 1 })
        assertEquals("voiced exactly once", 1, ui.timerVoiced)

        repeat(4) { s.refreshNow(); Thread.sleep(150) }
        assertTrue(awaitUntil { hub.registers.get() >= 5 })
        Thread.sleep(300)

        assertEquals("re-registers must not voice it again", 1, ui.timerVoiced)
        assertEquals("the bubble showed the line once", 1,
            synchronized(ui.bubbles) { ui.bubbles.count { it == "Flight nudge" } })
        assertFalse("no rewind to 0 across the whole run", hub.sawAfter(0L))
    }

    @Test
    fun `one timer turn is never voiced twice in a process even if the hub re-delivers it`() {
        // A hub that (wrongly) keeps returning the SAME fresh page for every
        // cursor: the once-per-process turn memory is the belt.
        hub.eventsFor = { page(timerEvent(43, 0, 943), last = 43) }
        val ui = CountingUi()
        startSession(ui)

        assertTrue("never played", awaitUntil { ui.timerVoiced >= 1 })
        Thread.sleep(700) // many redeliveries at the dispatcher level
        assertEquals("redelivered page voiced exactly once", 1, ui.timerVoiced)
        assertTrue(hub.sawAfter(43L))
    }

    // ── rule 3: an ancient timer turn is never voiced ─────────

    @Test
    fun `a timer turn older than two minutes is never voiced`() {
        val stale = timerEvent(44, 600, 944) // time = now − 10 min
        hub.eventsFor = { page(stale, last = 44) } // hub redelivers it to every poll
        val ui = CountingUi()
        startSession(ui)

        assertTrue("cursor did not reach 44", awaitUntil { hub.sawAfter(44L) })
        Thread.sleep(400)
        assertEquals("a stale ring leftover must stay silent", 0, ui.timerVoiced)
        assertFalse("its bubble must not show either",
            synchronized(ui.bubbles) { ui.bubbles.any { it == "Flight nudge" } })
    }

    // ── rule 1c: hub restart → resync without replay ───────────

    @Test
    fun `a hub restart drops the cursor to the new last without replaying that backlog`() {
        val restarted = java.util.concurrent.atomic.AtomicBoolean(false)
        val ring3 = timerEvent(3, 900, 703) // old timer turn of the NEW ring
        hub.eventsFor = { after ->
            when {
                !restarted.get() ->
                    if (after < 42) page(timerEvent(42, 900, 942), last = 100)
                    else page(last = 100)
                after > 50 -> page(last = 5)  // `last` below the cursor: hub restarted
                after < 3 -> page(ring3, last = 5)
                else -> page(last = 5)
            }
        }
        val ui = CountingUi()
        startSession(ui)

        assertTrue("cursor never reached the old 100", awaitUntil { hub.sawAfter(100L) })
        restarted.set(true)

        assertTrue("cursor must resync to the restarted last (5)",
            awaitUntil { hub.sawAfter(5L) })
        Thread.sleep(300)
        assertEquals("the restarted ring's backlog must not be replayed", 0, ui.timerVoiced)
        assertFalse("still no rewind to 0", hub.sawAfter(0L))
        val lastAfters = synchronized(hub.eventAfters) { hub.eventAfters.takeLast(5) }
        assertTrue("polls must ride the new cursor, not 100",
            lastAfters.all { it <= 5L })
    }

    // ── rule 2: healthy loops survive the periodic re-register ──

    @Test
    fun `a re-register does not tear down a healthy events loop`() {
        hub.eventsFor = { page(last = 10) }
        val s = startSession(CountingUi())
        assertTrue(awaitUntil { hub.registers.get() >= 1 })
        assertTrue("events loop must reach a steady cursor", awaitUntil { hub.sawAfter(10L) })
        Thread.sleep(200) // let heartbeat/events/requests jobs all be in flight
        val before = s.debugLoopJobs()
        assertNotNull("heartbeat job", before.first)
        assertNotNull("events job", before.second)
        assertNotNull("requests job", before.third)
        assertTrue("events loop must be running", before.second!!.isActive)

        repeat(4) { s.refreshNow(); Thread.sleep(150) }
        assertTrue(awaitUntil { hub.registers.get() >= 5 })
        Thread.sleep(200)

        val after = s.debugLoopJobs()
        assertSame("re-register must keep the SAME heartbeat job", before.first, after.first)
        assertSame("re-register must keep the SAME events job", before.second, after.second)
        assertSame("re-register must keep the SAME requests job", before.third, after.third)
        assertTrue(after.second!!.isActive)
        // and the loop was never re-entered: exactly one cursor sync so far
        val syncs = synchronized(hub.eventAfters) {
            hub.eventAfters.count { it == Long.MAX_VALUE }
        }
        assertEquals("one cursor sync for the whole process", 1, syncs)
    }
}
