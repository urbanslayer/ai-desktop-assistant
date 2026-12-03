package dev.riko.companion.pages.dashboard

import android.app.Activity
import android.content.Context
import android.os.Looper
import android.widget.FrameLayout
import android.widget.ImageButton
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.databinding.PageDashboardBinding
import dev.riko.companion.hub.HaEntity
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.pages.PageHost
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/**
 * A6 page behaviour (docs/ANDROID.md "Dashboard widgets"): a dashboard page
 * polls ONLY while it is the visible page, renders the tile states the spec
 * demands (pin hint, Home Assistant offline, hub error wording), and routes
 * the now-playing controls to the layer that owns the session.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class DashboardPageTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private class FakeHost(var visible: Boolean = true) : PageHost {
        override fun openSettingsFromLongPress() {}
        override fun addPersonaListener(listener: (String) -> Unit) {}
        override fun addConnectionListener(listener: (String) -> Unit) {}
        override fun currentConnection() = "online"
        override fun currentPersonaName() = "Riko"
        override fun dashboardVisible(page: Int) = visible
    }

    private class FakeFetcher(
        var timersResult: List<Timer> = emptyList(),
        var timersFail: Throwable? = null,
        var localResult: LocalMedia? = null,
        var hubResult: SpotifyNow? = null,
        var nowFail: Throwable? = null,
        var haResult: List<HaTile>? = null,
        var haFail: Throwable? = null,
        var haFresh: HaTile? = null,
        var inApp: InAppMedia? = null,
        var inAppBitmap: android.graphics.Bitmap? = null,
    ) : DashboardFetcher {
        val calls = mutableListOf<String>()
        val controls = mutableListOf<Pair<String, Boolean>>()
        val sourcedControls = mutableListOf<Triple<String, NowSource, Boolean>>()
        val inAppListeners = mutableListOf<() -> Unit>()
        val haActions = mutableListOf<Pair<String, String>>()

        override fun timers(): List<Timer> {
            calls += "timers"
            timersFail?.let { throw it }
            return timersResult
        }

        override fun localMedia(): LocalMedia? {
            calls += "local"
            nowFail?.let { throw it }
            return localResult
        }

        override fun spotifyNow(): SpotifyNow? {
            calls += "spotify"
            nowFail?.let { throw it }
            return hubResult
        }

        override fun haTiles(): List<HaTile>? {
            calls += "ha"
            haFail?.let { throw it }
            // like the real hub: after an action the state actually changed
            if (haActions.isNotEmpty() && haFresh != null) return listOf(haFresh!!)
            return haResult
        }

        override fun haAction(entityId: String, action: String): HaTile {
            haActions += entityId to action
            return haFresh ?: HaTile.Toggle(entityId, "x", on = true, stateText = "on")
        }

        override fun inAppMedia(): InAppMedia? = inApp

        override fun inAppArt(): android.graphics.Bitmap? = inAppBitmap

        override fun watchInApp(listener: () -> Unit): () -> Unit {
            inAppListeners += listener
            return { inAppListeners -= listener }
        }

        /** Like the real store: a change notifies watchers on main. */
        fun changeInApp(media: InAppMedia?, art: android.graphics.Bitmap? = inAppBitmap) {
            inApp = media
            inAppBitmap = art
            inAppListeners.toList().forEach { it() }
        }

        override fun controlNowPlaying(button: String, source: NowSource, playing: Boolean) {
            controls += button to (source == NowSource.LOCAL)
            sourcedControls += Triple(button, source, playing)
        }

        override fun fetchPicture(pathOrUrl: String): ByteArray? = null

        /** Race seam: when set, maPlayers() (an IO-thread hop inside the
         *  poll) signals [maEntered] and blocks until [maGate] opens. */
        @Volatile var maEntered: java.util.concurrent.CountDownLatch? = null
        @Volatile var maGate: java.util.concurrent.CountDownLatch? = null

        override fun maPlayers(): dev.riko.companion.hub.MaPlayers? {
            calls += "ma"
            maEntered?.countDown()
            maGate?.await(5, TimeUnit.SECONDS)
            return null
        }
    }

    private var activity: Activity? = null
    private var page: DashboardPage? = null

    @Before
    fun setUp() {
        dev.riko.companion.Riko.settings.dashboardPages = 2
        dev.riko.companion.Riko.settings.dashboardTilePages = ""
    }

    @After
    fun tearDown() {
        page?.stop()
        activity?.finish()
        dev.riko.companion.Riko.settings.dashboardTilePages = ""
    }

    private fun buildPage(pageNumber: Int, host: FakeHost, fetcher: FakeFetcher, pollMs: Long = 50L): DashboardPage {
        activity = Robolectric.buildActivity(Activity::class.java).setup().visible().get()
        val root = FrameLayout(ctx)
        activity!!.setContentView(root)
        val binding = PageDashboardBinding.inflate(android.view.LayoutInflater.from(ctx), root, false)
        val p = DashboardPage(binding, pageNumber, host, fetcher, { host.visible }, { pollMs })
        root.addView(p.binding.root)
        page = p
        return p
    }

    /** Run the (virtual) main looper, letting real IO-thread hops land. */
    private fun advance(ms: Long) {
        val end = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < end) {
            shadowOf(Looper.getMainLooper()).idleFor(20, TimeUnit.MILLISECONDS)
            Thread.sleep(5)
        }
    }

    private fun texts(): List<String> {
        val out = mutableListOf<String>()
        fun walk(v: android.view.View) {
            if (v is TextView) out += v.text.toString()
            if (v is android.view.ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i))
        }
        walk(page!!.binding.root)
        return out
    }

    // ── polling gate ────────────────────────────────────────

    @Test
    fun `page polls while visible and stops dead when hidden`() {
        val host = FakeHost(visible = true)
        val fetcher = FakeFetcher()
        buildPage(2, host, fetcher) // default layout: page 2 = HA only
        advance(300)
        val seenWhileVisible = fetcher.calls.count { it == "ha" }
        assertTrue("expected ha polls while visible, got ${fetcher.calls}", seenWhileVisible >= 2)
        assertFalse("clock page must not fetch timers", fetcher.calls.any { it == "timers" })

        host.visible = false
        fetcher.calls.clear()
        advance(400)
        assertEquals("hidden page must do nothing: ${fetcher.calls}", emptyList<String>(), fetcher.calls)

        host.visible = true
        advance(200)
        assertTrue("polling must resume when visible again", fetcher.calls.any { it == "ha" })
    }

    // ── tile content states ─────────────────────────────────

    @Test
    fun `empty pin list shows the pin hint`() {
        val fetcher = FakeFetcher(haResult = null)
        buildPage(2, FakeHost(), fetcher)
        advance(200)
        assertTrue(
            "expected pin hint in ${texts()}",
            texts().any { it.contains("Pin Home Assistant entities") },
        )
    }

    @Test
    fun `HA offline says Home Assistant offline`() {
        val fetcher = FakeFetcher(haFail = HaOfflineException())
        buildPage(2, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it.contains("Home Assistant offline") })
    }

    @Test
    fun `hub unreachable reuses the hub error wording`() {
        val fetcher = FakeFetcher(
            haFail = HubException(HubErrorKind.NETWORK, 0, "down"),
        )
        buildPage(2, FakeHost(), fetcher)
        advance(200)
        assertTrue("expected 'hub unreachable' chip wording, got ${texts()}", texts().any { it == "hub unreachable" })
    }

    @Test
    fun `pinned entities render tiles and a press posts the hub action`() {
        val fetcher = FakeFetcher(
            haResult = listOf(
                HaTile.Toggle("light.kitchen", "kitchen", on = false, stateText = "off"),
            ),
        )
        buildPage(2, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it == "kitchen" })
        // flip the switch (no Switch widget walk needed: call the page's seam)
        val sw = findSwitch(page!!.binding.root)
        assertTrue("expected a toggle switch on the light tile", sw != null)
        sw!!.isChecked = true
        shadowOf(Looper.getMainLooper()).idle()
        advance(100)
        assertEquals(listOf("light.kitchen" to "turn_on"), fetcher.haActions)
    }

    // ── clock + timers (DB1: chips in the info strip) on page 1 ──

    @Test
    fun `page one shows a ticking clock and timer chips`() {
        val fetcher = FakeFetcher(
            timersResult = listOf(Timer(1, "pasta", "", System.currentTimeMillis() + 5 * 60_000, "pending")),
        )
        buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue("clock like HH:mm expected", texts().any { Regex("\\d{1,2}:\\d{2}").containsMatchIn(it) })
        // DB1: one chip "label m:ss" ("pasta 4:59") in the strip
        assertTrue("timer chip expected in ${texts()}", texts().any { Regex("pasta \\d:\\d{2}").matches(it) })
    }

    @Test
    fun `empty timers say no timers`() {
        buildPage(1, FakeHost(), FakeFetcher(timersResult = emptyList()))
        advance(200)
        assertTrue(texts().any { it == "No timers" })
    }

    // ── now playing: source + control routing ───────────────

    @Test
    fun `nothing anywhere shows nothing playing`() {
        buildPage(1, FakeHost(), FakeFetcher())
        advance(200)
        assertTrue(texts().any { it == "Nothing playing" })
    }

    @Test
    fun `live empty hub snapshot shows nothing playing, never Spotify`() {
        // The real idle shape of GET /api/spotify/now-playing (A6b review):
        // must NOT render a "Spotify" title with the art placeholder.
        val fetcher = FakeFetcher(hubResult = SpotifyNow(false, "", "", "", ""))
        buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue("expected idle wording, got ${texts()}", texts().any { it == "Nothing playing" })
        assertTrue("no fabricated track title expected: ${texts()}", texts().none { it == "Spotify" })
    }

    @Test
    fun `idle hub snapshot shows the hub device name small`() {
        val fetcher = FakeFetcher(hubResult = SpotifyNow(false, "", "", "", "Kitchen"))
        buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it == "Nothing playing" })
        assertTrue(texts().any { it == "Kitchen" })
    }

    @Test
    fun `playing without art keeps the note placeholder`() {
        val fetcher = FakeFetcher(hubResult = SpotifyNow(true, "Hub Song", "Hub Artist", "", "Kitchen"))
        val p = buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it == "Hub Song" })
        // The art view must hold a real placeholder drawable (the music
        // note), not a null/error image.
        var art: android.widget.ImageView? = null
        fun walk(v: android.view.View) {
            if (v is android.widget.ImageView && v.scaleType == android.widget.ImageView.ScaleType.CENTER_CROP) art = v
            if (v is android.view.ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i))
        }
        walk(p.binding.root)
        org.junit.Assert.assertNotNull("now-playing art view missing", art)
        org.junit.Assert.assertNotNull("placeholder drawable expected", art!!.drawable)
    }

    @Test
    fun `local session owns the control buttons when it plays`() {
        val fetcher = FakeFetcher(localResult = LocalMedia("S", "A", playing = true, "fm.player"))
        val p = buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it == "S" })
        pressPlayPause(p)
        advance(100)
        assertEquals(listOf("play_pause" to true), fetcher.controls)
    }

    @Test
    fun `hub snapshot owns the buttons when nothing plays locally`() {
        val fetcher = FakeFetcher(
            hubResult = SpotifyNow(true, "Hub Song", "Hub Artist", "", "Kitchen"),
        )
        val p = buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it == "Hub Song" })
        pressPlayPause(p)
        advance(100)
        assertEquals(listOf("play_pause" to false), fetcher.controls)
    }

    @Test
    fun `hub down puts the error wording on the now playing tile`() {
        val fetcher = FakeFetcher(
            nowFail = HubException(HubErrorKind.UNAUTHORIZED, 401, "key"),
        )
        buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue(texts().any { it == "Hub key is wrong" })
    }

    // ── MA2c: in-app Music Assistant (Sendspin) player ──────

    private fun artView(p: DashboardPage): android.widget.ImageView {
        var art: android.widget.ImageView? = null
        fun walk(v: android.view.View) {
            if (v is android.widget.ImageView && v.scaleType == android.widget.ImageView.ScaleType.CENTER_CROP) art = v
            if (v is android.view.ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i))
        }
        walk(p.binding.root)
        return art!!
    }

    private fun tinyBitmap() = android.graphics.Bitmap.createBitmap(8, 8, android.graphics.Bitmap.Config.RGB_565)

    @Test
    fun `in-app player playing owns the tile with its bitmap art and controller buttons`() {
        val bmp = tinyBitmap()
        val fetcher = FakeFetcher(
            localResult = LocalMedia("Other App Song", "X", playing = true, "fm.player"),
            hubResult = SpotifyNow(true, "Hub Song", "Hub Artist", "https://art.example/a.jpg", "Kitchen"),
            inApp = InAppMedia("Lion -May'n Ver.-", "May'n", "", playing = true),
            inAppBitmap = bmp,
        )
        val p = buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue("in-app title expected in ${texts()}", texts().any { it == "Lion -May'n Ver.-" })
        assertTrue(texts().any { it == "May'n" })
        assertTrue("other sources must not show", texts().none { it == "Hub Song" || it == "Other App Song" })
        val d = artView(p).drawable as android.graphics.drawable.BitmapDrawable
        org.junit.Assert.assertSame("tile shows the in-app bitmap", bmp, d.bitmap)

        assertEquals("playing shows the pause icon", dev.riko.companion.R.drawable.ic_tile_pause, iconOf(findPlayPause(p)))
        pressPlayPause(p)
        advance(100)
        assertEquals(listOf(Triple("play_pause", NowSource.SENDSPIN, true)), fetcher.sourcedControls)
        // truthful state: no optimistic flip, the server's update decides
        assertEquals(dev.riko.companion.R.drawable.ic_tile_pause, iconOf(findPlayPause(p)))
        // (other sources stop, else a playing one would outrank a paused in-app)
        fetcher.localResult = null
        fetcher.hubResult = null
        advance(150)
        fetcher.changeInApp(InAppMedia("Lion -May'n Ver.-", "May'n", "", playing = false))
        advance(50)
        assertEquals("server paused → play icon", dev.riko.companion.R.drawable.ic_tile_play, iconOf(findPlayPause(p)))
        assertTrue("paused in-app keeps its title", texts().any { it == "Lion -May'n Ver.-" })
    }

    private fun iconOf(b: ImageButton): Int = shadowOf(b.drawable).createdFromResId

    @Test
    fun `a playing in-app player wins even while the hub is down`() {
        val fetcher = FakeFetcher(
            nowFail = HubException(HubErrorKind.NETWORK, 0, "down"),
            inApp = InAppMedia("Lion", "May'n", "", playing = true),
        )
        buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue("got ${texts()}", texts().any { it == "Lion" })
        assertTrue(texts().none { it == "hub unreachable" })
    }

    @Test
    fun `track skip on the in-app player shows at once without waiting for a poll`() {
        val fetcher = FakeFetcher(inApp = InAppMedia("Track One", "May'n", "", playing = true))
        val p = buildPage(1, FakeHost(), fetcher, pollMs = 600_000L)
        advance(200)
        assertTrue(texts().any { it == "Track One" })
        val polls = fetcher.calls.count { it == "spotify" }
        val newArt = tinyBitmap()
        fetcher.changeInApp(InAppMedia("Track Two", "May'n", "Album", playing = true), newArt)
        advance(60)
        assertTrue("skip must show at once: ${texts()}", texts().any { it == "Track Two" })
        assertTrue("album rides the small line: ${texts()}", texts().any { it == "May'n · Album" })
        org.junit.Assert.assertSame(newArt, (artView(p).drawable as android.graphics.drawable.BitmapDrawable).bitmap)
        assertEquals("no extra hub poll for a skip", polls, fetcher.calls.count { it == "spotify" })

        // player disconnects → falls back to the polled layers (nothing)
        fetcher.changeInApp(null, null)
        advance(60)
        assertTrue(texts().any { it == "Nothing playing" })
    }

    @Test
    fun `hidden or stopped page ignores in-app changes and unsubscribes`() {
        val host = FakeHost(visible = true)
        val fetcher = FakeFetcher(inApp = InAppMedia("A", "B", "", playing = true))
        val p = buildPage(1, host, fetcher)
        advance(200)
        assertEquals(1, fetcher.inAppListeners.size)
        host.visible = false
        fetcher.changeInApp(InAppMedia("Hidden change", "B", "", playing = true))
        advance(60)
        assertTrue(texts().none { it == "Hidden change" })
        p.stop()
        assertEquals("stop() must unsubscribe", 0, fetcher.inAppListeners.size)
    }

    @Test
    fun `a poll in flight when the page hides never renders an in-app change`() {
        // Race (MA3 merge gate): a poll that started while visible finishes
        // after the page was hidden; its completion must not re-pick the
        // source from the (now changed) in-app snapshot and render it.
        val host = FakeHost(visible = true)
        val fetcher = FakeFetcher(inApp = InAppMedia("A", "B", "", playing = true))
        buildPage(1, host, fetcher, pollMs = 50L)
        advance(200)
        assertTrue(texts().any { it == "A" })

        val entered = java.util.concurrent.CountDownLatch(1)
        val gate = java.util.concurrent.CountDownLatch(1)
        fetcher.maEntered = entered
        fetcher.maGate = gate
        val deadline = System.currentTimeMillis() + 3_000
        while (entered.count > 0 && System.currentTimeMillis() < deadline) advance(20)
        assertEquals("a poll must be blocked inside maPlayers()", 0L, entered.count)

        host.visible = false
        fetcher.changeInApp(InAppMedia("Hidden change", "B", "", playing = true))
        fetcher.maEntered = null
        fetcher.maGate = null
        gate.countDown() // the in-flight poll completes while hidden
        advance(300)
        assertTrue("hidden page rendered a change: ${texts()}", texts().none { it == "Hidden change" })
        assertTrue("hidden page keeps what it showed: ${texts()}", texts().any { it == "A" })

        host.visible = true
        advance(300)
        assertTrue("visible again must show the change: ${texts()}", texts().any { it == "Hidden change" })
    }

    private fun findPlayPause(p: DashboardPage): ImageButton {
        var found: ImageButton? = null
        fun walk(v: android.view.View) {
            if (v is ImageButton && v.contentDescription?.toString() == "Play or pause") found = v
            if (v is android.view.ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i))
        }
        walk(p.binding.root)
        return found!!
    }

    private fun pressPlayPause(p: DashboardPage) {
        var found: ImageButton? = null
        fun walk(v: android.view.View) {
            if (v is ImageButton && v.contentDescription?.toString() == "Play or pause") found = v
            if (v is android.view.ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i))
        }
        walk(p.binding.root)
        assertNotNull(found)
        found!!.performClick()
    }

    private fun findSwitch(v: android.view.View): android.widget.Switch? {
        if (v is android.widget.Switch) return v
        if (v is android.view.ViewGroup) {
            for (i in 0 until v.childCount) {
                val s = findSwitch(v.getChildAt(i))
                if (s != null) return s
            }
        }
        return null
    }

    private fun assertNotNull(o: Any?) {
        org.junit.Assert.assertNotNull(o)
    }

    @Test
    fun `ha action response updates the tile immediately`() {
        val fetcher = FakeFetcher(
            haResult = listOf(HaTile.Toggle("light.kitchen", "kitchen", on = false, stateText = "off")),
            haFresh = HaEntity("light.kitchen", "kitchen", "light", "on", org.json.JSONObject())
                .let(::haTile),
        )
        val p = buildPage(2, FakeHost(), fetcher)
        advance(200)
        findSwitch(p.binding.root)!!.isChecked = true
        advance(100)
        val sw = findSwitch(p.binding.root)!!
        assertTrue("tile must reflect the hub's fresh state", sw.isChecked)
        assertFalse(fetcher.haActions.isEmpty())
    }
}
