package dev.riko.companion

import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import androidx.viewpager2.widget.ViewPager2
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.android.controller.ActivityController
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/**
 * Round HOME1 in the real KioskActivity: the shell starts on dashboard 1
 * (no Home page), the clock tile's long-press reaches Settings through the
 * shell's PIN gate, its status line follows the shell, and page rebuilds /
 * activity recreation never leak listeners or land on a missing page.
 *
 * Migration: nothing persisted ever pointed at the Home page (no stored page
 * index, start page or page-order setting exists — the pager always starts
 * at index 0, and wake/Settings-rebuild jump to index 0), so index 0 simply
 * means dashboard 1 now; the per-tile page settings were already 1-based
 * DASHBOARD numbers and are unchanged.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w788dp-h394dp-land-195dpi")
class KioskHome1Test {

    private val looper get() = shadowOf(Looper.getMainLooper())

    private fun launch(): ActivityController<KioskActivity> {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = "left"
        Riko.settings.avatarWidthPct = 32
        Riko.settings.dashboardPages = 2
        Riko.settings.dashboardTilePages = ""
        val c = Robolectric.buildActivity(KioskActivity::class.java).setup().visible()
        layout(c.get())
        return c
    }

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
            looper.idleFor(minOf(20L, left), TimeUnit.MILLISECONDS)
            left -= 20
        }
    }

    private fun all(v: View, out: MutableList<View> = mutableListOf()): List<View> {
        out += v
        if (v is ViewGroup) for (i in 0 until v.childCount) all(v.getChildAt(i), out)
        return out
    }

    /** The clock tile of the CURRENT page (pager's laid-out child at its left). */
    private fun clockTile(activity: KioskActivity): View? {
        val pager = activity.findViewById<ViewPager2>(R.id.pager)
        val rv = pager.getChildAt(0) as ViewGroup
        val loc = IntArray(2).also { pager.getLocationInWindow(it) }
        for (i in 0 until rv.childCount) {
            val c = rv.getChildAt(i)
            val l = IntArray(2).also { c.getLocationInWindow(it) }
            if (kotlin.math.abs(l[0] - loc[0]) <= 1) return c.findViewById(R.id.clockTile)
        }
        return null
    }

    @Test
    fun `the kiosk starts on dashboard 1 with the clock tile and no home page`() {
        val c = launch()
        val a = c.get()
        try {
            val pager = a.findViewById<ViewPager2>(R.id.pager)
            assertEquals(0, pager.currentItem)
            assertEquals("dashboard1", a.pagerPages[pager.currentItem].id)
            assertFalse(a.pagerPages.any { it.id == "home" })
            val tile = clockTile(a)
            assertNotNull("start page shows the clock tile", tile)
            val texts = all(tile!!).filterIsInstance<TextView>().map { it.text.toString() }
            assertFalse("no Clock heading: $texts", texts.any { it == "Clock" })
            val status = tile.findViewById<TextView>(R.id.clockStatus).text.toString()
            assertTrue("status line present: $status", status.startsWith("\u25CF hub"))
            // the shell's verdicts reach the tile
            a.onConnection("online")
            a.onPersona("Riko", "riko")
            assertEquals("\u25CF hub: online \u00B7 Riko", tile.findViewById<TextView>(R.id.clockStatus).text.toString())
        } finally {
            a.finish()
        }
    }

    @Test
    fun `long-press on the clock tile opens settings through the shell`() {
        val c = launch()
        val a = c.get()
        try {
            val tile = clockTile(a)!!
            val loc = IntArray(2).also { tile.getLocationInWindow(it) }
            val x = loc[0] + tile.width / 2f
            val y = loc[1] + tile.height / 2f
            val down = SystemClock.uptimeMillis()
            fun ev(action: Int) = MotionEvent.obtain(down, SystemClock.uptimeMillis(), action, x, y, 0).also {
                a.window.decorView.dispatchTouchEvent(it)
                it.recycle()
            }
            ev(MotionEvent.ACTION_DOWN)
            idle(1_600)
            ev(MotionEvent.ACTION_UP)
            val started = shadowOf(a).nextStartedActivity
            assertNotNull("Settings must open (no PIN set)", started)
            assertEquals(dev.riko.companion.settings.SettingsActivity::class.java.name, started.component?.className)
            assertEquals("still on dashboard 1", 0, a.findViewById<ViewPager2>(R.id.pager).currentItem)
        } finally {
            a.finish()
        }
    }

    @Test
    fun `page rebuilds and recreation keep one status subscription and return to dashboard 1`() {
        val c = launch()
        var a = c.get()
        try {
            val pager = a.findViewById<ViewPager2>(R.id.pager)
            assertEquals("one clock tile attached = one listener each", 2, a.statusListenerCount)
            // Settings flips the pane side → the shell rebuilds every page.
            pager.setCurrentItem(a.pagerPages.indexOfFirst { it.id == "frame" }, false)
            layout(a)
            Riko.settings.avatarSide = "right"
            c.pause().stop()
            c.start().resume()
            layout(a)
            idle(200)
            layout(a)
            assertEquals("back on dashboard 1 after the rebuild", 0, a.findViewById<ViewPager2>(R.id.pager).currentItem)
            assertTrue("no leaked listeners after rebuild: ${a.statusListenerCount}", a.statusListenerCount <= 2)
            // a page-count change rebuilds too
            Riko.settings.dashboardPages = 3
            c.pause().stop()
            c.start().resume()
            layout(a)
            idle(200)
            assertEquals(listOf("dashboard1", "dashboard2", "dashboard3", "playlists", "frame", "more"), a.pagerPages.map { it.id })
            assertEquals(0, a.findViewById<ViewPager2>(R.id.pager).currentItem)
            assertTrue("no leaked listeners: ${a.statusListenerCount}", a.statusListenerCount <= 2)

            // configuration-change recreation restores a valid page
            c.recreate()
            a = c.get()
            layout(a)
            idle(200)
            val cur = a.findViewById<ViewPager2>(R.id.pager).currentItem
            assertTrue("restored page $cur in range", cur in a.pagerPages.indices)
            assertTrue(a.statusListenerCount <= 2)
        } finally {
            a.finish()
        }
    }
}
