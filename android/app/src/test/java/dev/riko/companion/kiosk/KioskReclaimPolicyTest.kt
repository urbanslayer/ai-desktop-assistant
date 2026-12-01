package dev.riko.companion.kiosk

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * MEM1: reclaim-the-screen rules (after the 12:55Z kill the Show showed
 * TIDAL's portrait UI with PlaybackState NONE; and a player that was
 * resumed without a hand-off must lose the screen 30 s after its audio
 * stops). Pure logic, fake clock.
 */
class KioskReclaimPolicyTest {

    private var now = 0L
    private val clock: () -> Long = { now }
    private fun policy() = KioskReclaimPolicy(
        idleMs = 30_000L, handoffGraceMs = 45_000L, attemptCooldownMs = 60_000L, nowMs = clock,
    )

    @Test
    fun `no session ever seen - nothing to reclaim from`() {
        val p = policy()
        assertFalse(p.decide(kioskFront = false))
    }

    @Test
    fun `player stranded with the screen and never played - reclaim after 30s`() {
        val p = policy()
        now = 1_000L
        p.onSessions(mapOf("com.aspiro.tidal" to false))
        now += 29_000
        assertFalse(p.decide(kioskFront = true)) // Riko is in front: nothing to do
        now += 1_000
        assertTrue(p.decide(kioskFront = false))
    }

    @Test
    fun `playing player waits 30s of silence`() {
        val p = policy()
        now += 10_000
        p.onSessions(mapOf("com.aspiro.tidal" to true)) // last PLAYING sighting
        p.onSessions(mapOf("com.aspiro.tidal" to false)) // stopped right after
        now += 29_000
        assertFalse(p.decide(kioskFront = false))
        now += 1_500
        assertTrue(p.decide(kioskFront = false))
    }

    @Test
    fun `recent hand-off grace - TIDAL's UI coming up is not a stranding`() {
        val p = policy()
        p.noteHandoff()
        p.onSessions(mapOf("com.aspiro.tidal" to false))
        now += 40_000
        assertFalse("inside the 45 s hand-off grace", p.decide(kioskFront = false))
        now += 10_000
        assertTrue(p.decide(kioskFront = false))
    }

    @Test
    fun `attempts are rate limited to once per cooldown`() {
        val p = policy()
        p.onSessions(mapOf("com.aspiro.tidal" to false))
        now += 31_000
        assertTrue(p.decide(kioskFront = false))
        assertFalse(p.decide(kioskFront = false))
        now += 61_000
        assertTrue(p.decide(kioskFront = false))
    }

    @Test
    fun `while anything plays no reclaim`() {
        val p = policy()
        p.onSessions(mapOf("com.aspiro.tidal" to false))
        for (i in (0..10)) {
            now += 5_000
            p.onSessions(mapOf("com.spotify.music" to (i % 2 == 0)))
            assertFalse("a playing session somewhere pins the kiosk back", p.decide(kioskFront = false))
        }
    }
}
