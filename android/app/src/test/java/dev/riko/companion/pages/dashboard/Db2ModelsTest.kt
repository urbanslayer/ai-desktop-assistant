package dev.riko.companion.pages.dashboard

import dev.riko.companion.hub.Headline
import dev.riko.companion.hub.Headlines
import dev.riko.companion.hub.MaPlayer
import dev.riko.companion.hub.MaPlayers
import dev.riko.companion.music.InAppNowPlaying
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Round DB2 pure logic (docs/DASHBOARD.md "Round DB2"): when the strip may
 * show lyrics (playing only; paused holds 5 min; ended never), when the
 * in-app player counts as ended, the headlines retry interval, and the
 * progress-bar fraction.
 */
class Db2ModelsTest {

    @Test
    fun `lyrics show while playing and a pause holds for five minutes`() {
        val t0 = 1_000_000L
        assertTrue(lyricsAllowed(playing = true, ended = true, idleSinceMs = -1, nowMs = t0))
        assertTrue(lyricsAllowed(false, false, t0, t0 + LYRIC_PAUSE_HOLD_MS - 1))
        assertFalse(lyricsAllowed(false, false, t0, t0 + LYRIC_PAUSE_HOLD_MS))
        // unknown pause time = hold (the page stamps its own first sight)
        assertTrue(lyricsAllowed(false, false, -1, t0))
        // an ended source never holds the line (owner bug: queue finished)
        assertFalse(lyricsAllowed(false, true, t0, t0))
        assertFalse(lyricsAllowed(false, true, -1, t0))
    }

    @Test
    fun `the own MA player idle means the in-app queue ended`() {
        fun players(state: String) = MaPlayers(
            listOf(
                MaPlayer("media_player.riko_show", "Riko Show", state, title = "BONVOYAGE", positionS = 0.0, durationS = 214.0),
                MaPlayer("media_player.tv", "TV", "playing", title = "Other"),
            ),
            active = "media_player.riko_show",
        )
        assertTrue(ownMaPlayerEnded(players("idle"), "Riko Show"))
        assertTrue(ownMaPlayerEnded(players("off"), "riko show")) // name match ignores case/spaces
        assertFalse(ownMaPlayerEnded(players("paused"), "Riko Show"))
        assertFalse(ownMaPlayerEnded(players("playing"), "Riko Show"))
        assertFalse("unavailable is unknown, not ended", ownMaPlayerEnded(players("unavailable"), "Riko Show"))
        assertFalse(ownMaPlayerEnded(null, "Riko Show"))
        assertFalse("not listed", ownMaPlayerEnded(players("idle"), "Kitchen"))
        assertFalse("no own name", ownMaPlayerEnded(players("idle"), ""))
    }

    @Test
    fun `headlines retry after a minute while unconfigured or empty`() {
        assertEquals(60_000L, headlinesIntervalMs(null))
        assertEquals(60_000L, headlinesIntervalMs(Headlines(emptyList(), configured = false, refreshS = 900)))
        assertEquals(60_000L, headlinesIntervalMs(Headlines(emptyList(), configured = true, refreshS = 900)))
        assertEquals(900_000L, headlinesIntervalMs(Headlines(listOf(Headline("S", "T")), true, 900)))
        assertEquals(60_000L, headlinesIntervalMs(Headlines(listOf(Headline("S", "T")), true, 5)))
    }

    @Test
    fun `progress fraction extrapolates while playing clamps and needs a duration`() {
        val c = LyricClock(10_000, 0, playing = true, durationMs = 100_000)
        assertEquals(0.1f, c.fractionAt(0)!!, 1e-4f)
        assertEquals(0.2f, c.fractionAt(10_000)!!, 1e-4f)
        assertEquals(1f, c.fractionAt(500_000)!!, 1e-4f)
        assertEquals(0.1f, c.copy(playing = false).fractionAt(50_000)!!, 1e-4f) // held while paused
        assertNull(LyricClock(10_000, 0, true).fractionAt(0)) // duration unknown → hidden
    }

    @Test
    fun `ma clock carries duration and the pause stamp`() {
        val wall = 5_000_000L
        val p = MaPlayer(
            "media_player.tv", "TV", "paused", title = "Lion",
            positionS = 30.0, positionUpdatedAtMs = wall - 120_000, durationS = 280.0,
        )
        val c = maLyricClock(p, wall, 900_000)!!
        assertEquals(30_000L, c.posMs)
        assertEquals(280_000L, c.durationMs)
        assertEquals(900_000L - 120_000L, c.idleSinceMs)
        val playing = maLyricClock(p.copy(state = "playing"), wall, 900_000)!!
        assertEquals(-1L, playing.idleSinceMs)
        assertEquals(150_000L, playing.posMs)
    }

    @Test
    fun `in-app store stamps when playback stopped`() {
        var now = 1_000L
        val s = InAppNowPlaying { now }
        assertEquals(-1L, s.idleSinceMs)
        s.setConnected(true)
        s.setTrack("A", "X", "")
        s.setPlaying(true)
        assertEquals(-1L, s.idleSinceMs)
        now = 5_000L
        s.setStopped() // MA's pause AND its end of queue both arrive as stopped
        assertEquals(5_000L, s.idleSinceMs)
        now = 9_000L
        s.setPlaying(false) // still not playing: the stamp stays
        assertEquals(5_000L, s.idleSinceMs)
        s.setPlaying(true)
        assertEquals(-1L, s.idleSinceMs)
        now = 12_000L
        s.setDisconnected()
        assertEquals(12_000L, s.idleSinceMs)
    }
}
