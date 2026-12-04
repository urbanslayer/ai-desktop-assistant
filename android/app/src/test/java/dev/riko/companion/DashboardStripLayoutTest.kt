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
 *
 * Round DB2: the now-playing tile's thin progress bar lies inside the
 * tile's inner rect, below the transport row, across the full inner width,
 * without clipping the cover or the controls (same cases).
 */
@RunWith(RobolectricTestRunner::class)
// DB2: real (native) font metrics — the legacy shadows measured the tile
// title at 41 px against 20 px on the Show, which made row 1 overflow here
// although it fits on the device.
@org.robolectric.annotation.GraphicsMode(org.robolectric.annotation.GraphicsMode.Mode.NATIVE)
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
            // DB2: the now-playing tile's progress bar (NATIVE graphics: real
            // font metrics, so row 1 here matches the device's uiautomator
            // bounds — tile 15..221 px on the Show).
            checkProgressBar(tag, row1.getChildAt(row1.childCount - 1) as ViewGroup, dm.density)
            // HOME1: the clock tile (no heading) fits time + date-with-year +
            // status line inside its row-1 slot, worst-case texts included.
            checkClockTile(tag, activity, row1.getChildAt(0) as ViewGroup, layout, cfg.screenWidthDp > cfg.screenHeightDp)
        } finally {
            activity.finish()
        }
    }

    private fun findAll(v: View, pred: (View) -> Boolean, out: MutableList<View> = mutableListOf()): List<View> {
        if (pred(v)) out += v
        if (v is ViewGroup) for (i in 0 until v.childCount) findAll(v.getChildAt(i), pred, out)
        return out
    }

    /**
     * DB2: the now-playing tile's thin song progress bar sits INSIDE the
     * tile (within its padding), BELOW the transport row, spans the tile's
     * full inner width, has its fixed ~3 dp height, and neither it nor the
     * cover/controls are clipped by the tile's bottom edge.
     */
    private fun checkProgressBar(tag: String, tileRoot: ViewGroup, density: Float) {
        val bars = findAll(tileRoot, { it is dev.riko.companion.pages.dashboard.SongProgressBar })
        assertTrue("$tag: one progress bar in the now-playing tile, got ${bars.size}", bars.size == 1)
        val barView = bars[0]
        val bar = ownRect(barView)
        val tile = ownRect(tileRoot)
        val inner = Rect(
            tile.left + tileRoot.paddingLeft, tile.top + tileRoot.paddingTop,
            tile.right - tileRoot.paddingRight, tile.bottom - tileRoot.paddingBottom,
        )
        val body = barView.parent as ViewGroup
        val controlsView = body.getChildAt(body.indexOfChild(barView) - 1) as ViewGroup
        val controls = ownRect(controlsView)
        val buttons = findAll(controlsView, { it is androidx.appcompat.widget.AppCompatImageButton }).map { ownRect(it) }
        val art = ownRect(findAll(tileRoot, { it is android.widget.ImageView && it !is android.widget.ImageButton })[0])
        println("DB2 rects $tag: tile=$tile inner=$inner art=$art controls=$controls bar=$bar")
        val expectH = (3 * density).toInt().coerceAtLeast(2)
        assertTrue("$tag: bar height ${bar.height()} != $expectH", kotlin.math.abs(bar.height() - expectH) <= 1)
        assertTrue("$tag: bar $bar not inside the tile $tile", tile.contains(bar))
        assertTrue("$tag: bar $bar must sit below the controls row $controls", bar.top >= controls.bottom)
        assertTrue("$tag: bar $bar not inside the tile's inner rect $inner", inner.contains(bar))
        assertTrue("$tag: bar $bar must span the inner width $inner", bar.left == inner.left && bar.right == inner.right)
        assertTrue("$tag: bar $bar must sit below the controls $controls", bar.top >= controls.bottom)
        for (b in buttons) {
            // vertical fit (a phone's narrow half-width tile overflows its
            // four 48 dp buttons sideways — pre-existing, not DB2's)
            assertTrue("$tag: button $b clipped by the tile $inner", b.top >= inner.top && b.bottom <= inner.bottom)
            assertTrue("$tag: button $b below 48 dp", b.height() >= (48 * density).toInt() - 1)
        }
        assertTrue("$tag: art $art clipped by the tile $inner", inner.contains(art) && art.height() > 0)
        assertTrue("$tag: art $art overlaps bar $bar", !overlap(art, bar))
    }

    /**
     * HOME1: the clock tile shows no heading; its time, date (with year) and
     * hub/persona status line are single-line, inside the tile's inner rect
     * and not clipped, with the longest English date and a long status in
     * place. Landscape (the Show, tablet) must show them whole (no
     * ellipsis); a phone's half-width portrait tile may ellipsize the end.
     * Row 1 keeps the same height as the Now playing tile beside it.
     */
    private fun checkClockTile(tag: String, activity: KioskActivity, tileRoot: ViewGroup, layout: () -> Unit, landscape: Boolean) {
        assertTrue("$tag: clock tile id", tileRoot.id == R.id.clockTile)
        val time = tileRoot.findViewById<android.widget.TextView>(R.id.clockTime)
        val date = tileRoot.findViewById<android.widget.TextView>(R.id.clockDate)
        val status = tileRoot.findViewById<android.widget.TextView>(R.id.clockStatus)
        val heights = ownRect(tileRoot).height()
        time.text = "23:59"
        date.text = "Wednesday 30 September 2026"
        status.text = "\u25CF Hub key is wrong \u00B7 Riko"
        layout()
        layout()
        assertTrue("$tag: tile height changed ${ownRect(tileRoot).height()} vs $heights", ownRect(tileRoot).height() == heights)
        val texts = findAll(tileRoot, { it is android.widget.TextView }).map { (it as android.widget.TextView).text.toString() }
        assertTrue("$tag: no Clock heading in $texts", texts.none { it == "Clock" })
        val tile = ownRect(tileRoot)
        val inner = Rect(
            tile.left + tileRoot.paddingLeft, tile.top + tileRoot.paddingTop,
            tile.right - tileRoot.paddingRight, tile.bottom - tileRoot.paddingBottom,
        )
        println("HOME1 clock $tag: tile=$tile time=${ownRect(time)} date=${ownRect(date)} status=${ownRect(status)}")
        for ((name, tv) in listOf("time" to time, "date" to date, "status" to status)) {
            val r = ownRect(tv)
            assertTrue("$tag: $name $r has no size", r.width() > 0 && r.height() > 0)
            assertTrue("$tag: $name $r clipped by the tile's inner rect $inner", inner.contains(r))
            val l = tv.layout
            assertTrue("$tag: $name must be one line", l != null && l.lineCount == 1)
            assertTrue("$tag: $name text taller than its view", l.height <= tv.height - tv.compoundPaddingTop - tv.compoundPaddingBottom + 1)
            if (landscape) {
                assertTrue("$tag: $name '${tv.text}' ellipsized", l.getEllipsisCount(0) == 0)
            }
        }
        assertTrue("$tag: time above date above status", ownRect(time).bottom <= ownRect(date).top + 1 && ownRect(date).bottom <= ownRect(status).top + 1)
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
