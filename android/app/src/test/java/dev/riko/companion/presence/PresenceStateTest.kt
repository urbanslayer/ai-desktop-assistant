package dev.riko.companion.presence

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A5 transition table (docs/ANDROID.md "Presence"): present → away → photo
 * frame; night → black overlay; wake + greet once past the cooldown; night
 * arrivals wake without greeting; speech/touch keep-awake; camera off keeps
 * the dashboard; shutter/coverage is announced, never silently ignored.
 */
class PresenceStateTest {

    private var now = 1_000_000L
    private val clock = { now }
    private fun advance(ms: Long) { now += ms }

    private fun state(lastGreeting: Long = 0L) = PresenceState(clock, lastGreeting).apply {
        awayMs = 5_000
        greetCooldownMs = 60_000
    }

    private fun away(e: List<PresenceState.Effect>) =
        e.contains(PresenceState.Effect.IdleScreen(true))

    private fun hasWake(e: List<PresenceState.Effect>) =
        e.filterIsInstance<PresenceState.Effect.Wake>()

    // ── present → away ──────────────────────────────────────

    @Test
    fun awayAfterQuietPeriod() {
        val p = state()
        repeat(4) { advance(1_000); assertTrue(away(p.tick()).not()) }
        advance(1_500) // 5.5 s without any activity
        assertTrue(away(p.tick()))
        assertEquals(PresenceState.State.AWAY, p.state)
    }

    @Test
    fun motionTouchSpeechEachResetTheCountdown() {
        forEveryActivity { p, act ->
            advance(4_000); act(p)
            advance(1_500); assertFalse(away(p.tick()))
            advance(4_000); assertTrue("still counting after $act", away(p.tick()))
        }
    }

    private fun forEveryActivity(f: (PresenceState, (PresenceState) -> Unit) -> Unit) {
        f(state()) { it.onMotion() }
        f(state()) { it.onTouch() }
        f(state()) { it.onSpeech() }
    }

    @Test
    fun busyNeverGoesAway() {
        val p = state()
        p.setBusy(true)
        repeat(10) { advance(1_000); assertFalse(away(p.tick())) }
        p.setBusy(false)
        advance(5_500)
        assertTrue(away(p.tick())) // countdown resumes after her clip ends
    }

    // ── wake + greet cooldown ───────────────────────────────

    @Test
    fun awayWakeGreetsPastCooldown() {
        val p = state(lastGreeting = 0)
        advance(6_000); p.tick() // away
        advance(p.greetCooldownMs)
        val effects = p.onMotion()
        assertEquals(listOf(true), hasWake(effects).map { it.greet })
        assertEquals(PresenceState.State.PRESENT, p.state)
        assertTrue(effects.contains(PresenceState.Effect.IdleScreen(false)))
    }

    @Test
    fun awayWakeInsideCooldownDoesNotGreet() {
        val p = state(lastGreeting = now - 1_000) // greeted 1 s ago
        advance(6_000); p.tick()
        assertEquals(listOf(false), hasWake(p.onMotion()).map { it.greet })
    }

    @Test
    fun recordedWakeGreetingRestartsTheCooldown() {
        val p = state()
        advance(6_000); p.tick()
        assertTrue(hasWake(p.onMotion()).first().greet)
        p.recordGreeting() // the shell persists this (see restart test)
        advance(6_000); p.tick() // away again
        advance(30_000) // half the cooldown
        assertEquals(listOf(false), hasWake(p.onSpeech()).map { it.greet })
        advance(40_000); p.tick() // away again (no activity meanwhile)
        assertEquals(listOf(true), hasWake(p.onSpeech()).map { it.greet })
    }

    /** Restart persistence contract: the shell re-reads lastGreetingMs. */
    @Test
    fun greetingTimeSurvivesReconstruction() {
        val p = state()
        p.recordGreeting() // persisted as settings.lastGreetingMs by the shell
        val restored = PresenceState(clock, lastGreetingMs = p.lastGreetingMs)
        restored.awayMs = 5_000; restored.greetCooldownMs = 60_000
        advance(6_000); assertTrue(away(restored.tick()))
        assertEquals(listOf(false), hasWake(restored.onMotion()).map { it.greet })
    }

