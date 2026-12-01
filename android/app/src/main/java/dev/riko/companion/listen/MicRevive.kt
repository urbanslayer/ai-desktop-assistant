package dev.riko.companion.listen

/**
 * T2 mic revive (reviewer must-fix): Android 11's while-in-use mic rule feeds
 * a backgrounded app's AudioRecord pure digital zeros (another app came to
 * the front — Aurora/Spotify/TIDAL hand-off), and when the app returns the
 * stream STAYS at zeros: only tearing down and reopening the recorder heals
 * it (device evidence 2026-12-01: `mic muted (digital silence)` + `vad alive
 * peak=-120.0 dBFS` until a force-restart).
 *
 * This class decides WHEN a reopen is allowed; the activity performs it with
 * `AlwaysListenController.reopenStream()` (in-place AudioRecord reopen).
 * Reopens are rate-limited ([minGapMs], default 10 s) so a hardware mute or
 * a flaky stream cannot spin the mic open/close forever. From samples alone a hardware mute and a background
 * freeze are indistinguishable, so a silence report while resumed just tries.
 */
class MicRevive(
    private val minGapMs: Long = 10_000L,
    private val clock: () -> Long = System::currentTimeMillis,
) {
    private var lastReopenMs = 0L
    private var wasBackgrounded = false

    /** The activity stopped: the mic may have been frozen behind another app. */
    fun onBackgrounded() {
        wasBackgrounded = true
    }

    /**
     * The activity is visible again. Returns true when the recorder should be
     * reopened now (returning from background, rate-limit permitting).
     */
    fun onResume(): Boolean {
        if (!wasBackgrounded) return false
        wasBackgrounded = false
        return tryReopen()
    }

    /**
     * A digital-silence stream was observed while the app is resumed.
     * Returns true when a reopen attempt is allowed (rate-limited).
     */
    fun onSilence(): Boolean = tryReopen()

    /** Test/diag seam: has a reopen happened? */
    fun lastReopenAgeMs(now: Long = clock()): Long =
        if (lastReopenMs == 0L) Long.MAX_VALUE else now - lastReopenMs

    private fun tryReopen(): Boolean {
        val now = clock()
        if (lastReopenMs != 0L && now - lastReopenMs < minGapMs) return false
        lastReopenMs = now
        return true
    }
}
