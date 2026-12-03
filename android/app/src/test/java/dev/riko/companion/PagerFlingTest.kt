package dev.riko.companion

import android.graphics.Bitmap
import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.ImageButton
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.hub.MaPlaylist
import dev.riko.companion.hub.MaResult
import dev.riko.companion.pages.playlists.PlaylistsFetcher
import dev.riko.companion.pages.playlists.PlaylistsPage
import kotlinx.coroutines.Dispatchers
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowApplication
import java.util.concurrent.TimeUnit

/**
 * MA3 device bug: a quick swipe from dashboard 2 skipped past the Playlists
 * page to the photo frame (and back over it), and a tap on the dashboard's
 * output button once showed the Playlists page instead of opening the popup.
 *
 * Root cause: the content row (a horizontal LinearLayout, baselineAligned by
 * default) measured its 0dp-weighted content column UNSPECIFIED first, so
 * the ViewPager2's RecyclerView auto-measured and laid out EVERY page at
 * wrap size in each window measure. The Playlists grid re-bound/recycled
 * cells on those passes (placeholder swaps request layout), which kept the
 * window relaying out ~10x/s, and each pass re-anchored the pager mid-settle.
 *
 * Pinned here in the real KioskActivity at the Show's real window: a fling
 * moves exactly ONE page (one onPageSelected) in both directions around
 * Playlists, no page is ever laid out at a width other than the pager's,
 * the idle Playlists page stops relaying out, and tapping the output button
 * opens the popup without changing the page.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w788dp-h345dp-land-195dpi")
class PagerFlingTest {

    private class Fake : PlaylistsFetcher {
        override fun playlists() = (1..7).map { MaPlaylist("$it", "library://playlist/$it", "Favourite $it", true) }
        override fun cover(playlist: MaPlaylist, maxPx: Int): Bitmap? = Bitmap.createBitmap(8, 8, Bitmap.Config.RGB_565)
        override fun play(playlist: MaPlaylist, shuffle: Boolean) = MaResult(true, "ok")
    }

    private var savedFactory: ((android.content.Context) -> PlaylistsFetcher)? = null
    private val looper get() = shadowOf(Looper.getMainLooper())

    @Before
    fun setUp() {
        savedFactory = PlaylistsPage.fetcherFactory
        PlaylistsPage.fetcherFactory = { Fake() }
        PlaylistsPage.ioDispatcher = Dispatchers.Unconfined
        TestMainFromLooper.install()
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = "left"
        Riko.settings.avatarWidthPct = 32
        Riko.settings.dashboardPages = 2
        // The now-playing tile (output button) on dashboard 2, right next
        // to Playlists: the owner's failing tap.
        Riko.settings.dashboardTilePages = "clock=2;now_playing=2;timers=1;ha=1"
    }

    @After
    fun tearDown() {
        savedFactory?.let { PlaylistsPage.fetcherFactory = it }
        PlaylistsPage.ioDispatcher = Dispatchers.IO
        Riko.settings.dashboardTilePages = ""
        TestMainFromLooper.uninstall()
    }

    private fun frames(n: Int) = repeat(n) { looper.idleFor(16, TimeUnit.MILLISECONDS) }

    private class Rig(val activity: KioskActivity, val pager: ViewPager2, val ids: List<String>) {
        val selected = mutableListOf<String>()
        val transientWidths = mutableListOf<Int>()
    }

    private fun launch(): Rig {
        val activity = Robolectric.buildActivity(KioskActivity::class.java).setup().visible().get()
        val pager = activity.findViewById<ViewPager2>(R.id.pager)
        val rig = Rig(activity, pager, activity.pagerPages.map { it.id })
        pager.registerOnPageChangeCallback(object : ViewPager2.OnPageChangeCallback() {
            override fun onPageSelected(position: Int) { rig.selected += rig.ids[position] }
        })
        // Any page laid out at a width other than the pager's = the pager's
        // RecyclerView was measured non-EXACTLY (the root cause).
        activity.window.decorView.viewTreeObserver.addOnGlobalLayoutListener {
            val rv = pager.getChildAt(0) as ViewGroup
            for (i in 0 until rv.childCount) {
                val w = rv.getChildAt(i).width
                if (w != 0 && w != pager.width) rig.transientWidths += w
            }
        }
        val pagesRv = pager.getChildAt(0) as ViewGroup
        pagesRv.setOnHierarchyChangeListener(object : ViewGroup.OnHierarchyChangeListener {
            override fun onChildViewAdded(parent: View?, child: View) {
                child.addOnLayoutChangeListener { v, l, _, r, _, _, _, _, _ ->
                    if (r - l != pager.width && pager.width > 0) rig.transientWidths += r - l
                }
            }
            override fun onChildViewRemoved(parent: View?, child: View?) {}
        })
        pager.setCurrentItem(rig.ids.indexOf("dashboard2"), false)
        frames(60)
        return rig
    }

    /** A quick (~120 ms) swipe over the content column, like `adb input swipe`. */
    private fun fling(rig: Rig, forward: Boolean) {
        val pager = rig.pager
        val loc = IntArray(2).also { pager.getLocationInWindow(it) }
        val y = loc[1] + pager.height / 2f
        val a = loc[0] + pager.width * 0.8f
        val b = loc[0] + pager.width * 0.2f
        val (from, to) = if (forward) a to b else b to a
        val down = SystemClock.uptimeMillis()
        fun ev(action: Int, x: Float) = MotionEvent.obtain(down, SystemClock.uptimeMillis(), action, x, y, 0).also {
            rig.activity.window.decorView.dispatchTouchEvent(it)
            it.recycle()
        }
        ev(MotionEvent.ACTION_DOWN, from)
        for (i in 1..8) {
            looper.idleFor(15, TimeUnit.MILLISECONDS)
            ev(MotionEvent.ACTION_MOVE, from + (to - from) * i / 8)
        }
        ev(MotionEvent.ACTION_UP, to)
        frames(90) // settle + the page's debounced layout reaction
    }

    private fun expectOne(rig: Rig, forward: Boolean, target: String) {
        val from = rig.ids[rig.pager.currentItem]
        rig.selected.clear()
        fling(rig, forward)
        assertEquals("fling ${if (forward) "forward" else "back"} from $from: pages selected", listOf(target), rig.selected)
        assertEquals("fling from $from must land on $target", target, rig.ids[rig.pager.currentItem])
        assertEquals("pager idle after the fling from $from", ViewPager2.SCROLL_STATE_IDLE, rig.pager.scrollState)
    }

    @Test
    fun `a quick fling moves exactly one page around Playlists`() {
        val rig = launch()
        try {
            expectOne(rig, forward = true, target = "playlists")
            expectOne(rig, forward = true, target = "frame")
            expectOne(rig, forward = false, target = "playlists")
            expectOne(rig, forward = false, target = "dashboard2")
            expectOne(rig, forward = true, target = "playlists")
            assertTrue("pages laid out at transient widths ${rig.transientWidths.distinct()}", rig.transientWidths.isEmpty())

            // Idle on Playlists: the window must stop relaying out (the
            // old design looped ~10x/s through grid cell re-binds).
            frames(120)
            var layouts = 0
            val l = android.view.ViewTreeObserver.OnGlobalLayoutListener { layouts++ }
            rig.activity.window.decorView.viewTreeObserver.addOnGlobalLayoutListener(l)
            frames(125) // 2 s
            rig.activity.window.decorView.viewTreeObserver.removeOnGlobalLayoutListener(l)
            assertTrue("idle Playlists page relaid out $layouts times in 2 s", layouts <= 1)
        } finally {
            rig.activity.finish()
        }
    }

    private fun rectOf(v: View): android.graphics.Rect {
        val l = IntArray(2).also { v.getLocationInWindow(it) }
        return android.graphics.Rect(l[0], l[1], l[0] + v.width, l[1] + v.height)
    }

    private fun all(v: View, out: MutableList<View> = mutableListOf()): List<View> {
        out += v
        if (v is ViewGroup) for (i in 0 until v.childCount) all(v.getChildAt(i), out)
        return out
    }

    @Test
    fun `tapping the output button opens the popup and keeps the page`() {
        val rig = launch()
        try {
            // Arrive the owner's way: from Playlists, with a fling.
            expectOne(rig, forward = true, target = "playlists")
            expectOne(rig, forward = false, target = "dashboard2")
            val cd = rig.activity.getString(R.string.cd_output)
            repeat(3) { n ->
                rig.selected.clear()
                val page = (rig.pager.getChildAt(0) as ViewGroup).let { rv ->
                    (0 until rv.childCount).map { rv.getChildAt(it) }.first { it.left == 0 && it.width == rig.pager.width }
                }
                val button = all(page).filterIsInstance<ImageButton>().firstOrNull { it.contentDescription == cd }
                assertNotNull("output button on dashboard 2", button)
                // Tap the centre of the part of the button its ancestors
                // actually show (a parent narrower than its row clips it).
                val vis = rectOf(button!!)
                var a: android.view.ViewParent? = button.parent
                while (a is View && a !== rig.pager) {
                    assertTrue("tap $n: output button hidden by ${a.javaClass.simpleName}", vis.intersect(rectOf(a)))
                    a = a.parent
                }
                val x = vis.exactCenterX()
                val y = vis.exactCenterY()
                val down = SystemClock.uptimeMillis()
                MotionEvent.obtain(down, down, MotionEvent.ACTION_DOWN, x, y, 0).also {
                    rig.activity.window.decorView.dispatchTouchEvent(it); it.recycle()
                }
                looper.idleFor(80, TimeUnit.MILLISECONDS)
                MotionEvent.obtain(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, x, y, 0).also {
                    rig.activity.window.decorView.dispatchTouchEvent(it); it.recycle()
                }
                frames(60)
                assertEquals("tap $n: page changed", "dashboard2", rig.ids[rig.pager.currentItem])
                assertTrue("tap $n: pages selected ${rig.selected}", rig.selected.isEmpty())
                val popup = ShadowApplication.getInstance().latestPopupWindow
                assertTrue("tap $n: output popup not open", popup != null && popup.isShowing)
                popup!!.dismiss() // the owner's BACK / outside touch
                frames(10)
                assertEquals("tap $n: page changed after closing", "dashboard2", rig.ids[rig.pager.currentItem])
            }
            assertTrue("pages laid out at transient widths ${rig.transientWidths.distinct()}", rig.transientWidths.isEmpty())
        } finally {
            rig.activity.finish()
        }
    }
}
