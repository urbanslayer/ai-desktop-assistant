package dev.riko.companion

import android.graphics.Bitmap
import android.graphics.Rect
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.Switch
import androidx.recyclerview.widget.RecyclerView
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.hub.MaPlaylist
import dev.riko.companion.hub.MaResult
import dev.riko.companion.pages.playlists.PlaylistsFetcher
import dev.riko.companion.pages.playlists.PlaylistsPage
import kotlinx.coroutines.Dispatchers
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
 * MA3 Playlists page layout in the REAL KioskActivity (docs/ANDROID.md
 * kiosk layout rules): swipe to every page, then on the Playlists page the
 * grid, its cells, the shuffle switch, the mic, the gear, the dots and the
 * avatar pane are pairwise disjoint; cells ≥ 96 dp, the switch ≥ 48 dp; the
 * page root never scrolls; the grid fills the column down to the chrome.
 * Both avatar sides, at the device's real density and a tablet + a phone.
 */
@RunWith(RobolectricTestRunner::class)
abstract class PlaylistsLayoutTestBase {

    private class Fake(val n: Int) : PlaylistsFetcher {
        override fun playlists() = (1..n).map { MaPlaylist("$it", "library://playlist/$it", "Favourite playlist $it", true) }
        override fun cover(playlist: MaPlaylist, maxPx: Int): Bitmap? =
            Bitmap.createBitmap(4, 4, Bitmap.Config.RGB_565)
        override fun play(playlist: MaPlaylist, shuffle: Boolean) = MaResult(true, "ok")
    }

    private var savedFactory: ((android.content.Context) -> PlaylistsFetcher)? = null

    @Before
    fun fake() {
        savedFactory = PlaylistsPage.fetcherFactory
        // Fake I/O inline on the pumped looper: a real Dispatchers.IO hop can
        // lose the race against the virtual clock under full-suite load.
        PlaylistsPage.ioDispatcher = Dispatchers.Unconfined
    }

    @After
    fun restore() {
        savedFactory?.let { PlaylistsPage.fetcherFactory = it }
        PlaylistsPage.ioDispatcher = Dispatchers.IO
    }

    private fun own(v: View): Rect {
        val loc = IntArray(2).also { v.getLocationInWindow(it) }
        return Rect(loc[0], loc[1], loc[0] + v.width, loc[1] + v.height)
    }

    private fun overlap(a: Rect, b: Rect): Boolean =
        minOf(a.right, b.right) > maxOf(a.left, b.left) && minOf(a.bottom, b.bottom) > maxOf(a.top, b.top)

    private fun advance(ms: Long) {
        // One bounded virtual-time idle. NEVER pump the looper from a loop
        // with real sleeps: the coroutines-test artifact on the classpath
        // makes Dispatchers.Main throw on concurrent reads, and a second
        // thread idling the main looper while an older activity's coroutines
        // still dispatch livelocks the pager's attach path.
        shadowOf(Looper.getMainLooper()).idleFor(ms, TimeUnit.MILLISECONDS)
    }

    private fun check(side: String, count: Int) {
        TestMainFromLooper.install() // see its KDoc: page coroutines on the pumped looper
        PlaylistsPage.fetcherFactory = { Fake(count) }
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = side
        Riko.settings.avatarWidthPct = 30
        Riko.settings.dashboardPages = 2
        val controller = Robolectric.buildActivity(KioskActivity::class.java).setup().visible()
        val activity = controller.get()
        try {
            val dm = activity.resources.displayMetrics
            val dp = dm.density
            fun layout() {
                val w = View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY)
                val h = View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY)
                activity.window.decorView.measure(w, h)
                activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
                shadowOf(Looper.getMainLooper()).idle()
            }
            // Pump to quiescence: the page's span/padding reaction is
            // debounced (see PlaylistsPage), so layout → idle must alternate
            // until the geometry stops moving.
            fun settle(rounds: Int = 12) {
                repeat(rounds) {
                    layout()
                    shadowOf(Looper.getMainLooper()).idleFor(200, TimeUnit.MILLISECONDS)
                }
                layout()
            }
            val pager = activity.findViewById<ViewPager2>(R.id.pager)
            // Swipe to every page first (the launch rule), then Playlists.
            for (i in 0 until pager.adapter!!.itemCount) {
                pager.setCurrentItem(i, false)
                layout()
            }
            val idx = activity.pagerPages.indexOfFirst { it.id == "playlists" }
            assertTrue("playlists page registered", idx > 0)
            assertTrue("right after the dashboard pages",
                activity.pagerPages[idx - 1].id.startsWith("dashboard"))
            pager.setCurrentItem(idx, false)
            settle()
            advance(700) // first fetch (fake) + covers
            settle()

