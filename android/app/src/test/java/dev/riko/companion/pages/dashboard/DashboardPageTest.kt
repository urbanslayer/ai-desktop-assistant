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
    ) : DashboardFetcher {
        val calls = mutableListOf<String>()
        val controls = mutableListOf<Pair<String, Boolean>>()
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

        override fun controlNowPlaying(button: String, local: Boolean) {
            controls += button to local
        }

        override fun fetchPicture(pathOrUrl: String): ByteArray? = null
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

    private fun buildPage(pageNumber: Int, host: FakeHost, fetcher: FakeFetcher): DashboardPage {
        activity = Robolectric.buildActivity(Activity::class.java).setup().visible().get()
        val root = FrameLayout(ctx)
        activity!!.setContentView(root)
        val binding = PageDashboardBinding.inflate(android.view.LayoutInflater.from(ctx), root, false)
        val p = DashboardPage(binding, pageNumber, host, fetcher, { host.visible }, { 50L })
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

    // ── clock + timers on page 1 ────────────────────────────

    @Test
    fun `page one shows a ticking clock and timer rows`() {
        val fetcher = FakeFetcher(
            timersResult = listOf(Timer(1, "pasta", "", System.currentTimeMillis() + 5 * 60_000, "pending")),
        )
        buildPage(1, FakeHost(), fetcher)
        advance(200)
        assertTrue("clock like HH:mm expected", texts().any { Regex("\\d{1,2}:\\d{2}").containsMatchIn(it) })
        assertTrue("timer label expected", texts().any { it == "pasta" })
        assertTrue("remaining time expected", texts().any { Regex("\\d+m").matches(it) })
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