    // ── night ───────────────────────────────────────────────

    @Test
    fun nightAwayIsBlackOverlay() {
        val p = state()
        p.setNightWindow(true)
        advance(6_000)
        val e = p.tick()
        assertTrue(away(e))
        assertTrue(e.contains(PresenceState.Effect.Blank(true)))
        assertEquals(PresenceState.State.NIGHT, p.state)
    }

    @Test
    fun nightFellWhileFrameIdleReblanks() {
        val p = state()
        advance(6_000); p.tick() // AWAY (frame idle screen)
        val e = p.setNightWindow(true)
        assertEquals(listOf(PresenceState.Effect.Blank(true)), e)
        assertEquals(PresenceState.State.NIGHT, p.state)
    }

    @Test
    fun nightEndedWhileBlankedShowsFrame() {
        val p = state()
        p.setNightWindow(true)
        advance(6_000); p.tick()
        val e = p.setNightWindow(false)
        assertEquals(listOf(PresenceState.Effect.Blank(false)), e)
        assertEquals(PresenceState.State.AWAY, p.state)
    }

    @Test
    fun nightArrivalWakesButNeverGreetsAndOverlayReturns() {
        val p = state(lastGreeting = 0) // greeting is ancient — still no greet
        p.setNightWindow(true)
        advance(6_000); p.tick()
        val e = p.onTouch()
        val wake = hasWake(e).single()
        assertFalse("night arrivals must not greet", wake.greet)
        assertTrue(e.contains(PresenceState.Effect.Blank(false)))
        assertTrue(e.contains(PresenceState.Effect.IdleScreen(false)))
        // …and the overlay returns after away_minutes again:
        advance(6_000)
        val back = p.tick()
        assertTrue(back.contains(PresenceState.Effect.Blank(true)))
        assertEquals(PresenceState.State.NIGHT, p.state)
    }

    @Test
    fun presentThroughNightStaysDashboard() {
        val p = state()
        p.setNightWindow(true)
        repeat(10) { advance(1_000); p.onMotion(); p.tick() }
        assertEquals(PresenceState.State.PRESENT, p.state)
    }

    // ── camera off / shutter ────────────────────────────────

    @Test
    fun cameraOffPresenceOffStaysPresent() {
        val p = state()
        p.enabled = false
        advance(60_000)
        assertFalse(away(p.tick()))
        assertEquals(PresenceState.State.PRESENT, p.state)
    }

    @Test
    fun cameraOffLeavesIdleScreenWithoutGreeting() {
        val p = state()
        advance(6_000); p.tick() // away
        p.enabled = false
        val e = p.tick()
        assertTrue(e.contains(PresenceState.Effect.IdleScreen(false)))
        assertFalse(hasWake(e).first().greet)
    }

    @Test
    fun shutterClosedAnnouncesOnceThenClears() {
        val p = state()
        assertEquals(listOf(true), p.setShutterClosed(true)
            .filterIsInstance<PresenceState.Effect.CameraChip>().map { it.covered })
        assertTrue(p.setShutterClosed(true).isEmpty()) // no repeat
        assertEquals(listOf(false), p.setShutterClosed(false)
            .filterIsInstance<PresenceState.Effect.CameraChip>().map { it.covered })
    }

    @Test
    fun shutterClosedStillAwaysOnSilenceAndWakesOnTouch() {
        // Fallback contract: covered camera = touch/voice only, away still
        // happens (the chip says why motion stopped).
        val p = state()
        p.setCameraAvailable(false)
        p.setShutterClosed(true)
        advance(6_000)
        assertTrue(away(p.tick()))
        assertTrue(hasWake(p.onTouch()).isNotEmpty())
    }

    @Test
    fun cameraUnavailableAloneProducesNoVisualEffect() {
        val p = state()
        assertTrue(p.setCameraAvailable(false).isEmpty())
    }
}