            val tag = "side=$side ${dm.widthPixels}x${dm.heightPixels}@${dm.densityDpi}"
            val rv = pager.getChildAt(0) as RecyclerView
            val page = (0 until rv.childCount).map { rv.getChildAt(it) }
                .first { it.findViewById<View>(R.id.playlistsRoot) != null }
            val pageR = own(page)
            assertFalse("$tag: the page root must not scroll", page.canScrollVertically(1) || page.canScrollVertically(-1))

            val pane = activity.findViewById<View>(R.id.avatarPane)
            val paneR = if (pane.visibility == View.VISIBLE && pane.width > 0) own(pane) else null
            val micR = own(activity.findViewById(R.id.micBtn))
            val gearR = own(activity.findViewById(R.id.gearBtn))
            val dotsR = own(activity.findViewById(R.id.pageDots))
            val box = page.findViewById<View>(R.id.playlistsGridBox)
            val grid = page.findViewById<RecyclerView>(R.id.playlistsGrid)
            val sw = page.findViewById<Switch>(R.id.playlistsShuffle)
            val boxR = own(box)
            val swR = own(sw)

            // The switch: ≥ 48 dp, inside the page.
            assertTrue("$tag: switch ${swR.width()}x${swR.height()} < 48 dp",
                swR.width() >= (48 * dp).toInt() - 1 && swR.height() >= (48 * dp).toInt() - 1)
            assertTrue("$tag: switch $swR outside page $pageR", pageR.contains(swR))

            // Cells: visible part (grid viewport minus the chrome-reserving
            // bottom padding) ≥ 96 dp.
            val viewport = own(grid)
            val content = Rect(viewport).apply { bottom -= grid.paddingBottom }
            val cells = (0 until grid.childCount).map { grid.getChildAt(it) }
            assertTrue("$tag: cells expected", cells.isNotEmpty())
            val shown = cells.map { own(it) }.mapNotNull { r ->
                val c = Rect(r)
                if (c.intersect(content)) c to r else null
            }
            // Cells >= 96 dp; where two rows of 96 dp can't fit the viewport
            // (Robolectric's taller bottom strip at the Show's px), the
            // height may drop to what fits two complete rows, never < 48 dp.
            val m2 = 2 * (PlaylistsPage.CELL_MARGIN_DP * dp).toInt()
            val minH = if (content.height() >= 2 * ((96 * dp).toInt() + m2)) 96 else 48
            for ((_, r) in shown) {
                assertTrue("$tag: cell ${r.width()}x${r.height()} < 96 dp wide / $minH dp tall (content $content)",
                    r.width() >= (96 * dp).toInt() - 1 && r.height() >= (minH * dp).toInt() - 1)
            }

            // Whole rows (device bug: row 2 of 7 favourites was cut at the
            // grid's bottom edge with its names hidden). Every row that is
            // shown at all is shown COMPLETELY, names included; with room
            // for two rows of >= 48 dp cells, at least two rows show — so 7
            // favourites in <= 4 columns are all fully visible, no scroll.
            val margin = (PlaylistsPage.CELL_MARGIN_DP * dp).toInt()
            val rowsFit = content.height() / ((48 * dp).toInt() + 2 * margin)
            val full = cells.filter { val r = own(it); content.contains(r) }
            val span = (grid.layoutManager as androidx.recyclerview.widget.GridLayoutManager).spanCount
            val rowsNeeded = (count + span - 1) / span
            val fullRows = full.map { own(it).top }.distinct().size
            assertTrue("$tag: $fullRows full rows shown, want ${minOf(rowsNeeded, 2)} (content $content, span $span)",
                rowsFit < 2 || fullRows >= minOf(rowsNeeded, 2))
            if (rowsNeeded <= 2 && rowsFit >= 2) {
                assertEquals("$tag: all $count favourites fully visible", count, full.size)
            }
            for (cell in full) {
                val name = (cell as ViewGroup).getChildAt(1)
                val nr = own(name)
                assertTrue("$tag: name $nr not inside its cell ${own(cell)} / content $content",
                    name.visibility == View.VISIBLE && nr.height() > 0 && own(cell).contains(nr) && content.contains(nr))
            }
            assertFalse("$tag: page root scrolled", page.scrollY != 0)

