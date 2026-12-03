package dev.riko.companion.pages.dashboard

import android.app.Activity
import android.content.Context
import android.os.Looper
import android.view.View
import android.widget.FrameLayout
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.TestMainFromLooper
import dev.riko.companion.databinding.PageDashboardBinding
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.MaPlayer
import dev.riko.companion.hub.MaPlayers
import dev.riko.companion.hub.MaResult
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.pages.PageHost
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
import java.util.concurrent.TimeUnit

/**
 * MA3 now-playing tile: the music follows a queue moved to another Music
 * Assistant player (title/artist/"on <player>", hub control), and the
 * output button lists the players with a tick and moves the queue.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class MaOutputTileTest {
    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private class Host : PageHost {
        val chips = mutableListOf<String>()
        override fun openSettingsFromLongPress() {}
        override fun addPersonaListener(listener: (String) -> Unit) {}
        override fun addConnectionListener(listener: (String) -> Unit) {}
        override fun currentConnection() = "online"
        override fun currentPersonaName() = "Riko"
        override fun showChip(text: String) {
            chips += text
        }
    }

    private class Fetcher(
        var players: MaPlayers? = null,
        var playersFail: Throwable? = null,
        var inApp: InAppMedia? = null,
    ) : DashboardFetcher {
        val maControls = mutableListOf<Pair<String, String>>()
        val transfers = mutableListOf<Pair<String, String?>>()
        val pictures = mutableListOf<String>()
        val otherControls = mutableListOf<String>()
        var mainThreadIo = false

        private fun io() {
            if (Looper.myLooper() == Looper.getMainLooper()) mainThreadIo = true
        }

        override fun timers(): List<Timer> = emptyList()
        override fun localMedia(): LocalMedia? = null
        override fun spotifyNow(): SpotifyNow? = null
        override fun inAppMedia(): InAppMedia? = inApp
        override fun inAppArt(): android.graphics.Bitmap? = null
        override fun watchInApp(listener: () -> Unit): () -> Unit = {}
        override fun haTiles(): List<HaTile>? = null
        override fun haAction(entityId: String, action: String): HaTile = throw UnsupportedOperationException()
        override fun controlNowPlaying(button: String, source: NowSource, playing: Boolean) {
            otherControls += "$button/$source"
        }

        override fun fetchPicture(pathOrUrl: String): ByteArray? {
            io()
            pictures += pathOrUrl
            return null
        }

        override fun maPlayers(): MaPlayers? {
            io()
            playersFail?.let { throw it }
            return players
        }

        override fun maOwnName(): String = "Riko Show"

        override fun maControl(entityId: String, action: String): MaResult {
            io()
            maControls += entityId to action
            return MaResult(true, "Done.")
        }

        override fun maTransfer(toEntityId: String, fromEntityId: String?): MaResult {
            io()
            transfers += toEntityId to fromEntityId
            return MaResult(true, "Moved the music to $toEntityId.")
        }
    }

    private val tvPlaying = MaPlayers(
        listOf(
            MaPlayer("media_player.riko_show", "Riko Show", "idle"),
            MaPlayer("media_player.tv", "Living room TV", "playing", "Lion", "May'n", hasArt = true),
            MaPlayer("media_player.kitchen", "Kitchen", "unavailable"),
        ),
        active = "media_player.tv",
    )

    private var activity: Activity? = null
    private var page: DashboardPage? = null

    @Before
    fun setUp() {
        TestMainFromLooper.install()
        dev.riko.companion.Riko.settings.dashboardPages = 2
        dev.riko.companion.Riko.settings.dashboardTilePages = ""
    }

    @After
    fun tearDown() {
        page?.stop()
        activity?.finish()
        TestMainFromLooper.uninstall()
    }

    private fun build(host: Host, fetcher: Fetcher): DashboardPage {
        activity = Robolectric.buildActivity(Activity::class.java).setup().visible().get()
        val root = FrameLayout(ctx)
        activity!!.setContentView(root)
        val binding = PageDashboardBinding.inflate(android.view.LayoutInflater.from(ctx), root, false)
        val p = DashboardPage(binding, 1, host, fetcher, { true }, { 50L })
        root.addView(p.binding.root)
        page = p
        return p
    }

    private fun advance(ms: Long) {
        // Fetches hop to real Dispatchers.IO threads: a single virtual-time
        // idle returns before they post back (green alone, red under full-suite
        // load). Pump in small steps with real sleeps, as DashboardPageTest does;
        // one activity per test, so no pager-attach livelock here.
        val end = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < end) {
            shadowOf(Looper.getMainLooper()).idleFor(20, TimeUnit.MILLISECONDS)
            Thread.sleep(5)
        }
    }

    private fun all(v: View, out: MutableList<View> = mutableListOf()): MutableList<View> {
        out += v
        if (v is android.view.ViewGroup) for (i in 0 until v.childCount) all(v.getChildAt(i), out)
        return out
    }

    private fun texts(v: View) = all(v).filterIsInstance<TextView>().map { it.text.toString() }

    private fun button(cd: String): View =
        all(page!!.binding.root).first { it.contentDescription?.toString() == cd }

    @Test
    fun `tile follows the queue to the TV and controls it through the hub`() {
        val f = Fetcher(players = tvPlaying, inApp = InAppMedia("Lion", "May'n", playing = false))
        build(Host(), f)
        advance(300)
        val t = texts(page!!.binding.root)
        assertTrue("title expected in $t", t.contains("Lion"))
        assertTrue("where-it-plays line expected in $t", t.any { it == "May'n · on Living room TV" })
        assertTrue("art goes through the hub art proxy: ${f.pictures}",
            f.pictures.any { it.startsWith("/api/music-assistant/players/media_player.tv/art") })

        button("Play or pause").performClick()
        advance(200)
        button("Next track").performClick()
        advance(200)
        assertEquals(
            listOf("media_player.tv" to "pause", "media_player.tv" to "next"),
            f.maControls,
        )
        assertTrue("never the Sendspin/Spotify path: ${f.otherControls}", f.otherControls.isEmpty())
        assertTrue("hub calls stay off the main thread", !f.mainThreadIo)
    }

    @Test
    fun `output button lists players with a tick and moves the queue`() {
        val host = Host()
        val f = Fetcher(players = tvPlaying)
        build(host, f)
        advance(300)
        val out = button("Choose where the music plays")
        val dp = ctx.resources.displayMetrics.density
        assertTrue("output button >= 48 dp", out.width >= (48 * dp).toInt() - 1 && out.height >= (48 * dp).toInt() - 1)
        assertTrue("output button stays enabled", out.isEnabled)
        out.performClick()
        advance(200)
        val picker = page!!.outputPicker
        assertNotNull(picker)
        assertTrue(picker!!.isShowing)
        assertEquals(listOf("Riko Show", "Living room TV", "Kitchen"), picker.rows.map { it.player.name })
        assertEquals("tick on the player playing now", listOf("media_player.tv"),
            picker.rows.filter { it.current }.map { it.player.entityId })
        assertTrue("unavailable players can't be picked", !picker.rows.last().view.isEnabled)
        for (r in picker.rows) {
            assertTrue("row >= 48 dp", r.view.minimumHeight >= (48 * dp).toInt())
        }

        picker.rows.first { it.player.name == "Riko Show" }.view.performClick()
        advance(200)
        assertEquals(listOf("media_player.riko_show" to "media_player.tv"), f.transfers)
        assertTrue("popup closes on pick", !picker.isShowing)
        assertEquals(listOf("Moving to Riko Show…", "Moved the music to media_player.riko_show."), host.chips)
        assertTrue(!f.mainThreadIo)
    }

    @Test
    fun `picking the current player does nothing`() {
        val f = Fetcher(players = tvPlaying)
        build(Host(), f)
        advance(300)
        button("Choose where the music plays").performClick()
        advance(200)
        page!!.outputPicker!!.rows.first { it.current }.view.performClick()
        advance(200)
        assertTrue(f.transfers.isEmpty())
    }

    @Test
    fun `in-app music ticks our own player and transfers from it`() {
        val f = Fetcher(
            players = tvPlaying.copy(active = "media_player.riko_show"),
            inApp = InAppMedia("Song", "Artist", playing = true),
        )
        build(Host(), f)
        advance(300)
        assertTrue(texts(page!!.binding.root).contains("Song"))
        button("Choose where the music plays").performClick()
        advance(200)
        val picker = page!!.outputPicker!!
        assertEquals(listOf("media_player.riko_show"), picker.rows.filter { it.current }.map { it.player.entityId })
        picker.rows.first { it.player.entityId == "media_player.tv" }.view.performClick()
        advance(200)
        assertEquals(listOf("media_player.tv" to "media_player.riko_show"), f.transfers)
    }

    @Test
    fun `an older hub says so in the picker and the tile keeps working`() {
        val f = Fetcher(players = null)
        build(Host(), f)
        advance(300)
        assertTrue(texts(page!!.binding.root).contains("Nothing playing"))
        button("Choose where the music plays").performClick()
        advance(200)
        val picker = page!!.outputPicker!!
        assertTrue(picker.rows.isEmpty())
        val popupTexts = texts(picker.popup.contentView)
        assertTrue("hub-too-old line expected in $popupTexts", popupTexts.any { it.contains("update the hub") })
    }

    @Test
    fun `a players failure shows in the picker but never blanks the tile`() {
        val f = Fetcher(
            playersFail = HubException(HubErrorKind.NETWORK, 0, "down"),
            inApp = InAppMedia("Song", "Artist", playing = true),
        )
        build(Host(), f)
        advance(300)
        assertTrue(texts(page!!.binding.root).contains("Song"))
        button("Choose where the music plays").performClick()
        advance(200)
        val popupTexts = texts(page!!.outputPicker!!.popup.contentView)
        assertTrue(popupTexts.toString(), popupTexts.any { it.contains("hub unreachable") })
    }
}
