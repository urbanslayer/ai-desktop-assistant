package dev.riko.companion

import android.graphics.Rect
import android.os.Looper
import android.view.View
import android.view.ViewGroup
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

/**
 * A6 page layout on the real device geometry (Echo Show 5: 960x480): with
 * the avatar pane docked on either side, no dashboard tile may overlap the
 * pane or the bottom chip row (KioskLayoutTest's page rules, tile edition).
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class DashboardLayoutTest {

    private fun rectOf(v: View): Rect = Rect().also { v.getGlobalVisibleRect(it) }

    private fun overlapArea(a: Rect, b: Rect): Long {
        val w = minOf(a.right, b.right) - maxOf(a.left, b.left)
        val h = minOf(a.bottom, b.bottom) - maxOf(a.top, b.top)
        return if (w <= 0 || h <= 0) 0L else w.toLong() * h.toLong()
    }

    private fun leafViews(v: View, out: MutableList<View>) {
        if (v is TextView || v is android.widget.ImageView ||
            v is android.widget.Switch || v is android.widget.ImageButton
        ) {
            out += v
        }
        if (v is ViewGroup) for (i in 0 until v.childCount) leafViews(v.getChildAt(i), out)
    }

    private fun assertTilesClearPaneAndChips(side: String) {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = side
        Riko.settings.avatarWidthPct = 30

        val activity = Robolectric.buildActivity(KioskActivity::class.java).setup().get()
        val dm = activity.resources.displayMetrics
        fun layout() {
            val specW = View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY)
            val specH = View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY)
            activity.window.decorView.measure(specW, specH)
            activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
            shadowOf(Looper.getMainLooper()).idle()
        }
        layout()
        val pager = activity.findViewById<ViewPager2>(R.id.pager)
        // default pages: home, dashboard 1, dashboard 2, frame, more
        assertEquals(5, pager.adapter!!.itemCount)

        for (pageIdx in 1..2) {
            pager.setCurrentItem(pageIdx, false)
            layout()
            layout() // a side re-order only settles after the first pass
            val pane = activity.findViewById<View>(R.id.avatarPane)
            val chips = activity.findViewById<View>(R.id.bottomStrip)
            val chipRect = rectOf(chips)
            val paneRect = rectOf(pane)
            val rv = pager.getChildAt(0) as ViewGroup
            assertTrue("page $pageIdx must have an attached view", rv.childCount > 0)
            val page = rv.getChildAt(0)
            val scroll = rectOf(page)
            val pr = rectOf(pager)
            // The scroll viewport itself must sit inside the pager, above the
            // chip row, and never into the avatar pane's column.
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
            leafViews(page, leaves)
            assertTrue("dashboard page $pageIdx renders content", leaves.isNotEmpty())
            for (leaf in leaves) {
                val r = rectOf(leaf)
                if (r.isEmpty) continue
                // Visible content = the tile clipped to the scroll viewport
                // (the ScrollView clips; below-fold tiles scroll into view).
                val vis = Rect(
                    maxOf(r.left, scroll.left),
                    maxOf(r.top, scroll.top),
                    minOf(r.right, scroll.right),
                    minOf(r.bottom, scroll.bottom),
                )
                if (vis.width() <= 0 || vis.height() <= 0) continue
                if (pane.visibility == View.VISIBLE && pane.width > 0) {
                    assertTrue(
                        "side=$side page=$pageIdx: tile ${leaf.javaClass.simpleName} " +
                            "$vis slips into the pane column $paneRect",
                        overlapArea(vis, paneRect) == 0L,
                    )
                }
                assertTrue(
                    "side=$side page=$pageIdx: tile $vis crosses the chip row $chipRect",
                    overlapArea(vis, chipRect) == 0L,
                )
            }
        }
        activity.finish()
    }

    @Test
    fun `tiles clear the pane on the left and the chips`() = assertTilesClearPaneAndChips("left")

    @Test
    fun `tiles clear the pane on the right and the chips`() = assertTilesClearPaneAndChips("right")
}