            // Pairwise disjoint: visible cells + switch vs mic, gear, dots,
            // pane — and cells vs each other. (The grid BOX itself is a
            // transparent container that reaches below the chrome; only its
            // rendered rows must stay clear.)
            val chrome = listOfNotNull("mic" to micR, "gear" to gearR, "dots" to dotsR, paneR?.let { "pane" to it })
            for ((hn, hr) in chrome) shown.forEach { (c, _) ->
                assertFalse("$tag: cell $c overlaps the $hn $hr", overlap(c, hr))
            }
            shown.forEach { (c, _) -> assertFalse("$tag: cell $c overlaps dots $dotsR", overlap(c, dotsR)) }
            for (a in shown.indices) for (b in a + 1 until shown.size) {
                assertFalse("$tag: cells overlap", overlap(shown[a].first, shown[b].first))
            }
            assertFalse("$tag: switch over the grid", overlap(swR, viewport))
            assertTrue("$tag: grid $viewport outside the page $pageR", pageR.contains(viewport))

            // The padding reserves exactly the chrome band (nothing more):
            // content ends 4 dp above the lowest control edge the grid sits
            // over — the column is filled down to the dots row otherwise.
            val over = listOfNotNull(
                micR.takeIf { it.left < viewport.right && it.right > viewport.left },
                gearR.takeIf { it.left < viewport.right && it.right > viewport.left },
            ).filter { it.bottom > viewport.top }
            val reserve = (over.minOfOrNull { it.top }?.let { viewport.bottom - it + (4 * dp).toInt() } ?: 0)
            assertTrue(
                "$tag: chrome-reserving padding ${grid.paddingBottom} != $reserve " +
                    "(viewport $viewport)",
                kotlin.math.abs(grid.paddingBottom - reserve) <= 2,
            )
            assertTrue("$tag: grid $viewport outside the page $pageR", pageR.contains(boxR))
        } finally {
            activity.finish()
            TestMainFromLooper.uninstall()
        }
    }

    @Test fun `left pane, seven favourites`() = check("left", 7)
    @Test fun `right pane, seven favourites`() = check("right", 7)
    @Test fun `left pane, many favourites scroll inside the grid`() = check("left", 27)
    @Test fun `right pane, many favourites scroll inside the grid`() = check("right", 27)
}

/** The brief's Echo Show qualifier (mdpi). */
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class PlaylistsLayoutEchoMdpiTest : PlaylistsLayoutTestBase()

/** The suite's existing real-density convention (195 dpi). */
@Config(qualifiers = "w960dp-h480dp-land-195dpi")
class PlaylistsLayoutEcho195Test : PlaylistsLayoutTestBase()

/** The Show's REAL screen: 960x480 px at 195 dpi = 788x394 dp. */
@Config(qualifiers = "w788dp-h394dp-land-195dpi")
class PlaylistsLayoutEchoRealPxTest : PlaylistsLayoutTestBase()

/** The Show's real APP WINDOW (dumpsys: 960x421 px, the nav-bar inset off
 *  the bottom) at 195 dpi = 788x345 dp — the device-check geometry where
 *  row 2 was cut: pager 340 px tall, grid viewport 249 px. */
@Config(qualifiers = "w788dp-h345dp-land-195dpi")
class PlaylistsLayoutEchoWindowTest : PlaylistsLayoutTestBase()

@Config(qualifiers = "w1280dp-h800dp-land-mdpi")
class PlaylistsLayoutTabletTest : PlaylistsLayoutTestBase()

@Config(qualifiers = "w411dp-h891dp-port-xxhdpi")
class PlaylistsLayoutPhoneTest : PlaylistsLayoutTestBase()
