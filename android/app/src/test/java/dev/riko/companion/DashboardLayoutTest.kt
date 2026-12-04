package dev.riko.companion

import android.graphics.Rect
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.ImageButton
import android.widget.Switch
import androidx.viewpager2.widget.ViewPager2
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.android.controller.ActivityController

/**
 * A6c device-review layout suite (Echo Show 5: 960x480, avatar pane docked
 * on either side; plus a 1280x800 tablet): every dashboard tile must be
 * FULLY visible inside the page — nothing clipped, nothing over the avatar
 * pane, the floating mic, the gear or the dots row. The mic and the gear
 * live INSIDE the content column (A6c contract, docs/ANDROID.md "Pane
 * layout"): mic at the column's outer bottom corner (pane left → screen
 * right, pane right → screen left), gear beside the page dots on the
 * opposite end. The grid fills the column down to the slim dots row (no
 * empty bottom band, no scrolling) and reserves only the mic corner on its
 * bottom row. Every control stays a >= 48 dp target.
 */
@RunWith(RobolectricTestRunner::class)
// 195dpi = the real Echo Show 5 density; mdpi would hide text-vs-slot
// clipping that the device shows (sp text scales with density).
@Config(qualifiers = "w960dp-h480dp-land-195dpi")
class DashboardLayoutTest {

    private fun rectOf(v: View): Rect = Rect().also { v.getGlobalVisibleRect(it) }

    private fun ownRect(v: View): Rect {
        val loc = IntArray(2)
        v.getLocationInWindow(loc)
        return Rect(loc[0], loc[1], loc[0] + v.width, loc[1] + v.height)
    }

    private fun overlapArea(a: Rect, b: Rect): Long {
        val w = minOf(a.right, b.right) - maxOf(a.left, b.left)
        val h = minOf(a.bottom, b.bottom) - maxOf(a.top, b.top)
        return if (w <= 0 || h <= 0) 0L else w.toLong() * h.toLong()
    }

