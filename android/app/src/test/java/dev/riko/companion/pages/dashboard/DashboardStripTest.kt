package dev.riko.companion.pages.dashboard

import android.app.Activity
import android.content.Context
import android.os.Looper
import android.os.SystemClock
import android.view.View
import android.view.ViewTreeObserver
import android.widget.FrameLayout
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.databinding.PageDashboardBinding
import dev.riko.companion.hub.Headline
import dev.riko.companion.hub.Headlines
import dev.riko.companion.hub.LyricLine
import dev.riko.companion.hub.Lyrics
import dev.riko.companion.hub.MaPlayer
import dev.riko.companion.hub.MaPlayers
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.pages.PageHost
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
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
 * Round DB1 (docs/DASHBOARD.md): the info strip's behaviour on a real
 * DashboardPage — timer chips (ringing highlight, tap = stop), lyrics timed
 * to the playback position (in-app and remote MA player; paused holds),
 * the headlines ticker (translationX marquee, fetched at most per the hub's
 * refresh interval, stopped while hidden), the empty wording, and the
 * no-relayout rule for an animating strip.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class DashboardStripTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private class FakeHost(var visible: Boolean = true) : PageHost {
        val chips = mutableListOf<String>()
        override fun openSettingsFromLongPress() {}
        override fun addPersonaListener(listener: (String) -> Unit) {}
        override fun addConnectionListener(listener: (String) -> Unit) {}
        override fun currentConnection() = "online"
        override fun currentPersonaName() = "Riko"
        override fun dashboardVisible(page: Int) = visible
        override fun showChip(text: String) {
            chips += text
        }
    }

    private class Fake : DashboardFetcher {
        val calls = mutableListOf<String>()
        var timers: List<Timer> = emptyList()
        var headlines: Headlines? = null
        var lyrics: Lyrics? = null
        var inApp: InAppMedia? = null
        var clock: LyricClock? = null
        var ma: MaPlayers? = null
        val cancelled = mutableListOf<Int>()
        val lyricQueries = mutableListOf<String>()
        val inAppListeners = mutableListOf<() -> Unit>()
        val progressListeners = mutableListOf<() -> Unit>()

        override fun timers(): List<Timer> {
            calls += "timers"
            return timers
        }

        override fun localMedia(): LocalMedia? = null
        override fun spotifyNow(): SpotifyNow? = null
        override fun inAppMedia(): InAppMedia? = inApp
        override fun inAppArt(): android.graphics.Bitmap? = null
        override fun watchInApp(listener: () -> Unit): () -> Unit {
            inAppListeners += listener
            return { inAppListeners -= listener }
        }

        override fun haTiles(): List<HaTile>? = null
        override fun haAction(entityId: String, action: String): HaTile = throw UnsupportedOperationException()
        override fun controlNowPlaying(button: String, source: NowSource, playing: Boolean) {}
        override fun fetchPicture(pathOrUrl: String): ByteArray? = null
        override fun maPlayers(): MaPlayers? {
            calls += "ma"
            return ma
        }

        override fun maOwnName(): String = "Riko Show"

        override fun headlines(): Headlines? {
            calls += "headlines"
            return headlines
        }

        override fun lyrics(title: String, artist: String, album: String, durationS: Double): Lyrics? {
            calls += "lyrics"
            lyricQueries += "$title|$artist|$durationS"
            return lyrics
        }

        override fun cancelTimer(id: Int) {
            cancelled += id
            timers = timers.filter { it.id != id }
        }

        override fun inAppLyricClock(): LyricClock? = clock
        override fun watchInAppProgress(listener: () -> Unit): () -> Unit {
            progressListeners += listener
            return { progressListeners -= listener }
        }

        fun changeInApp(media: InAppMedia?, newClock: LyricClock?) {
            inApp = media
            clock = newClock
            inAppListeners.toList().forEach { it() }
        }
    }

    private var activity: Activity? = null
    private var page: DashboardPage? = null

    @Before
    fun setUp() {
        dev.riko.companion.Riko.settings.dashboardPages = 2
        dev.riko.companion.Riko.settings.dashboardTilePages = ""
        StripDebug.force = null
    }

    @After
    fun tearDown() {
        page?.stop()
        activity?.finish()
        dev.riko.companion.Riko.settings.dashboardTilePages = ""
        StripDebug.force = null
    }

    private fun build(host: FakeHost, fetcher: Fake, pollMs: Long = 50L): DashboardPage {
        activity = Robolectric.buildActivity(Activity::class.java).setup().visible().get()
        val root = FrameLayout(ctx)
        activity!!.setContentView(root)
        val binding = PageDashboardBinding.inflate(android.view.LayoutInflater.from(ctx), root, false)
        val p = DashboardPage(binding, 1, host, fetcher, { host.visible }, { pollMs })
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

    /** Pure looper time (no real sleeping) — for lyric timing. */
    private fun idle(ms: Long) {
        var left = ms
        while (left > 0) {
            val step = minOf(20L, left)
            shadowOf(Looper.getMainLooper()).idleFor(step, TimeUnit.MILLISECONDS)
            left -= step
        }
    }

    private fun strip(p: DashboardPage) = p.strip!!

    private fun chipViews(p: DashboardPage): List<TextView> =
        (0 until strip(p).chips.childCount).map { strip(p).chips.getChildAt(it) as TextView }

    // ── timers chips ────────────────────────────────────────

    @Test
    fun `a ringing chip is highlighted and a tap stops that timer`() {
        val now = System.currentTimeMillis()
        val f = Fake().apply {
            timers = listOf(
                Timer(1, "Pasta", "", now + 252_000, "pending"),
                Timer(2, "Tea", "", now - 1_000, "firing"),
                Timer(3, "Old", "", now - 9_000, "fired"),
            )
        }
        val p = build(FakeHost(), f)
        advance(200)
        val chips = chipViews(p)
        assertEquals(chips.map { it.text.toString() }.toString(), 2, chips.size)
        assertTrue(chips[0].text.toString(), Regex("Pasta 4:1\\d").matches(chips[0].text))
        assertEquals("Tea now", chips[1].text.toString())
        val ringBg = shadowOf(chips[1].background).createdFromResId
        assertEquals(dev.riko.companion.R.drawable.bg_chip_ring, ringBg)
        assertEquals(dev.riko.companion.R.drawable.bg_chip, shadowOf(chips[0].background).createdFromResId)
        // ≥ 48 dp touch target
        val min = (48 * ctx.resources.displayMetrics.density).toInt()
        assertTrue(chips.all { it.height >= min && it.width >= min })
        chips[1].performClick()
        advance(200)
        assertEquals(listOf(2), f.cancelled)
        assertEquals(listOf("Pasta"), chipViews(p).map { it.text.toString().substringBefore(' ') })
    }

    @Test
    fun `more than three timers show two chips and a plus chip`() {
        val now = System.currentTimeMillis()
        val f = Fake().apply { timers = (1..5).map { Timer(it, "t$it", "", now + it * 60_000L, "pending") } }
        val p = build(FakeHost(), f)
        advance(200)
        val texts = chipViews(p).map { it.text.toString() }
        assertEquals(3, texts.size)
        assertEquals("+3", texts[2])
    }

    // ── empty / headlines ───────────────────────────────────

    @Test
    fun `nothing to show says no timers with a feeds hint when none are configured`() {
        val f = Fake().apply { headlines = Headlines(emptyList(), configured = false) }
        val p = build(FakeHost(), f)
        advance(200)
        assertEquals(StripMode.EMPTY, strip(p).mode)
        assertEquals("No timers · add news feeds on the hub page", strip(p).empty.text.toString())
        // an older hub (no route) → plain wording
        val f2 = Fake()
        page?.stop(); activity?.finish()
        val p2 = build(FakeHost(), f2)
        advance(200)
        assertEquals("No timers", strip(p2).empty.text.toString())
    }

    @Test
    fun `headlines run a stepped marquee that stops while hidden`() {
        val host = FakeHost()
        val f = Fake().apply {
            headlines = Headlines(listOf(Headline("Example News", "First story"), Headline("Atom", "Second")), true, 900)
        }
        val p = build(host, f)
        advance(300)
        val s = strip(p)
        assertEquals(StripMode.HEADLINES, s.mode)
        assertEquals("Example News · First story     Atom · Second", s.ticker.text.toString())
        assertEquals(View.VISIBLE, s.ticker.visibility)
        assertNotNull("marquee must run while visible", s.marquee)
        // ONE animator stepping the ticker's translationX: lane right edge →
        // past its own width to the left, endless (Robolectric caps INFINITE
        // repeats and ends animators early, so the device check measures
        // the real loop; here the wiring is asserted).
        val m = s.marquee!!
        assertTrue(m.isStarted || m.isRunning || s.ticker.offsetX != 0f)
        // a draw-time offset, never translationX (which notifies a11y)
        assertEquals(0f, s.ticker.translationX)
        // the ticker is measured at its FULL text width inside the lane
        assertTrue(s.ticker.width > 0)
        assertEquals(s.lane.width.toFloat() to -s.ticker.width.toFloat(), s.marqueeRange)
        // hidden: animator cancelled, nothing fetched
        host.visible = false
        advance(700)
        assertNull("no marquee while hidden", s.marquee)
        f.calls.clear()
        advance(400)
        assertEquals(emptyList<String>(), f.calls)
        host.visible = true
        advance(300)
        assertNotNull(s.marquee)
        // detach stops it too
        (p.binding.root.parent as android.view.ViewGroup).removeView(p.binding.root)
        shadowOf(Looper.getMainLooper()).idle()
        assertNull(s.marquee)
    }

    @Test
    fun `headlines are fetched at most once per hub refresh interval`() {
        val f = Fake().apply { headlines = Headlines(listOf(Headline("S", "T")), true, 900) }
        build(FakeHost(), f, pollMs = 50L)
        advance(800)
        assertTrue("timers polled often: ${f.calls}", f.calls.count { it == "timers" } >= 3)
        assertEquals(1, f.calls.count { it == "headlines" })
    }

    @Test
    fun `debug override forces the lane empty or onto headlines`() {
        val f = Fake().apply { timers = listOf(Timer(1, "x", "", System.currentTimeMillis() + 60_000, "pending")) }
        val p = build(FakeHost(), f)
        StripDebug.force = StripDebug.HEADLINES
        advance(1200)
        assertEquals(StripMode.HEADLINES, strip(p).mode)
        StripDebug.force = StripDebug.EMPTY
        advance(1200)
        assertEquals(StripMode.EMPTY, strip(p).mode)
        assertEquals(0, strip(p).chips.childCount)
    }

    // ── lyrics ──────────────────────────────────────────────

    private val lines = listOf(
        LyricLine(0, "zero"), LyricLine(1_000, "one"), LyricLine(2_000, "two"),
        LyricLine(3_000, "three"), LyricLine(60_000, "late"),
    )

    @Test
    fun `in-app lyrics swap at their timestamps and hold while paused`() {
        val f = Fake().apply {
            inApp = InAppMedia("FUBUKI", "Shiena Nishizawa", "", playing = false)
            clock = LyricClock(500, SystemClock.elapsedRealtime(), playing = false)
            lyrics = Lyrics(true, false, lines)
            headlines = Headlines(listOf(Headline("S", "T")), true)
        }
        val p = build(FakeHost(), f)
        advance(300) // the first poll + lyrics fetch land (paused at 0.5 s)
        val s = strip(p)
        assertEquals("lyrics beat headlines", StripMode.LYRICS, s.mode)
        assertEquals(listOf("FUBUKI|Shiena Nishizawa|0.0"), f.lyricQueries)
        assertEquals("zero", s.lyricNow.text.toString())
        assertEquals("one", s.lyricNext.text.toString())
        // play from 0.5 s: swaps follow the looper clock exactly
        f.changeInApp(f.inApp!!.copy(playing = true), LyricClock(500, SystemClock.elapsedRealtime(), playing = true))
        idle(400) // 0.9 s
        assertEquals("zero", s.lyricNow.text.toString())
        idle(200) // 1.1 s
        assertEquals("one", s.lyricNow.text.toString())
        assertEquals("two", s.lyricNext.text.toString())
        idle(1_000) // 2.1 s
        assertEquals("two", s.lyricNow.text.toString())
        // pause: the line holds, nothing is scheduled
        f.changeInApp(f.inApp!!.copy(playing = false), LyricClock(2_100, SystemClock.elapsedRealtime(), playing = false))
        val swaps = s.lyricSwaps
        idle(3_000)
        assertEquals("two", s.lyricNow.text.toString())
        assertEquals(swaps, s.lyricSwaps)
        // a seek (new position anchor via the progress listener) re-syncs at once
        f.inApp = f.inApp!!.copy(playing = true)
        f.inAppListeners.toList().forEach { it() }
        f.clock = LyricClock(3_100, SystemClock.elapsedRealtime(), playing = true)
        f.progressListeners.toList().forEach { it() }
        idle(20)
        assertEquals("three", s.lyricNow.text.toString())
        // same track → no second lyrics query
        assertEquals(1, f.lyricQueries.size)
    }

    @Test
    fun `a track change fetches new lyrics and instrumental falls through to headlines`() {
        val f = Fake().apply {
            inApp = InAppMedia("A", "X", "", playing = true)
            clock = LyricClock(0, SystemClock.elapsedRealtime(), true)
            lyrics = Lyrics(true, false, lines)
            headlines = Headlines(listOf(Headline("S", "T")), true)
        }
        val p = build(FakeHost(), f)
        advance(200)
        assertEquals(StripMode.LYRICS, strip(p).mode)
        f.lyrics = Lyrics(false, true, emptyList())
        f.changeInApp(InAppMedia("B", "Y", "", playing = true), LyricClock(0, SystemClock.elapsedRealtime(), true))
        advance(200)
        assertEquals(2, f.lyricQueries.size)
        assertEquals(StripMode.HEADLINES, strip(p).mode)
        // nothing playing at all → headlines too
        f.changeInApp(null, null)
        advance(200)
        assertEquals(StripMode.HEADLINES, strip(p).mode)
    }

    @Test
    fun `a remote MA player's lyrics use the players route position`() {
        val wall = System.currentTimeMillis()
        val f = Fake().apply {
            ma = MaPlayers(
                listOf(
                    MaPlayer(
                        "media_player.tv", "TV", "paused", title = "Lion", artist = "May'n",
                        positionS = 2.2, positionUpdatedAtMs = wall - 500, durationS = 280.0,
                    ),
                ),
                active = "media_player.tv",
            )
            lyrics = Lyrics(true, false, lines)
        }
        val p = build(FakeHost(), f)
        advance(200)
        val s = strip(p)
        assertEquals(StripMode.LYRICS, s.mode)
        assertEquals(listOf("Lion|May'n|280.0"), f.lyricQueries)
        // paused at 2.2 s → "two" (extrapolation while playing: models test)
        assertEquals("two", s.lyricNow.text.toString())
    }

    // ── cost: no relayout from an animating / swapping strip ──

    @Test
    fun `an animating strip and lyric swaps never relayout the page`() {
        val f = Fake().apply {
            headlines = Headlines((1..8).map { Headline("Example News", "Headline number $it") }, true)
        }
        // A slow poll so the page loop itself stays quiet in the window.
        val p = build(FakeHost(), f, pollMs = 60_000L)
        advance(400)
        val s = strip(p)
        assertNotNull(s.marquee)
        var layouts = 0
        val counter = ViewTreeObserver.OnGlobalLayoutListener { layouts++ }
        p.binding.root.viewTreeObserver.addOnGlobalLayoutListener(counter)
        // ~180 frames of exactly what the marquee does per frame (Robolectric
        // ends real animators early, so the frames are driven here).
        s.marquee?.cancel()
        var x = s.lane.width.toFloat()
        repeat(180) {
            x -= 4f
            s.ticker.offsetX = x
            idle(16)
        }
        val marqueeLayouts = layouts
        assertTrue("marquee re-laid the page $marqueeLayouts times", marqueeLayouts <= 1)
        assertTrue(!p.binding.root.isLayoutRequested)

        // lyrics swapping every 250 ms (the in-app player starts a track)
        f.lyrics = Lyrics(true, false, (0 until 40).map { LyricLine(it * 250L, "line $it") })
        f.changeInApp(InAppMedia("Song", "Artist", "", playing = true), LyricClock(0, SystemClock.elapsedRealtime(), true))
        advance(300) // lyrics fetch lands; the one ticker → lyrics switch may lay out
        assertEquals(StripMode.LYRICS, s.mode)
        f.clock = LyricClock(0, SystemClock.elapsedRealtime(), true)
        f.progressListeners.toList().forEach { it() }
        idle(50)
        layouts = 0
        val swaps0 = s.lyricSwaps
        idle(3_000)
        assertTrue("lyrics must swap: ${s.lyricSwaps - swaps0}", s.lyricSwaps - swaps0 >= 10)
        assertTrue("lyric swaps re-laid the page $layouts times", layouts <= 1)

        // the counter is live: a real requestLayout IS counted
        layouts = 0
        p.binding.root.requestLayout()
        idle(100)
        assertTrue("sanity: a requested layout must be seen", layouts >= 1)
        p.binding.root.viewTreeObserver.removeOnGlobalLayoutListener(counter)
    }
}
