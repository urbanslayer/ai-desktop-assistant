package dev.riko.companion.pages.dashboard

import dev.riko.companion.hub.Headline
import dev.riko.companion.hub.Headlines
import dev.riko.companion.hub.LyricLine
import dev.riko.companion.hub.Lyrics
import dev.riko.companion.hub.MaPlayer
import dev.riko.companion.hub.Timer
import dev.riko.companion.music.InAppNowPlaying
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Round DB1 pure strip logic (docs/DASHBOARD.md): chips, lane priority,
 *  lyric timing, ticker text, wire parsing and the position anchors. */
class StripModelsTest {

    @Test
    fun `chip text is label plus m ss and ringing reads now`() {
        val t = Timer(1, "Pasta", "", 252_400, "pending")
        assertEquals("Pasta 4:13", chipText(t, 0))
        assertEquals("Pasta 0:01", chipText(t, 252_000))
        assertEquals("Pasta now", chipText(t, 260_000))
        assertEquals("Tea now", chipText(Timer(2, "Tea", "", 999_999, "firing"), 0))
        assertEquals("Long 1h 05m", chipText(Timer(3, "Long", "", 3_900_000, "pending"), 0))
        assertEquals("A very long l… 1:00", chipText(Timer(4, "A very long label indeed", "", 60_000, "pending"), 0))
        assertEquals("?", chipRemaining(0, 0))
    }

    @Test
    fun `lane priority is lyrics then headlines then empty`() {
        assertEquals(StripMode.LYRICS, stripMode(true, 5))
        assertEquals(StripMode.HEADLINES, stripMode(false, 5))
        assertEquals(StripMode.EMPTY, stripMode(false, 0))
    }

    @Test
    fun `lyric index and time to the next line`() {
        val l = listOf(LyricLine(1_000, "a"), LyricLine(3_500, "b"), LyricLine(7_000, "c"))
        assertEquals(-1, lyricIndexAt(l, 999))
        assertEquals(0, lyricIndexAt(l, 1_000))
        assertEquals(1, lyricIndexAt(l, 6_999))
        assertEquals(2, lyricIndexAt(l, 99_000))
        assertEquals(-1, lyricIndexAt(emptyList(), 5))
        assertEquals(1_000L, msUntilNextLine(l, -1, 0))
        assertEquals(500L, msUntilNextLine(l, 1, 6_500))
        assertNull(msUntilNextLine(l, 2, 8_000))
    }

    @Test
    fun `ticker text joins sources and caps its length`() {
        val items = listOf(Headline("Example News", "One"), Headline("", "Two"))
        assertEquals("Example News · One     Two", tickerText(items))
        val many = (1..500).map { Headline("S", "headline $it") }
        assertTrue(tickerText(many).length <= 3000)
        assertEquals("", tickerText(emptyList()))
    }

    @Test
    fun `lyric clocks extrapolate only while playing`() {
        val c = LyricClock(1_000, 50_000, playing = true)
        assertEquals(3_000, c.positionAt(52_000))
        assertEquals(1_000, c.copy(playing = false).positionAt(99_000))
        val p = MaPlayer("media_player.tv", "TV", "playing", positionS = 10.0, positionUpdatedAtMs = 1_000_000)
        val mc = maLyricClock(p, wallNowMs = 1_002_500, elapsedNowMs = 7)!!
        assertEquals(12_500, mc.positionAt(7))
        assertEquals(13_500, mc.positionAt(1_007))
        val paused = maLyricClock(p.copy(state = "paused"), 1_009_000, 7)!!
        assertEquals(10_000, paused.positionAt(99_999))
        assertNull(maLyricClock(p.copy(positionS = null), 0, 0))
    }

    @Test
    fun `in-app progress anchors extrapolate and clamp to the duration`() {
        var now = 1_000L
        val store = InAppNowPlaying { now }
        var fired = 0
        store.addProgressListener { fired++ }
        store.setProgress(5_000, 6_000)
        assertEquals(1, fired)
        val p = store.progress!!
        now = 1_500
        assertEquals(5_500, p.positionAt(now, playing = true))
        assertEquals(5_000, p.positionAt(now, playing = false))
        assertEquals(6_000, p.positionAt(99_000, playing = true))
        // progress never fires the tile's snapshot listeners
        var tile = 0
        store.addListener { tile++ }
        store.setProgress(1, 2)
        assertEquals(0, tile)
        store.clear()
        assertNull(store.progress)
    }

    @Test
    fun `wire shapes parse`() {
        val h = Headlines.from(
            JSONObject(
                """{"items":[{"source":"Example News","title":"First"},{"source":"x","title":" "}],
                   "updated":"2026-12-03T10:00:00Z","configured":true,"refresh_s":600}""",
            ),
        )
        assertEquals(listOf(Headline("Example News", "First")), h.items)
        assertTrue(h.configured)
        assertEquals(600, h.refreshS)
        val ly = Lyrics.from(
            JSONObject(
                """{"found":true,"instrumental":false,"source":"lrclib",
                   "synced":[{"t_ms":3500,"line":"b"},{"t_ms":1000,"line":"a"}]}""",
            ),
        )
        assertTrue(ly.usable)
        assertEquals(listOf(LyricLine(1_000, "a"), LyricLine(3_500, "b")), ly.synced)
        assertFalse(Lyrics.from(JSONObject("""{"found":false,"instrumental":true,"synced":[]}""")).usable)
        val p = MaPlayer.from(
            JSONObject(
                """{"entity_id":"media_player.tv","name":"TV","state":"playing","position_s":61.5,
                   "position_updated_at":"2026-12-03T10:00:00.123456+00:00","duration_s":280}""",
            ),
        )
        assertEquals(61.5, p.positionS!!, 0.0)
        assertEquals(java.time.Instant.parse("2026-12-03T10:00:00.123Z").toEpochMilli(), p.positionUpdatedAtMs)
        assertEquals(280.0, p.durationS!!, 0.0)
        val old = MaPlayer.from(JSONObject("""{"entity_id":"media_player.tv","state":"idle","position_s":null}"""))
        assertNull(old.positionS)
        assertEquals(0L, old.positionUpdatedAtMs)
    }
}
