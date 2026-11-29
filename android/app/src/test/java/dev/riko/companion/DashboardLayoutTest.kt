package dev.riko.companion

import android.graphics.Rect
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.ImageButton
import android.widget.Switch
import android.widget.TextView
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
 * A6b device-review layout suite (Echo Show 5: 960x480, avatar pane docked
 * on either side): every dashboard tile must be FULLY visible inside the
 * page — nothing clipped, nothing under the avatar pane, the mic button or
 * the gear — the grid must FILL the page height (no empty bottom band), the
 * page must need NO scrolling, and every control must be a >= 48 dp target.
 * Plus the same no-clip/no-overlap rules on a 1280x800 tablet (LineageOS /
 * FireOS targets), where the grid just scales up.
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

    private fun assertGridFillsScreenNoScroll(side: String) {
        val (controller, layout) = launch(side)
        val activity = controller.get()
        try {
            val pager = activity.findViewById<ViewPager2>(R.id.pager)
            assertEquals(5, pager.adapter!!.itemCount)
            val pane = activity.findViewById<View>(R.id.avatarPane)
            val mic = activity.findViewById<View>(R.id.micBtn)
            val gear = activity.findViewById<View>(R.id.gearBtn)
            val dp = activity.resources.displayMetrics.density

            for (pageIdx in 0..4) {
                pager.setCurrentItem(pageIdx, false)
                layout()
                layout() // a side re-order only settles after the first pass
                val rv = pager.getChildAt(0) as ViewGroup
                assertTrue("page $pageIdx must have an attached view", rv.childCount > 0)
                val page = rv.getChildAt(0)
                val scroll = rectOf(page)
                val pr = rectOf(pager)
                val chipRect = rectOf(activity.findViewById(R.id.bottomStrip))
                val paneRect = rectOf(pane)

                // The page lives inside the pager, never under the mic strip
                // or into the avatar pane's column.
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
                    // 3) Never over the mic button or the gear.
                    assertTrue(
                        "side=$side page=$pageIdx: $own overlaps the mic ${rectOf(mic)}",
                        overlapArea(own, rectOf(mic)) == 0L,
                    )
                    assertTrue(
                        "side=$side page=$pageIdx: $own overlaps the gear ${rectOf(gear)}",
                        overlapArea(own, rectOf(gear)) == 0L,
                    )
                    if (pane.visibility == View.VISIBLE && pane.width > 0) {
                        assertTrue(
                            "side=$side page=$pageIdx: $own slips into the pane column $paneRect",
                            overlapArea(own, paneRect) == 0L,
                        )
                    }
                    // 4) Touch targets: every clickable page control >= 48 dp.
                    if ((leaf is ImageButton || leaf is Switch || leaf.isClickable) &&
                        pageIdx in 1..2
                    ) {
                        val min = (48 * dp).toInt()
                        assertTrue(
                            "side=$side page=$pageIdx: control ${leaf.javaClass.simpleName} " +
                                "${leaf.width}x${leaf.height} < ${min}px",
                            leaf.width >= min && leaf.height >= min,
                        )
                    }
                }

                if (pageIdx !in 1..2) continue // dashboard pages get the grid rules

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
    fun `grid scales up sensibly on a 1280x800 tablet`() = assertGridFillsScreenNoScroll("left")

    @Test
    fun `gear sits outside the pager so it overlaps no tile`() {
        val (controller, layout) = launch("left")
        val activity = controller.get()
        try {
            layout()
            val gear = rectOf(activity.findViewById<View>(R.id.gearBtn))
            val pager = rectOf(activity.findViewById<View>(R.id.pager))
            assertTrue("gear $gear must not overlap the pager $pager", overlapArea(gear, pager) == 0L)
            assertTrue("gear must be tappable size", gear.width() >= 48 && gear.height() >= 48)
        } finally {
            activity.finish()
        }
    }
}
