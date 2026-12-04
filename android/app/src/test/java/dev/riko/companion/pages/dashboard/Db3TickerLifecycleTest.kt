package dev.riko.companion.pages.dashboard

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

/**
 * Round DB3 (docs/ANDROID.md "Round DB3"): the headlines ticker must stay
 * ALIVE across every stop/start of the kiosk (the owner's Settings screen on
 * top and back, another app on top, screen off/on — all the same
 * onStop → onStart lifecycle) and across a pager rebuild.
 *
 * The DB1 ticker lives entirely on [InfoStrip.marquee]; a visible HEADLINES
 * strip with no live animator is frozen forever, because nothing else calls
 * [InfoStrip.setRunning] and the width-change layout listeners never retry a
 * restart that bailed on a 0 width. These tests drive the REAL KioskActivity
 * lifecycle at the Show's screen (w788dp-h394dp-land-195dpi) with the
 * debug-forced fake headlines source (StripDebug), the way DB1/DB2 tests do,
 * and assert the wiring the owner sees: after coming back, the strip's
 * marquee is non-null (re)started and its draw offset advances again.
 *
 * Harness note (references/android-kiosk.md): Robolectric caps INFINITE
 * repeats and ends animators early, so the loop itself is not watched here —
 * the asserts are marquee != null + range + offset reset on the restart, and
 * an offset advance over a short idle (the animator still runs inside its
 * first pass here; the device check watches the real loop).
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w788dp-h394dp-land-195dpi")
@org.robolectric.annotation.GraphicsMode(org.robolectric.annotation.GraphicsMode.Mode.NATIVE)
class Db3TickerLifecycleTest {

    private val looper get() = shadowOf(Looper.getMainLooper())

    private var controller: ActivityController<KioskActivity>? = null

    @After
    fun tearDown() {
        StripDebug.force = null
        controller?.get()?.finish()
        controller = null
        Riko.settings.dashboardTilePages = ""
        Riko.settings.dashboardPages = 2
        Riko.settings.avatarSide = "left"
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
        var left = ms
        while (left > 0) {
            looper.idleFor(minOf(20L, left), java.util.concurrent.TimeUnit.MILLISECONDS)
            left -= 20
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
            if (kotlin.math.abs(l[0] - loc[0]) <= 1 && c.tag is DashboardPage) return c.tag as DashboardPage
        }
        return null
    }

    private fun strip(activity: KioskActivity): InfoStrip? = currentPage(activity)?.strip

    /** The ticker is HEADLINES with a live (non-null, freshly (re)started)
     *  marquee whose offset sits at the lane's right edge — the exact state a
     *  working ticker has right after a restart — and it moves from there. */
    private fun assertTickerAlive(activity: KioskActivity, why: String) {
        val s = strip(activity)
        assertNotNull("$why: the dashboard 1 strip must exist", s)
        assertEquals("$why: strip in headlines mode", StripMode.HEADLINES, s!!.mode)
        assertNotNull("$why: the marquee must run on a visible headlines strip", s.marquee)
        assertEquals(
            "$why: the (re)start must reset the ticker to the lane's right edge",
            s.lane.width.toFloat(), s.ticker.offsetX, 0.01f,
        )
        val x0 = s.ticker.offsetX
        idle(500)
        assertTrue(
            "$why: the ticker offset must advance again (was $x0, now ${s.ticker.offsetX})",
            s.ticker.offsetX < x0 - 1f,
        )
    }

    @Test
    fun `the headlines ticker survives a settings round trip`() {
        val c = launch()
        val a = c.get()
        idle(2_500) // one loop tick: headlines lane comes up
        assertTickerAlive(a, "on screen")

        // Owner flow: open the app's PIN-gated Settings, close it again.
        // (Settings on top == KioskActivity onStop; closing == onStart.)
        c.pause().stop()
        idle(2_500) // the page loop notices hidden: marquee cancelled
        assertNull("nothing animates while hidden", strip(a)?.marquee)
        c.start().resume()
        layout(a)
        idle(2_500) // one loop tick: setRunning(true) must restart the ticker
        assertTickerAlive(a, "back from settings")
    }

    @Test
    fun `the headlines ticker survives another app on top and screen off on`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        assertTickerAlive(a, "on screen")

        // Another app on top (SLEEP/WAKEUP go through the same stop/start):
        // several round trips — a one-shot recovery that only works while a
        // layout listener still has something to fire must fail one of them.
        for (i in 1..3) {
            c.pause().stop()
            idle(2_500)
            assertNull("hidden: cycle $i", strip(a)?.marquee)
            c.start().resume()
            layout(a)
            idle(2_500)
            assertTickerAlive(a, "back to the kiosk (cycle $i)")
        }
    }

    @Test
    fun `a pager rebuild on return from settings leaves the new strip running`() {
        val c = launch()
        var a = c.get()
        idle(2_500)
        val oldStrip = strip(a)!!
        assertTickerAlive(a, "on screen")

        // Settings changed the page layout (page count AND pane side — both
        // rebuild every page in onStart's refreshPagesIfNeeded).
        c.pause().stop()
        idle(2_500)
        Riko.settings.dashboardPages = 3
        c.start().resume()
        layout(a)
        idle(2_500)
        a = c.get()
        val fresh = strip(a)
        assertNotNull("the rebuilt pager has a dashboard 1 strip", fresh)
        assertTrue("the pages were rebuilt", fresh !== oldStrip)
        assertTickerAlive(a, "after the page-count rebuild")
    }

    @Test
    fun `a pane side rebuild on return from settings leaves the new strip running`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        assertTickerAlive(a, "on screen")

        c.pause().stop()
        idle(2_500)
        Riko.settings.avatarSide = "right" // mic flips side → every page rebuilds
        c.start().resume()
        layout(a)
        idle(2_500)
        assertTickerAlive(a, "after the pane-side rebuild")
    }

    @Test
    fun `a strip that restarts while hidden and shows again has a live marquee`() {
        val c = launch()
        val a = c.get()
        idle(2_500)
        val s = strip(a)!!
        // Swipe to dashboard 2 and back (page hidden ≠ activity stopped) —
        // the same setRunning stop/start the Settings trip drives.
        val pager = a.findViewById<ViewPager2>(R.id.pager)
        pager.setCurrentItem(1, false)
        layout(a)
        idle(2_500)
        assertNull("dashboard 2: dashboard 1 hidden", s.marquee)
        pager.setCurrentItem(0, false)
        layout(a)
        idle(2_500)
        assertSame("back on dashboard 1", s, strip(a))
        assertTickerAlive(a, "back on dashboard 1")
    }
}
