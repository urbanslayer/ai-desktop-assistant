package dev.riko.companion.pages.playlists

import android.app.Activity
import android.content.Context
import android.graphics.Bitmap
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.databinding.PagePlaylistsBinding
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.MaPlaylist
import dev.riko.companion.hub.MaResult
import dev.riko.companion.pages.PageHost
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/** MA3 Playlists page behaviour (states, refresh gate, tap → play, covers). */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class PlaylistsPageTest {
    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private class Host(var visible: Boolean = true) : PageHost {
        val chips = mutableListOf<String>()
        override fun openSettingsFromLongPress() {}
        override fun addPersonaListener(listener: (String) -> Unit) {}
        override fun addConnectionListener(listener: (String) -> Unit) {}
        override fun currentConnection() = "online"
        override fun currentPersonaName() = "Riko"
        override fun pageVisible(id: String) = visible
        override fun showChip(text: String) {
            chips += text
        }
    }

    private class Fetcher(
        var list: List<MaPlaylist> = sevenFavourites(),
        var listFail: Throwable? = null,
        var coverFail: Throwable? = null,
    ) : PlaylistsFetcher {
        var listCalls = 0
        val plays = mutableListOf<Pair<String, Boolean>>()
        val coverCalls = mutableListOf<Pair<String, Int>>()
        var ioOnMain = false
        val handed = mutableListOf<Bitmap>()

        override fun playlists(): List<MaPlaylist> {
            if (Looper.myLooper() == Looper.getMainLooper()) ioOnMain = true
            listCalls++
            listFail?.let { throw it }
            return list
        }

        override fun cover(playlist: MaPlaylist, maxPx: Int): Bitmap? {
            // A remote stream read on main is exactly the A4 photo-frame bug.
            if (Looper.myLooper() == Looper.getMainLooper()) ioOnMain = true
            coverCalls += playlist.id to maxPx
            coverFail?.let { throw it }
            return Bitmap.createBitmap(8, 8, Bitmap.Config.RGB_565).also { handed += it }
        }

        override fun play(playlist: MaPlaylist, shuffle: Boolean): MaResult {
            if (Looper.myLooper() == Looper.getMainLooper()) ioOnMain = true
            plays += playlist.id to shuffle
            return MaResult(true, "Playing your playlist “${playlist.name}” on Riko Show" + if (shuffle) ", shuffled" else "")
        }
    }

    companion object {
        fun sevenFavourites() = (1..7).map { MaPlaylist("$it", "library://playlist/$it", "Favourite $it", it != 7) }
    }

    private var activity: Activity? = null
    private var page: PlaylistsPage? = null
    private var shuffleStored = true

    @After
    fun tearDown() {
        page?.stop()
        activity?.finish()
    }

    private fun build(host: Host, fetcher: Fetcher, refreshMs: Long = PlaylistsPage.REFRESH_MS): PlaylistsPage {
        activity = Robolectric.buildActivity(Activity::class.java).setup().visible().get()
        val root = FrameLayout(ctx)
        activity!!.setContentView(root)
        val binding = PagePlaylistsBinding.inflate(android.view.LayoutInflater.from(ctx), root, false)
        val p = PlaylistsPage(
            binding, host, fetcher, { host.visible },
            refreshMs = refreshMs, retryMs = refreshMs, tickMs = 40L,
            layoutSettleMs = 10L,
            shuffleGet = { shuffleStored }, shuffleSet = { shuffleStored = it },
        )
        root.addView(p.binding.root)
        page = p
        return p
    }

    private fun advance(ms: Long) {
        val end = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < end) {
            shadowOf(Looper.getMainLooper()).idleFor(20, TimeUnit.MILLISECONDS)
            Thread.sleep(5)
        }
    }

    private fun cells(): List<View> {
        val grid = page!!.binding.playlistsGrid
        return (0 until grid.childCount).map { grid.getChildAt(it) }
    }

    private fun message() = page!!.binding.playlistsMessage

    @Test
    fun `favourites render as a grid of named cells at least 96 dp`() {
        val f = Fetcher()
        build(Host(), f)
        advance(500)
        assertEquals(View.GONE, message().visibility)
        val cells = cells()
        assertTrue("cells expected, got ${cells.size}", cells.isNotEmpty())
        val names = cells.map { ((it as ViewGroup).getChildAt(1) as TextView).text.toString() }
        assertEquals("Favourite 1", names.first())
        val dp = ctx.resources.displayMetrics.density
        for (c in cells) {
            assertTrue("cell ${c.width}x${c.height} < 96 dp", c.width >= (96 * dp).toInt() && c.height >= (96 * dp).toInt())
            assertEquals("square cells", c.width, c.height)
        }
        assertTrue("covers fetched for bound cells: ${f.coverCalls}", f.coverCalls.isNotEmpty())
        assertFalse("playlist 7 has no image → no fetch", f.coverCalls.any { it.first == "7" })
        assertFalse("no hub I/O on the main thread", f.ioOnMain)
    }

    @Test
    fun `empty, loading and error states read plainly`() {
        val f = Fetcher(list = emptyList())
        build(Host(), f)
        advance(300)
        assertEquals("No favourite playlists in Music Assistant", message().text.toString())

        page!!.stop()
        activity!!.finish()
        build(Host(), Fetcher(listFail = HubException(HubErrorKind.NOT_FOUND, 404, "Not Found")))
        advance(300)
        assertTrue(message().text.toString(), message().text.contains("update the hub"))

        page!!.stop()
        activity!!.finish()
        build(Host(), Fetcher(listFail = HubException(HubErrorKind.NETWORK, 0, "down")))
        advance(300)
        assertEquals("Couldn't load playlists: hub unreachable", message().text.toString())
    }

    @Test
    fun `refreshes on open, then only while visible`() {
        val host = Host(visible = false)
        val f = Fetcher()
        build(host, f, refreshMs = 200L)
        advance(600)
        assertEquals("hidden page must not fetch", 0, f.listCalls)
        host.visible = true
        advance(300)
        assertTrue("opening the page fetches", f.listCalls >= 1)
        advance(600)
        assertTrue("interval refresh while visible: ${f.listCalls}", f.listCalls >= 2)
        host.visible = false
        advance(200)
        val n = f.listCalls
        advance(800)
        assertEquals("hidden again → no more fetches", n, f.listCalls)
        host.visible = true
        advance(300)
        assertTrue("re-opening fetches again", f.listCalls > n)
    }

    @Test
    fun `a tap plays with the remembered shuffle choice and shows the hub line`() {
        val host = Host()
        val f = Fetcher()
        shuffleStored = true
        build(host, f)
        advance(500)
        assertTrue("switch shows the stored value", page!!.binding.playlistsShuffle.isChecked)
        cells()[2].performClick()
        advance(300)
        assertEquals(listOf("3" to true), f.plays)
        assertEquals(listOf("Playing your playlist “Favourite 3” on Riko Show, shuffled"), host.chips)
        assertEquals(host.chips.last(), page!!.binding.playlistsStatus.text.toString())

        page!!.binding.playlistsShuffle.isChecked = false
        assertFalse("switch is persisted", shuffleStored)
        cells()[0].performClick()
        advance(300)
        assertEquals("1" to false, f.plays.last())
        assertFalse(f.ioOnMain)
    }

    @Test
    fun `cover failures are counted and surface as a status`() {
        val f = Fetcher(coverFail = HubException(HubErrorKind.NETWORK, 0, "down"))
        build(Host(), f)
        advance(500)
        assertTrue(f.coverCalls.size >= PlaylistsPage.COVER_FAILS_FOR_STATUS)
        assertTrue(
            page!!.binding.playlistsStatus.text.toString(),
            page!!.binding.playlistsStatus.text.contains("Covers aren't loading"),
        )
        // The grid still works without covers.
        assertTrue(cells().isNotEmpty())
    }

    @Test
    fun `leaving the page recycles every cover bitmap`() {
        val f = Fetcher()
        build(Host(), f)
        advance(500)
        assertTrue(f.handed.isNotEmpty())
        (page!!.binding.root.parent as ViewGroup).removeView(page!!.binding.root)
        advance(100)
        assertTrue("offscreen covers must be recycled", f.handed.all { it.isRecycled })
    }
}
