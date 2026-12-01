package dev.riko.companion.music

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * MEM1: idle music-app eviction rules (owner incident 2026-12-01 12:55Z —
 * TIDAL idle all afternoon with PlaybackState NONE still ate the swap that
 * killed Riko). Pure logic, fake clock, no Android.
 */
class IdlePlayerReaperTest {

    private var now = 1_000_000L
    private val clock: () -> Long = { now }
    private val logs = ArrayList<String>()
    private fun reaper(idleMin: Long = 10) =
        IdlePlayerReaper(idleMs = idleMin * 60_000L, nowMs = clock, log = logs::add)

    private fun advance(min: Long) { now += min * 60_000L }

    @Test
    fun `idle player is reaped after 10 minutes in front`() {
        val r = reaper()
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(9)
        assertTrue(r.reap(rikoInFront = true).isEmpty())
        advance(2)
        assertEquals(listOf("com.aspiro.tidal"), r.reap(rikoInFront = true))
        assertEquals(
            "log line format from the task: [mem] stopped idle <pkg> (idle Xm)",
            listOf("stopped idle com.aspiro.tidal (idle 11m)"), logs,
        )
    }

    @Test
    fun `never reaps while Riko is not in front`() {
        val r = reaper()
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(60)
        assertTrue(r.reap(rikoInFront = false).isEmpty())
    }

    @Test
    fun `memory trim reaps immediately without the wait`() {
        val r = reaper()
        r.observe(mapOf("com.aspiro.tidal" to false, "com.spotify.music" to false))
        // force=true: the onTrimMemory(RUNNING_LOW) path
        assertEquals(
            listOf("com.aspiro.tidal", "com.spotify.music"),
            r.reap(rikoInFront = true, force = true),
        )
    }

    @Test
    fun `playing player is never reaped and the timer resets`() {
        val r = reaper()
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(9)
        r.observe(mapOf("com.aspiro.tidal" to true)) // user resumed it
        r.observe(mapOf("com.aspiro.tidal" to false)) // next watchdog tick: idle again
        advance(9)
        assertTrue("still inside 10 min since the PLAYING sighting", r.reap(true).isEmpty())
        advance(2)
        assertEquals(listOf("com.aspiro.tidal"), r.reap(rikoInFront = true))
    }

    @Test
    fun `kill-time recheck spares a player that just started`() {
        val r = reaper()
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(11)
        // session cache said idle but the fresh query says playing: spared
        assertTrue(r.reap(rikoInFront = true, isPlayingNow = { true }).isEmpty())
        // spared = timer reset; the app must be seen idle again for a full
        // 10 minutes before it is a candidate once more
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(9)
        assertTrue(r.reap(rikoInFront = true).isEmpty())
        advance(2)
        assertEquals(listOf("com.aspiro.tidal"), r.reap(rikoInFront = true))
    }

    @Test
    fun `each idle package is killed once until it plays again`() {
        val r = reaper()
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(11)
        assertEquals(listOf("com.aspiro.tidal"), r.reap(rikoInFront = true))
        advance(11)
        assertTrue("no kill spam every tick", r.reap(rikoInFront = true).isEmpty())
        // the app comes back (notification restarts its service) and idles again
        r.observe(mapOf("com.aspiro.tidal" to true))
        r.observe(mapOf("com.aspiro.tidal" to false))
        advance(11)
        assertEquals(listOf("com.aspiro.tidal"), r.reap(rikoInFront = true))
    }

    @Test
    fun `riko's own session is never a candidate`() {
        val r = reaper()
        r.observe(mapOf("dev.riko.companion" to false), selfPackage = "dev.riko.companion")
        advance(60)
        assertTrue(r.reap(rikoInFront = true).isEmpty())
    }
}
