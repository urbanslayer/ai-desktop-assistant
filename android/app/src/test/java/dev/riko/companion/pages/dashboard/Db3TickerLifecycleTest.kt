package dev.riko.companion.pages.dashboard

import android.animation.ValueAnimator
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.KioskActivity
import dev.riko.companion.R
import dev.riko.companion.Riko
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.android.controller.ActivityController
import org.robolectric.annotation.Config
import java.io.InputStream
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.abs

/**
 * Round DB3 (docs/ANDROID.md "Round DB3"): the headlines ticker must stay
 * ALIVE across every stop/start of the kiosk — the owner's Settings screen
 * on top and back, another app on top, screen off/on (all the same
 * onStop → onStart lifecycle) — and across a pager rebuild.
 *
 * The device freeze (owner report): the page loop only re-arms the ticker
 * through [InfoStrip.setRunning], and the base short-circuits
 * `setRunning(true)` when `running` never went false. A Settings round trip
 * that lands WHILE the loop is parked in the hub fetch (docs: real hub calls
 * here take seconds) never runs the hidden branch, so `running` stays true,
 * and the animator that Android stops while the window is not visible is
 * never started again: HEADLINES + running + dead marquee, frozen forever
 * (identical refetched headlines do not resize the ticker, so even the
 * width-change layout listener never fires).
 *
 * Harness note (references/android-kiosk.md): Robolectric caps INFINITE
 * repeats and ends animators early, so the endless loop itself is asserted
 * on the device check; here the restart WIRING is asserted — the strip
 * counts real marquee starts — and the animator's offset drive is verified
 * by driving its frames directly.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w788dp-h394dp-land-195dpi")
@org.robolectric.annotation.GraphicsMode(org.robolectric.annotation.GraphicsMode.Mode.NATIVE)
class Db3TickerLifecycleTest {

    private val looper get() = shadowOf(Looper.getMainLooper())

    private var controller: ActivityController<KioskActivity>? = null
    private var stallHub: StallingHub? = null

    @After
    fun tearDown() {
        StripDebug.force = null
        stallHub?.close()
        stallHub = null
        controller?.get()?.finish()
        controller = null
        Riko.settings.dashboardTilePages = ""
        Riko.settings.dashboardPages = 2
        Riko.settings.avatarSide = "left"
        Riko.settings.dashboardRefreshSeconds = 15
        Riko.settings.hubUrl = ""
    }

    private fun launch(): ActivityController<KioskActivity> {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = "left"
        Riko.settings.avatarWidthPct = 32
        Riko.settings.dashboardPages = 2
        Riko.settings.dashboardTilePages = "" // defaults: clock + now playing + strip on page 1
        Riko.settings.dashboardRefreshSeconds = 1
        StripDebug.force = StripDebug.HEADLINES // fake headlines source, no hub needed
        val c = Robolectric.buildActivity(KioskActivity::class.java).setup().visible()
        controller = c
        layout(c.get())
        return c
    }

    /** One real measure/layout pass over the whole window (what the next
     *  frame does on the device). */
    private fun layout(activity: KioskActivity) {
        val dm = activity.resources.displayMetrics
        activity.window.decorView.measure(
            View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY),
        )
        activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
        looper.idle()
    }

    private fun idle(ms: Long) {
        // same duty cycle as DashboardStripTest.advance: real time between
        // virtual-time steps, so background fetch hops can complete
        var left = ms
        while (left > 0) {
            looper.idleFor(minOf(20L, left), TimeUnit.MILLISECONDS)
            Thread.sleep(5)
            left -= 20
        }
    }

    /** Idle until [pred] or the real-time budget is spent. */
    private fun waitUntil(timeoutMs: Long, pred: () -> Boolean): Boolean {
        val until = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < until) {
            looper.idleFor(20, TimeUnit.MILLISECONDS)
            Thread.sleep(5)
            if (pred()) return true
        }
        return pred()
    }

    /** A hub that accepts every dashboard call and NEVER answers (the owner's
     *  flaky LAN): the page loop parks inside refreshAll() for seconds.
     *  [release] closes held sockets so calls fail fast afterwards. */
    private class StallingHub {
        val server = ServerSocket(0)
        val releasing = AtomicBoolean(false)
        val held = java.util.Collections.synchronizedList(mutableListOf<Socket>())

        init {
            Thread {
                while (!server.isClosed) {
                    val s = try { server.accept() } catch (e: Exception) { return@Thread }
                    held += s
                    Thread {
                        try {
                            val ins: InputStream = s.getInputStream()
                            while (!releasing.get() && ins.read() != -1) {} // drain, never answer
                        } catch (e: Exception) {
                        }
                        runCatching { s.close() }
                    }.start()
                }
            }.start()
        }

        fun url(): String = "http://127.0.0.1:${server.localPort}"

        fun release() {
            releasing.set(true)
            synchronized(held) { held.toList() }.forEach { runCatching { it.close() } }
        }

        fun close() {
            release()
            runCatching { server.close() }
        }
    }

    /** The DashboardPage controller of the CURRENT pager page (tag seam). */
    private fun currentPage(activity: KioskActivity): DashboardPage? {
        val pager = activity.findViewById<ViewPager2>(R.id.pager)
        val rv = pager.getChildAt(0) as? ViewGroup ?: return null
        val loc = IntArray(2).also { pager.getLocationInWindow(it) }
        for (i in 0 until rv.childCount) {
            val c = rv.getChildAt(i)
            val l = IntArray(2).also { c.getLocationInWindow(it) }
            if (abs(l[0] - loc[0]) <= 1 && c.tag is DashboardPage) return c.tag as DashboardPage
        }
        return null
    }

    private fun strip(activity: KioskActivity): InfoStrip? = currentPage(activity)?.strip

    /** The (re)start detection needs no production hook: a restarted marquee
     *  is a NEW animator object. Poll until the strip runs one that is not
     *  [old] (any object when old == null). */
    private fun waitMarqueeRestart(s: InfoStrip, old: ValueAnimator?, timeoutMs: Long): Boolean =
        waitUntil(timeoutMs) { s.marquee != null && s.marquee !== old }

    /** A visible HEADLINES strip with a live marquee: the animator object
     *  present and the range = lane width → −text width of the CURRENT
     *  layout, and its update listener wired to the draw-time offset (the
     *  harness ends the endless loop early; that part is the device check). */
    private fun assertTickerAlive(activity: KioskActivity, why: String) {
        val s = strip(activity)
        assertNotNull("$why: the dashboard 1 strip must exist", s)
        assertEquals("$why: strip in headlines mode", StripMode.HEADLINES, s!!.mode)
        assertTrue("$why: strip laid out", s.ticker.width > 0 && s.lane.width > 0)
        assertNotNull("$why: the marquee must run on a visible headlines strip", s.marquee)
        assertEquals(
            "$why: marquee range = lane right edge → −full text width",
            s.lane.width.toFloat() to -s.ticker.width.toFloat(),
            s.marqueeRange,
        )
        // The animator's frames must move the draw-time offset off the start
        // edge. A live animator is driven here directly (the harness may or
        // may not have run it yet); one the harness already ended proves the
        // same wiring by having stepped to the range's end on its own.
        val m = s.marquee!!
        val from = s.marqueeRange!!.first
        if (m.isStarted) {
            m.setCurrentPlayTime(1_500L)
            looper.idle()
        }
        val off = s.ticker.offsetX
        assertTrue(
            "$why: marquee frames must advance the draw offset (range starts at $from, offset $off)",
            off < from,
        )
    }

    @Test
    fun `the headlines ticker survives a settings round trip`() {
        val c = launch()
        val a = c.get()
        idle(2_500) // one loop tick: the headlines lane comes up
        assertTickerAlive(a, "on screen")

        // Owner flow: open the app's PIN-gated Settings, close it again.
        // (Settings on top == KioskActivity onStop; closing == onStart.)
        val oldM = strip(a)!!.marquee
        c.pause().stop()
        idle(2_500) // the page loop notices hidden: marquee cancelled
        assertNull("nothing animates while hidden", strip(a)?.marquee)
        c.start().resume()
        layout(a)
        idle(2_500) // one loop tick: setRunning(true) must restart the ticker
        assertTrue(
            "back from settings: a NEW marquee animator must run",
            waitMarqueeRestart(strip(a)!!, oldM, 6_000),
        )
        assertTickerAlive(a, "back from settings")
    }

    @Test
    fun `the headlines ticker survives another app on top and screen off on`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        assertTickerAlive(a, "on screen")
        var lastM = strip(a)!!.marquee!!

        // Another app on top, then SLEEP/WAKEUP: all go through this same
        // stop/start. Several trips — a one-shot recovery that only works
        // while a layout listener still has a width change to fire must fail
        // one of these.
        for (i in 1..3) {
            c.pause().stop()
            idle(2_500)
            assertNull("hidden: cycle $i", strip(a)?.marquee)
            c.start().resume()
            layout(a)
            idle(2_500)
            assertTrue(
                "cycle $i: a NEW marquee animator must run after the round trip",
                waitMarqueeRestart(strip(a)!!, lastM, 6_000),
            )
            lastM = strip(a)!!.marquee!!
            assertTickerAlive(a, "back to the kiosk (cycle $i)")
        }
    }

    @Test
    fun `the ticker restarts after a settings round trip during a stalled hub poll`() {
        // THE owner regression (DB3): Settings opens while refreshAll() is
        // parked on the hub and closes before it returns. The loop never
        // sees hidden, so `running` never goes false; Android stops the
        // animator while the window is invisible; the base
        // `setRunning(true) { if (on == running) return }` then never starts
        // a new one — and identical refetched headlines never resize the
        // ticker, so the layout-listener "retry" never fires either. Frozen.
        val c = launch()
        val a = c.get()
        idle(2_500)
        assertTickerAlive(a, "on screen")

        val hub = StallingHub()
        stallHub = hub
        Riko.settings.hubUrl = hub.url()
        idle(1_500) // the loop's next iteration parks inside refreshAll()
        val oldM = strip(a)!!.marquee
        assertTrue(
            "the hub fetch must be in flight (stalled)",
            waitUntil(3_000) { hub.held.isNotEmpty() },
        )

        c.pause().stop()
        idle(1_000)
        c.start().resume()
        layout(a)
        hub.release() // the parked calls fail fast; the loop resumes ticking

        val s = strip(a)!!
        val restarted = waitMarqueeRestart(s, oldM, 45_000)
        if (!restarted) {
            println(
                "DB3RACE running=${s.running} mode=${s.mode} marquee!=null=${s.marquee != null} " +
                    "same_obj=${s.marquee === oldM} held=${hub.held.size} " +
                    "releasing=${hub.releasing.get()} " +
                    "page=${currentPage(a)?.let { "yes" } ?: "none"} " +
                    "state=${a.lifecycle.currentState}",
            )
        }
        assertTrue(
            "the ticker stayed frozen after the settings round trip " +
                "(no marquee restart within 45 s; base bug DB3)",
            restarted,
        )
        assertTickerAlive(a, "back from settings during a stalled poll")
    }

    @Test
    fun `a pager rebuild on return from settings leaves the new strip running`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        val oldStrip = strip(a)!!
        assertTickerAlive(a, "on screen")

        // Settings changed the page count → refreshPagesIfNeeded() rebuilds
        // every page on the next onStart.
        c.pause().stop()
        idle(2_500)
        Riko.settings.dashboardPages = 3
        c.start().resume()
        layout(a)
        idle(2_500)
        val fresh = strip(a)
        assertNotNull("the rebuilt pager has a dashboard 1 strip", fresh)
        assertTrue("the pages were rebuilt", fresh !== oldStrip)
        assertTrue(
            "the rebuilt strip's marquee must start",
            waitMarqueeRestart(fresh!!, null, 6_000),
        )
        assertTickerAlive(a, "after the page-count rebuild")
    }

    @Test
    fun `a pane side rebuild on return from settings leaves the new strip running`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        val oldStrip = strip(a)!!
        assertTickerAlive(a, "on screen")

        c.pause().stop()
        idle(2_500)
        Riko.settings.avatarSide = "right" // mic flips side → every page rebuilds
        c.start().resume()
        layout(a)
        idle(2_500)
        val fresh = strip(a)
        assertTrue("the pages were rebuilt", fresh !== oldStrip)
        assertTrue(
            "the rebuilt strip's marquee must start",
            waitMarqueeRestart(fresh!!, null, 6_000),
        )
        assertTickerAlive(a, "after the pane-side rebuild")
    }

    @Test
    fun `a strip hidden by a page swipe shows again with a live marquee`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        val s = strip(a)!!
        assertTickerAlive(a, "on screen")

        // Swipe to dashboard 2 and back (page hidden ≠ activity stopped):
        // the same setRunning stop/start the Settings trip drives.
        val oldM = s.marquee
        val pager = a.findViewById<ViewPager2>(R.id.pager)
        pager.setCurrentItem(1, false)
        layout(a)
        idle(2_500)
        assertNull("dashboard 2: dashboard 1 hidden", s.marquee)
        pager.setCurrentItem(0, false)
        layout(a)
        idle(2_500)
        assertSame("back on dashboard 1", s, strip(a))
        assertTrue(
            "back on dashboard 1: a NEW marquee animator must run",
            waitMarqueeRestart(s, oldM, 6_000),
        )
        assertTickerAlive(a, "back on dashboard 1")
    }
}
