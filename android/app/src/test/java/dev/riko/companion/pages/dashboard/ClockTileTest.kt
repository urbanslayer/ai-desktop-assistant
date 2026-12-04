package dev.riko.companion.pages.dashboard

import android.app.Activity
import android.content.Context
import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.R
import dev.riko.companion.databinding.PageDashboardBinding
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.pages.PageHost
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.util.Calendar
import java.util.Locale
import java.util.concurrent.TimeUnit

/**
 * Round HOME1 (owner: the Home page was redundant): the dashboard clock tile
 * took over what the Home page owned — no "Clock" heading, the date WITH the
 * year, the hub-connection + persona status line following the shell's
 * listeners (unsubscribed on detach), and the 1.5 s long-press → Settings.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class ClockTileTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    /** A host with REAL listener lists (KioskActivity semantics). */
    private class Host : PageHost {
        val persona = mutableListOf<(String) -> Unit>()
        val connection = mutableListOf<(String) -> Unit>()
        var conn = "online"
        var name = "Riko"
        var settingsOpens = 0
        override fun openSettingsFromLongPress() {
            settingsOpens++
        }
        override fun addPersonaListener(listener: (String) -> Unit) {
            persona += listener
        }
        override fun addConnectionListener(listener: (String) -> Unit) {
            connection += listener
        }
        override fun removePersonaListener(listener: (String) -> Unit) {
            persona -= listener
        }
        override fun removeConnectionListener(listener: (String) -> Unit) {
            connection -= listener
        }
        override fun currentConnection() = conn
        override fun currentPersonaName() = name
        override fun dashboardVisible(page: Int) = true

        fun setConnection(s: String) {
            conn = s
            connection.toList().forEach { it(s) }
        }

        fun setPersona(s: String) {
            name = s
            persona.toList().forEach { it(s) }
        }
    }

    private class Fake : DashboardFetcher {
        override fun timers(): List<Timer> = emptyList()
        override fun localMedia(): LocalMedia? = null
        override fun spotifyNow(): SpotifyNow? = null
        override fun inAppMedia(): InAppMedia? = null
        override fun inAppArt(): android.graphics.Bitmap? = null
        override fun watchInApp(listener: () -> Unit): () -> Unit = {}
        override fun haTiles(): List<HaTile>? = null
        override fun haAction(entityId: String, action: String): HaTile = throw UnsupportedOperationException()
        override fun controlNowPlaying(button: String, source: NowSource, playing: Boolean) {}
        override fun fetchPicture(pathOrUrl: String): ByteArray? = null
    }

    private var activity: Activity? = null
    private var page: DashboardPage? = null
    private lateinit var root: FrameLayout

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

    private fun build(host: Host, pageNumber: Int = 1): DashboardPage {
        activity = Robolectric.buildActivity(Activity::class.java).setup().visible().get()
        root = FrameLayout(ctx)
        activity!!.setContentView(root)
        val binding = PageDashboardBinding.inflate(android.view.LayoutInflater.from(ctx), root, false)
        val p = DashboardPage(binding, pageNumber, host, Fake(), { true }, { 60_000L })
        root.addView(p.binding.root)
        idle(100)
        page = p
        return p
    }

    private fun idle(ms: Long) {
        var left = ms
        while (left > 0) {
            val step = minOf(20L, left)
            shadowOf(Looper.getMainLooper()).idleFor(step, TimeUnit.MILLISECONDS)
            left -= step
        }
    }

    private fun texts(v: View, out: MutableList<String> = mutableListOf()): List<String> {
        if (v is TextView) out += v.text.toString()
        if (v is ViewGroup) for (i in 0 until v.childCount) texts(v.getChildAt(i), out)
        return out
    }

    private fun status(p: DashboardPage) = p.clockTile!!.status.text.toString()

    // ── heading + date ─────────────────────────────────────

    @Test
    fun `the clock tile has no Clock heading`() {
        val p = build(Host())
        val tile = p.clockTile!!
        assertEquals("no title view", null, tile.titleView)
        val all = texts(tile.root)
        assertFalse("no 'Clock' text in the tile: $all", all.any { it.equals("Clock", ignoreCase = true) })
        // the tile holds only its body (time, date, status)
        assertEquals(1, tile.root.childCount)
        assertEquals(listOf(tile.time, tile.date, tile.status), (0 until tile.body.childCount).map { tile.body.getChildAt(it) })
    }

    @Test
    fun `the date line includes the year`() {
        val d = Calendar.getInstance().apply { set(2026, Calendar.DECEMBER, 4, 12, 0, 0) }.time
        // ICU picks the separators per locale (en-GB on the device: "Friday
        // 4 December 2026"); Robolectric's ICU data drops the spaces, so the
        // fields and their order are what is pinned here.
        val uk = DashboardPage.dateLine(d, Locale.UK)
        assertTrue("en-GB date '$uk'", Regex("Friday\\W*4\\W*December\\W*2026").matches(uk))
        assertTrue(DashboardPage.dateLine(d, Locale.US).contains("2026"))
        assertTrue(DashboardPage.dateLine(d, Locale.GERMANY).contains("2026"))
        // and the live tile renders it with the current year
        val p = build(Host())
        val year = Calendar.getInstance().get(Calendar.YEAR).toString()
        val shown = p.clockTile!!.date.text.toString()
        assertTrue("date '$shown' must contain $year", shown.contains(year))
        assertTrue("time shown", p.clockTile!!.time.text.isNotEmpty())
    }

    // ── status line ────────────────────────────────────────

    @Test
    fun `status line follows connection and persona listeners and unsubscribes on detach`() {
        val host = Host()
        val p = build(host)
        assertEquals("\u25CF hub: online \u00B7 Riko", status(p))
        assertEquals("one connection listener while attached", 1, host.connection.size)
        assertEquals("one persona listener while attached", 1, host.persona.size)

        host.setConnection("offline")
        assertEquals("\u25CF hub: offline \u00B7 Riko", status(p))
        host.setPersona("Nicole")
        assertEquals("\u25CF hub: offline \u00B7 Nicole", status(p))
        host.setConnection("unauthorized")
        assertEquals("\u25CF Hub key is wrong \u00B7 Nicole", status(p))
        host.setPersona("")
        assertEquals("unknown persona is left out", "\u25CF Hub key is wrong", status(p))
        host.setConnection("")
        assertEquals("\u25CF hub: \u2014", status(p))

        // the persona name is drawn in the accent colour
        host.setConnection("online")
        host.setPersona("Riko")
        val spanned = p.clockTile!!.status.text as android.text.Spanned
        val spans = spanned.getSpans(0, spanned.length, android.text.style.ForegroundColorSpan::class.java)
        assertEquals(1, spans.size)
        assertEquals("Riko", spanned.subSequence(spanned.getSpanStart(spans[0]), spanned.getSpanEnd(spans[0])).toString())

        // detach (ViewPager2 recycles / Settings rebuilds): no listeners left
        root.removeView(p.binding.root)
        idle(50)
        assertEquals("connection listener removed on detach", 0, host.connection.size)
        assertEquals("persona listener removed on detach", 0, host.persona.size)

        // re-attach: one listener each again, and it catches up at once
        host.conn = "offline"
        host.name = "Jahoda"
        root.addView(p.binding.root)
        idle(50)
        assertEquals(1, host.connection.size)
        assertEquals(1, host.persona.size)
        assertEquals("\u25CF hub: offline \u00B7 Jahoda", status(p))

        // stop() releases them too
        p.stop()
        assertEquals(0, host.connection.size + host.persona.size)
    }

    @Test
    fun `a page without the clock tile never subscribes`() {
        dev.riko.companion.Riko.settings.dashboardTilePages = "clock=2;now_playing=1;strip=1;ha=2"
        val host = Host()
        val p = build(host, pageNumber = 1)
        assertEquals(null, p.clockTile)
        assertEquals(0, host.connection.size + host.persona.size)
    }

    // ── long-press → Settings ──────────────────────────────

    private fun touch(v: View, action: Int, down: Long): Boolean {
        val loc = IntArray(2).also { v.getLocationInWindow(it) }
        val ev = MotionEvent.obtain(down, SystemClock.uptimeMillis(), action, loc[0] + v.width / 2f, loc[1] + v.height / 2f, 0)
        val handled = activity!!.window.decorView.dispatchTouchEvent(ev)
        ev.recycle()
        return handled
    }

    @Test
    fun `a 1500 ms hold on the clock tile opens settings via the host`() {
        val host = Host()
        val p = build(host)
        val tile = p.clockTile!!.root
        assertTrue("clock tile laid out", tile.width > 0 && tile.height > 0)

        // short hold: nothing
        var down = SystemClock.uptimeMillis()
        touch(tile, MotionEvent.ACTION_DOWN, down)
        idle(800)
        touch(tile, MotionEvent.ACTION_UP, down)
        idle(1_500)
        assertEquals("an 800 ms press is not a long-press", 0, host.settingsOpens)

        // full hold through the real touch dispatch
        down = SystemClock.uptimeMillis()
        touch(tile, MotionEvent.ACTION_DOWN, down)
        idle(1_600)
        assertEquals("long-press opens settings once", 1, host.settingsOpens)
        touch(tile, MotionEvent.ACTION_UP, down)
        idle(100)
        assertEquals(1, host.settingsOpens)

        // a cancelled gesture (the pager took a swipe) never fires
        down = SystemClock.uptimeMillis()
        touch(tile, MotionEvent.ACTION_DOWN, down)
        idle(300)
        touch(tile, MotionEvent.ACTION_CANCEL, down)
        idle(1_600)
        assertEquals(1, host.settingsOpens)
    }

    @Test
    fun `holding another tile does not open settings and its buttons still take taps`() {
        val host = Host()
        val p = build(host)
        val now = p.nowTile!!.root
        val down = SystemClock.uptimeMillis()
        touch(now, MotionEvent.ACTION_DOWN, down)
        idle(1_600)
        touch(now, MotionEvent.ACTION_UP, down)
        idle(50)
        assertEquals("only the clock tile owns the long-press", 0, host.settingsOpens)
        val out = p.nowTile!!.outputButton
        assertNotNull(out)
        assertTrue("now-playing output button still clickable", out!!.isClickable && out.hasOnClickListeners())
    }

    @Test
    fun `the accessibility long-click action opens settings and is named`() {
        val host = Host()
        val p = build(host)
        val tile = p.clockTile!!.root
        val info = android.view.accessibility.AccessibilityNodeInfo.obtain()
        tile.onInitializeAccessibilityNodeInfo(info)
        val label = info.actionList.firstOrNull {
            it.id == android.view.accessibility.AccessibilityNodeInfo.ACTION_LONG_CLICK
        }?.label?.toString()
        assertEquals(ctx.getString(R.string.cd_settings), label)
        assertTrue(tile.performAccessibilityAction(android.view.accessibility.AccessibilityNodeInfo.ACTION_LONG_CLICK, null))
        assertEquals(1, host.settingsOpens)
    }

    // ── cost: status / date changes never relayout ─────────

    @Test
    fun `status and clock changes never relayout the page`() {
        val host = Host()
        val p = build(host)
        var layouts = 0
        val counter = android.view.ViewTreeObserver.OnGlobalLayoutListener { layouts++ }
        p.binding.root.viewTreeObserver.addOnGlobalLayoutListener(counter)
        idle(100)
        layouts = 0
        val tileH = p.clockTile!!.root.height
        val statusH = p.clockTile!!.status.height
        val names = listOf("Riko", "Nicole", "A very long persona display name indeed", "", "Jahoda")
        val states = listOf("online", "offline", "unauthorized", "", "online")
        for (i in 0 until 20) {
            host.setConnection(states[i % states.size])
            host.setPersona(names[i % names.size])
            p.clockTile!!.render("1${i % 10}:0${i % 10}", if (i % 2 == 0) "Wednesday 30 September 2026" else "Friday 4 December 2026")
            idle(50)
        }
        assertTrue("status/clock swaps re-laid the page $layouts times", layouts <= 1)
        assertFalse(p.binding.root.isLayoutRequested)
        assertEquals("tile keeps its size", tileH, p.clockTile!!.root.height)
        assertEquals("status keeps its fixed height", statusH, p.clockTile!!.status.height)
        // the counter is live: a real requestLayout IS counted
        layouts = 0
        p.binding.root.requestLayout()
        idle(100)
        assertTrue("sanity: a requested layout must be seen", layouts >= 1)
        p.binding.root.viewTreeObserver.removeOnGlobalLayoutListener(counter)
    }
}