    private fun walk(v: View, out: MutableList<View>) {
        out += v
        if (v is ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i), out)
    }

    private fun launch(side: String): Pair<ActivityController<KioskActivity>, () -> Unit> {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = side
        Riko.settings.avatarWidthPct = 30
        val controller = Robolectric.buildActivity(KioskActivity::class.java).setup()
        val activity = controller.get()
        val dm = activity.resources.displayMetrics
        val layout = {
            val specW = View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY)
            val specH = View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY)
            activity.window.decorView.measure(specW, specH)
            activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
            shadowOf(Looper.getMainLooper()).idle()
        }
        layout()
        return controller to layout
    }

    /** UI2: the mic floats in the SCREEN's outer bottom corner (8 dp edge
     *  margins, ≥96 dp), the gear rides the dots row on the opposite end,
     *  and neither ever touches the avatar pane, the dots, or the strip's
     *  bubble/chip block. */
    private fun assertMicAndGearInContentColumn(activity: KioskActivity, side: String) {
        val dp = activity.resources.displayMetrics.density
        val mic = activity.findViewById<View>(R.id.micBtn)
        val gear = activity.findViewById<View>(R.id.gearBtn)
        val pane = activity.findViewById<View>(R.id.avatarPane)
        val col = ownRect(activity.findViewById(R.id.contentCol))
        val bar = ownRect(activity.findViewById(R.id.dotsBar))
        val micR = ownRect(mic)
        val gearR = ownRect(gear)
        val paneR = ownRect(pane)

        // Nothing but the bubble/chip block may ever cover her (contract 1),
        // and the mic must never reach the pane's column.
        assertTrue("side=$side: mic $micR sits over the pane $paneR", overlapArea(micR, paneR) == 0L)
        assertTrue("side=$side: gear $gearR sits over the pane $paneR", overlapArea(gearR, paneR) == 0L)

        // UI2: the mic floats horizontally inside the content column (so it
        // can never reach the pane) but hangs BELOW it, in the screen's
        // bottom corner. The gear stays inside the column. Mic ≥ 96 dp
        // (spec line 98).
        val tol = 2
        val screenH = activity.resources.displayMetrics.heightPixels
        assertTrue("side=$side: mic $micR outside content column $col",
            micR.left >= col.left - tol && micR.right <= col.right + tol &&
                micR.top >= col.top - tol && micR.bottom <= screenH + tol)
        assertTrue("side=$side: gear $gearR outside content column $col",
            gearR.left >= col.left - tol && gearR.right <= col.right + tol)
        assertTrue("side=$side: mic ${micR.width()}x${micR.height()} < 96 dp",
            micR.width() >= (96 * dp).toInt() - tol && micR.height() >= (96 * dp).toInt() - tol)

        // Mic at the OUTER bottom corner of the SCREEN: screen-right edge
        // with the pane on the left, screen-left edge (mirrored) with the
        // pane on the right, 8 dp in from the bottom edge.
        if (side == "right") {
            assertTrue("side=$side: mic $micR not at the column's left edge $col",
                micR.left - col.left <= (14 * dp).toInt())
            assertTrue("side=$side: gear $gearR not opposite the mic (col $col)",
                gearR.right >= col.right - (4 * dp).toInt())
        } else {
            assertTrue("side=$side: mic $micR not at the column's right edge $col",
                col.right - micR.right <= (14 * dp).toInt())
            assertTrue("side=$side: gear $gearR not opposite the mic (col $col)",
                gearR.left <= col.left + (16 * dp).toInt())
        }
        assertTrue("side=$side: mic $micR not anchored to the screen's bottom edge ($screenH)",
            kotlin.math.abs(screenH - micR.bottom - (8 * dp).toInt()) <= 2)
        val barMid = (bar.top + bar.bottom) / 2
        val gearMid = (gearR.top + gearR.bottom) / 2
        assertTrue("side=$side: gear $gearR not centred on the dots row $bar",
            kotlin.math.abs(gearMid - barMid) <= 2)
        // Gear and mic never touch each other (dots row belongs to the dots).
        assertTrue("side=$side: mic $micR overlaps gear $gearR", overlapArea(micR, gearR) == 0L)
        // UI2: the lowered mic also never touches the page dots or the
        // strip's bubble/chip block (micSpace + the strip's mic-side
        // padding reserve its footprint).
        val dots = ownRect(activity.findViewById(R.id.pageDots))
        val bubble = ownRect(activity.findViewById(R.id.bubble))
        val chips = ownRect(activity.findViewById(R.id.chipRow))
        assertTrue("side=$side: mic $micR overlaps the page dots $dots",
            overlapArea(micR, dots) == 0L)
        assertTrue("side=$side: mic $micR overlaps her last line $bubble",
            overlapArea(micR, bubble) == 0L)
        assertTrue("side=$side: mic $micR overlaps the status chips $chips",
            overlapArea(micR, chips) == 0L)
    }

    private fun assertGridFillsScreenNoScroll(side: String) {
        val (controller, layout) = launch(side)
        val activity = controller.get()
        try {
            val pager = activity.findViewById<ViewPager2>(R.id.pager)
            // dashboard 1-2, playlists (MA3), frame, more (HOME1: no home page)
            assertEquals(5, pager.adapter!!.itemCount)
            assertEquals(
                listOf("dashboard1", "dashboard2", "playlists", "frame", "more"),
                activity.pagerPages.map { it.id },
            )
            val pane = activity.findViewById<View>(R.id.avatarPane)
            val mic = activity.findViewById<View>(R.id.micBtn)
            val gear = activity.findViewById<View>(R.id.gearBtn)
            val dotsBar = activity.findViewById<View>(R.id.dotsBar)
            val dots = activity.findViewById<View>(R.id.pageDots)
            val dp = activity.resources.displayMetrics.density

            assertMicAndGearInContentColumn(activity, side)

            for (pageIdx in 0..4) {
                pager.setCurrentItem(pageIdx, false)
                layout()
                layout() // a side re-order only settles after the first pass
                assertMicAndGearInContentColumn(activity, side)
                val rv = pager.getChildAt(0) as ViewGroup
                assertTrue("page $pageIdx must have an attached view", rv.childCount > 0)
                val page = rv.getChildAt(0)
                val scroll = rectOf(page)
                val pr = rectOf(pager)
                val chipRect = rectOf(activity.findViewById(R.id.bottomStrip))
                val paneRect = rectOf(pane)
                val micRect = ownRect(mic)
                val gearRect = ownRect(gear)
                val dotsRect = ownRect(dots)
                val pageId = activity.pagerPages.getOrNull(pageIdx)?.id
                val framePage = pageId == "frame"

                // The page lives inside the pager, never under the dots row,
                // the chips or the avatar pane's column.
                assertTrue(
                    "side=$side page=$pageIdx: viewport $scroll runs under the chips $chipRect",
                    scroll.bottom <= chipRect.top + 1,
                )
                assertTrue(
                    "side=$side page=$pageIdx: viewport $scroll outside pager $pr",
                    scroll.left >= pr.left - 1 && scroll.right <= pr.right + 1 &&
                        scroll.top >= pr.top - 1 && scroll.bottom <= pr.bottom + 1,
                )
                if (pane.visibility == View.VISIBLE && pane.width > 0) {
                    assertTrue(
                        "side=$side page=$pageIdx: viewport $scroll under the pane $paneRect",
                        overlapArea(scroll, paneRect) == 0L,
                    )
                }

                val leaves = mutableListOf<View>()
                walk(page, leaves)
                for (leaf in leaves) {
                    if (leaf.visibility != View.VISIBLE || leaf.width == 0 || leaf.height == 0) continue
                    val vis = rectOf(leaf)
                    val own = ownRect(leaf)
                    // A6c: the mic floats INSIDE the pager area, so only what
                    // the page actually PAINTS (tiles, texts, controls — a
                    // view with content or a background) may not touch it;
                    // transparent full-page wrappers necessarily span the
                    // corner without covering anything.
                    val paints = leaf is android.widget.TextView ||
                        leaf is android.widget.ImageView || leaf.isClickable ||
                        (leaf !== page && leaf.background != null)
                    // 1) Nothing clipped: the visible rect must equal the view's
                    //    own bounds (the old Now playing tile sliced its rows).
                    assertTrue(
                        "side=$side page=$pageIdx: ${leaf.javaClass.simpleName} $leaf at $own " +
                            "is clipped to $vis",
                        vis.width() >= leaf.width - 1 && vis.height() >= leaf.height - 1,
                    )
                    // 2) Fully inside the visible page (no scroll offset needed).
                    assertTrue(
                        "side=$side page=$pageIdx: ${leaf.javaClass.simpleName} $own outside page $scroll",
                        own.left >= scroll.left - 1 && own.right <= scroll.right + 1 &&
                            own.top >= scroll.top - 1 && own.bottom <= scroll.bottom + 1,
                    )
                    // 3) Nothing the page paints over the mic, the gear or
                    //    the dots — EXCEPT the full-bleed photo itself
                    //    (A6c contract 4: the mic may float over the photo;
                    //    the idle full-screen frame hides the mic). The gear
                    //    band may graze the pager's empty bottom padding by
                    //    design (48 dp target in the slim 32 dp row) — no
                    //    PAINTED content may sit under it. (The full-bleed
                    //    photo is exempt from BOTH floating controls.)
                    if (paints && !framePage) {
                        assertTrue(
                            "side=$side page=$pageIdx: $own " +
                                "[${leaf.javaClass.simpleName}] overlaps the mic $micRect",
                            overlapArea(own, micRect) == 0L,
                        )
                        assertTrue(
                            "side=$side page=$pageIdx: $own overlaps the gear $gearRect",
                            overlapArea(own, gearRect) == 0L,
                        )
                    }
                    if (paints) {
                        assertTrue(
                            "side=$side page=$pageIdx: $own overlaps the page dots $dotsRect",
                            overlapArea(own, dotsRect) == 0L,
                        )
                    }
                    if (pane.visibility == View.VISIBLE && pane.width > 0) {
                        assertTrue(
                            "side=$side page=$pageIdx: $own slips into the pane column $paneRect",
                            overlapArea(own, paneRect) == 0L,
                        )
                    }
                    // 4) Touch targets: every clickable page control >= 48 dp.
                    if ((leaf is ImageButton || leaf is Switch || leaf.isClickable) &&
                        (pageId?.startsWith("dashboard") == true || pageId == "playlists")
                    ) {
                        val min = (48 * dp).toInt()
                        assertTrue(
                            "side=$side page=$pageIdx: control ${leaf.javaClass.simpleName} " +
                                "${leaf.width}x${leaf.height} < ${min}px",
                            leaf.width >= min && leaf.height >= min,
                        )
                    }
                }

                if (pageId?.startsWith("dashboard") != true) continue // dashboard pages get the grid rules

                val column = page.findViewById<ViewGroup>(R.id.tileColumn)
                assertTrue("dashboard page $pageIdx renders content", column.childCount > 0)
                // NO scrolling possible or needed: the grid IS the page
                // (the A6 ScrollView collapsed its weights and overflowed).
                assertTrue(
                    "side=$side page=$pageIdx: grid ${ownRect(column)} outside page $scroll",
                    ownRect(column).bottom <= scroll.bottom + 1 && ownRect(column).top >= scroll.top - 1,
                )
                // FILLS the height: the grid reaches the bottom of the page
                // (minus the page's own 12 dp padding) — no empty bottom band.
                assertTrue(
                    "side=$side page=$pageIdx: grid fills only ${column.height} of ${page.height}",
                    column.height >= page.height - 2 * ((12 * dp).toInt() + 2),
                )
                // A6c: no reserved mic band either — the grid bottom comes to
                // within 40 dp of the dots row (the A6b grid stopped ~150 px
                // above it and left a full-width dead zone).
                val dotsTop = ownRect(dotsBar).top
                assertTrue(
                    "side=$side page=$pageIdx: grid bottom ${ownRect(column).bottom} to dots " +
                        "row $dotsTop is an empty band",
                    ownRect(column).bottom >= dotsTop - (40 * dp).toInt(),
                )
                // Tile cards never overlap each other.
                val cards = mutableListOf<View>()
                for (i in 0 until column.childCount) {
                    val row = column.getChildAt(i) as ViewGroup
                    for (j in 0 until row.childCount) cards += row.getChildAt(j)
                }
                assertTrue("page $pageIdx has tile cards", cards.isNotEmpty())
                for (a in cards.indices) for (b in a + 1 until cards.size) {
                    assertTrue(
                        "side=$side page=$pageIdx: cards overlap ${ownRect(cards[a])} / ${ownRect(cards[b])}",
                        overlapArea(ownRect(cards[a]), ownRect(cards[b])) == 0L,
                    )
                }
            }
        } finally {
            activity.finish()
        }
    }

    @Test
    fun `grid fills the screen with the pane on the left`() = assertGridFillsScreenNoScroll("left")

    @Test
    fun `grid fills the screen with the pane on the right`() = assertGridFillsScreenNoScroll("right")

    @Test
    @Config(qualifiers = "w1280dp-h800dp-land-mdpi")
    fun `grid scales up sensibly on a 1280x800 tablet with the pane on the left`() =
        assertGridFillsScreenNoScroll("left")

    @Test
    @Config(qualifiers = "w1280dp-h800dp-land-mdpi")
    fun `grid scales up sensibly on a 1280x800 tablet with the pane on the right`() =
        assertGridFillsScreenNoScroll("right")

    @Test
    fun `gear sits in the dots row beside the dots and overlaps no tile`() {
        for (side in listOf("left", "right")) {
            val (controller, layout) = launch(side)
            val activity = controller.get()
            try {
                layout()
                val gear = activity.findViewById<View>(R.id.gearBtn)
                val gearR = ownRect(gear) // 48 dp target overflows the 32 dp row by design
                val pager = rectOf(activity.findViewById<View>(R.id.pager))
                val bar = ownRect(activity.findViewById(R.id.dotsBar))
                val dots = ownRect(activity.findViewById(R.id.pageDots))
                assertTrue("side=$side: gear $gearR must sit below the pager",
                    gearR.centerY() > pager.bottom - 1)
                assertTrue("side=$side: gear must be tappable size",
                    gearR.width() >= (48 * activity.resources.displayMetrics.density).toInt() - 2 &&
                        gearR.height() >= (48 * activity.resources.displayMetrics.density).toInt() - 2)
                // Gear rides the dots row and touches the dots' column band,
                // never the mic footprint side (A6c: beside the dots, inside
                // the content column, opposite the floating mic).
                val midY = (gearR.top + gearR.bottom) / 2
                assertTrue("side=$side: gear $gearR not on the dots row band $bar",
                    midY in bar.top..bar.bottom)
                val mic = ownRect(activity.findViewById<View>(R.id.micBtn))
                val gearRight = (gearR.left + gearR.right) / 2
                val micRight = (mic.left + mic.right) / 2
                val dotsMid = (dots.left + dots.right) / 2
                if (side == "right") {
                    assertTrue("side=$side: gear must sit right of the dots ($dots) and mic ($mic)",
                        gearRight > dotsMid && gearRight > micRight)
                } else {
                    assertTrue("side=$side: gear must sit left of the dots ($dots) and mic ($mic)",
                        gearRight < dotsMid && gearRight < micRight)
                }
            } finally {
                activity.finish()
            }
        }
    }
}
