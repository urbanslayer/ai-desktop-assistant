package dev.riko.companion

import android.graphics.Bitmap
import android.graphics.Rect
import android.graphics.drawable.BitmapDrawable
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.ImageButton
import android.widget.ImageView
import android.widget.TextView
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.music.InAppNowPlaying
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/**
 * MA2c owner bug: music played through the in-app Music Assistant player
 * while the dashboard's now-playing tile said nothing. Launch the REAL
 * KioskActivity (real HubDashboardFetcher reading the shared
 * [InAppNowPlaying] store; blank hub URL so the hub layer fails, which the
 * in-app source must survive), go to the dashboard page, and check the tile
 * shows the in-app title/artist/art fully visible — at the Show's
 * qualifiers and on a portrait phone, with the avatar pane on both sides.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class InAppNowPlayingTileTest {

    private val art: Bitmap = Bitmap.createBitmap(96, 96, Bitmap.Config.RGB_565)

    @After
    fun tearDown() {
        InAppNowPlaying.shared.clear()
        shadowOf(Looper.getMainLooper()).idle()
    }

    private fun ownRect(v: View): Rect {
        val loc = IntArray(2)
        v.getLocationInWindow(loc)
        return Rect(loc[0], loc[1], loc[0] + v.width, loc[1] + v.height)
    }

    private fun walk(v: View, out: MutableList<View>) {
        out += v
        if (v is ViewGroup) for (i in 0 until v.childCount) walk(v.getChildAt(i), out)
    }

    private fun advance(ms: Long) {
        val end = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < end) {
            shadowOf(Looper.getMainLooper()).idleFor(20, TimeUnit.MILLISECONDS)
            Thread.sleep(5)
        }
    }

    private fun check(side: String) {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = side
        Riko.settings.avatarWidthPct = 30
        Riko.settings.dashboardTilePages = ""
        val store = InAppNowPlaying.shared
        store.clear()
        store.setConnected(true)
        store.setTrack("Lion -May'n Ver.-", "May'n", "")
        store.setPlaying(true)
        store.setArt(art)

        val controller = Robolectric.buildActivity(KioskActivity::class.java).setup().visible()
        val activity = controller.get()
        try {
            val dm = activity.resources.displayMetrics
            fun layout() {
                val w = View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY)
                val h = View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY)
                activity.window.decorView.measure(w, h)
                activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
                shadowOf(Looper.getMainLooper()).idle()
            }
            val pager = activity.findViewById<ViewPager2>(R.id.pager)
            val idx = activity.pagerPages.indexOfFirst { it.id == "dashboard1" }
            assertTrue("dashboard page 1 must exist", idx >= 0)
            pager.setCurrentItem(idx, false)
            layout()
            layout()
            advance(400) // first poll: hub fails (blank URL), in-app wins
            layout()

            val rv = pager.getChildAt(0) as ViewGroup
            val all = mutableListOf<View>()
            walk(rv, all)
            val title = all.filterIsInstance<TextView>().firstOrNull { it.text.toString() == "Lion -May'n Ver.-" }
            assertNotNull("side=$side: in-app title missing; texts=${all.filterIsInstance<TextView>().map { it.text }}", title)
            val artist = all.filterIsInstance<TextView>().first { it.text.toString() == "May'n" }
            val artView = all.filterIsInstance<ImageView>()
                .first { it.scaleType == ImageView.ScaleType.CENTER_CROP && it.drawable is BitmapDrawable }
            assertSame("side=$side: tile must show the in-app bitmap", art, (artView.drawable as BitmapDrawable).bitmap)

            val pagerRect = ownRect(pager)
            for (v in listOf(title!!, artist, artView)) {
                val r = ownRect(v)
                assertTrue("side=$side: ${v.javaClass.simpleName} has no size $r", r.width() > 0 && r.height() > 0)
                if (v is TextView) {
                    assertTrue("side=$side: '${v.text}' only ${r.width()} px wide", r.width() >= (32 * dm.density).toInt())
                }
                assertTrue(
                    "side=$side: ${v.javaClass.simpleName} $r outside the pager $pagerRect",
                    r.left >= pagerRect.left - 1 && r.right <= pagerRect.right + 1 &&
                        r.top >= pagerRect.top - 1 && r.bottom <= pagerRect.bottom + 1,
                )
            }
            // transport buttons enabled, >= 48 dp
            val buttons = all.filterIsInstance<ImageButton>().filter {
                it.contentDescription?.toString() in setOf("Play or pause", "Next track", "Previous track")
            }
            assertEquals("side=$side: three transport buttons", 3, buttons.size)
            val dp = dm.density
            for (b in buttons) {
                assertTrue("side=$side: ${b.contentDescription} disabled", b.isEnabled)
                assertTrue("side=$side: ${b.contentDescription} < 48 dp", b.width >= (48 * dp).toInt() - 1)
            }

            // a track skip lands without a poll (store listener → page)
            store.setTrack("Next Song", "May'n", "")
            advance(60)
            assertTrue(
                "side=$side: skip not shown",
                (pager.getChildAt(0) as ViewGroup).let { g ->
                    val l = mutableListOf<View>(); walk(g, l)
                    l.filterIsInstance<TextView>().any { it.text.toString() == "Next Song" }
                },
            )
        } finally {
            activity.finish()
            store.clear()
        }
    }

    @Test
    fun `show landscape - pane left - tile shows the in-app track`() = check("left")

    @Test
    fun `show landscape - pane right - tile shows the in-app track`() = check("right")

    @Test
    @Config(qualifiers = "w360dp-h640dp-port-xhdpi")
    fun `phone portrait - pane left - tile shows the in-app track`() = check("left")

    @Test
    @Config(qualifiers = "w360dp-h640dp-port-xhdpi")
    fun `phone portrait - pane right - tile shows the in-app track`() = check("right")
}
