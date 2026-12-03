package dev.riko.companion

import android.graphics.Rect
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import androidx.viewpager2.widget.ViewPager2
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * Round DB1 layout contract (docs/DASHBOARD.md "Layout"): the info strip
 * spans the FULL width of row 1 — its left edge = Clock's left edge, its
 * right edge = Now playing's right edge (±1 px) — and the strip, the
 * floating mic, the gear, the page dots and the avatar pane are pairwise
 * disjoint. Checked for both avatar sides at the Echo Show 5's REAL screen
 * (960x480 px at 195 dpi = 788x394 dp), the A6c test density
 * (w960dp-h480dp at 195 dpi), mdpi, a 1280x800 tablet and a phone in
 * portrait. Each case prints its rects (evidence in the test XML).
 */
@RunWith(RobolectricTestRunner::class)
class DashboardStripLayoutTest {

    private fun ownRect(v: View): Rect {
        val loc = IntArray(2)
        v.getLocationInWindow(loc)
        return Rect(loc[0], loc[1], loc[0] + v.width, loc[1] + v.height)
    }

    private fun overlap(a: Rect, b: Rect): Boolean =
        minOf(a.right, b.right) > maxOf(a.left, b.left) && minOf(a.bottom, b.bottom) > maxOf(a.top, b.top)

    private fun check(side: String) {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = side
        Riko.settings.avatarWidthPct = 30
        Riko.settings.dashboardPages = 2
        Riko.settings.dashboardTilePages = "" // defaults: clock + now playing + strip on page 1
        val controller = Robolectric.buildActivity(KioskActivity::class.java).setup()
        val activity = controller.get()
        try {
            val dm = activity.resources.displayMetrics
            val layout = {
                activity.window.decorView.measure(
                    View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY),
                    View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY),
                )
                activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
                shadowOf(Looper.getMainLooper()).idle()
            }
            layout()
            val pager = activity.findViewById<ViewPager2>(R.id.pager)
            val dashIdx = activity.pagerPages.indexOfFirst { it.id.startsWith("dashboard") }
            assertTrue("a dashboard page exists", dashIdx >= 0)
            pager.setCurrentItem(dashIdx, false)
            layout()
            layout()
            val rv = pager.getChildAt(0) as ViewGroup
            var page: View? = null
            for (i in 0 until rv.childCount) {
                val c = rv.getChildAt(i)
                if (c.findViewById<View>(R.id.tileColumn) != null && c.width > 0 && ownRect(c).left >= ownRect(pager).left - 1) page = c
            }
            val column = page!!.findViewById<ViewGroup>(R.id.tileColumn)
            assertTrue("page 1 = row 1 + strip row, got ${column.childCount}", column.childCount == 2)
            val row1 = column.getChildAt(0) as ViewGroup
            val stripRow = column.getChildAt(1) as ViewGroup
            val clock = ownRect(row1.getChildAt(0))
            val now = ownRect(row1.getChildAt(row1.childCount - 1))
            val strip = ownRect(stripRow.getChildAt(0))
            val mic = ownRect(activity.findViewById(R.id.micBtn))
            val gear = ownRect(activity.findViewById(R.id.gearBtn))
            val dots = ownRect(activity.findViewById(R.id.pageDots))
            val paneView = activity.findViewById<View>(R.id.avatarPane)
            val pane = ownRect(paneView)
            val cfg = activity.resources.configuration
            println(
                "DB1 rects ${dm.widthPixels}x${dm.heightPixels}px @${dm.densityDpi}dpi " +
                    "(${cfg.screenWidthDp}x${cfg.screenHeightDp}dp) side=$side: clock=$clock now=$now " +
                    "strip=$strip mic=$mic gear=$gear dots=$dots pane=$pane paneVisible=${paneView.visibility == View.VISIBLE}",
            )
            val tag = "${dm.widthPixels}x${dm.heightPixels}@${dm.densityDpi} side=$side"
            assertTrue("$tag: strip $strip has no size", strip.width() > 0 && strip.height() > 0)
            assertTrue("$tag: strip left ${strip.left} != clock left ${clock.left}", kotlin.math.abs(strip.left - clock.left) <= 1)
            assertTrue("$tag: strip right ${strip.right} != now-playing right ${now.right}", kotlin.math.abs(strip.right - now.right) <= 1)
            assertTrue("$tag: strip $strip must sit below row 1", strip.top >= clock.bottom && strip.top >= now.bottom)
            val named = mutableListOf("strip" to strip, "mic" to mic, "gear" to gear, "dots" to dots)
            if (paneView.visibility == View.VISIBLE && pane.width() > 0) named += "pane" to pane
            for (a in named.indices) for (b in a + 1 until named.size) {
                val (na, ra) = named[a]
                val (nb, rb) = named[b]
                assertTrue("$tag: $na $ra overlaps $nb $rb", !overlap(ra, rb))
            }
            // the strip is fully on screen and keeps its fixed height
            assertTrue("$tag: strip $strip off screen", strip.bottom <= dm.heightPixels && strip.left >= 0 && strip.right <= dm.widthPixels)
            val expectH = (dev.riko.companion.pages.dashboard.TileLayout.STRIP_DP * dm.density).toInt()
            assertTrue("$tag: strip height ${strip.height()} != $expectH", kotlin.math.abs(strip.height() - expectH) <= 1)
        } finally {
            activity.finish()
        }
    }

    // Echo Show 5: the REAL screen (960x480 px at 195 dpi).
    @Test
    @Config(qualifiers = "w788dp-h394dp-land-195dpi")
    fun `show real screen pane left`() = check("left")

    @Test
    @Config(qualifiers = "w788dp-h394dp-land-195dpi")
    fun `show real screen pane right`() = check("right")

    // The A6c suite's density case (960x480 dp at 195 dpi).
    @Test
    @Config(qualifiers = "w960dp-h480dp-land-195dpi")
    fun `show test density pane left`() = check("left")

    @Test
    @Config(qualifiers = "w960dp-h480dp-land-195dpi")
    fun `show test density pane right`() = check("right")

    @Test
    @Config(qualifiers = "w960dp-h480dp-land-mdpi")
    fun `mdpi pane left`() = check("left")

    @Test
    @Config(qualifiers = "w960dp-h480dp-land-mdpi")
    fun `mdpi pane right`() = check("right")

    @Test
    @Config(qualifiers = "w1280dp-h800dp-land-mdpi")
    fun `tablet pane left`() = check("left")

    @Test
    @Config(qualifiers = "w1280dp-h800dp-land-mdpi")
    fun `tablet pane right`() = check("right")

    @Test
    @Config(qualifiers = "w392dp-h850dp-port-xhdpi")
    fun `phone portrait pane left`() = check("left")

    @Test
    @Config(qualifiers = "w392dp-h850dp-port-xhdpi")
    fun `phone portrait pane right`() = check("right")
}
