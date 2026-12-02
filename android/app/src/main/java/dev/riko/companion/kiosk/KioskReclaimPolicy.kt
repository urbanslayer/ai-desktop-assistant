package dev.riko.companion.kiosk

import dev.riko.companion.core.Diag
import kotlin.math.max

/**
 * MEM1 reclaim decision (pure, fake-clock tested): the Show is stuck on a
 * music player's UI (a phone app's portrait layout after a system kill, as
 * TIDAL's was at 12:55Z) while NOTHING is playing. If a music session was
 * seen, Riko is NOT the front screen, and playback has been silent for
 * [idleMs] (30 s — or never seen at all), Riko should come back to the
 * front, at most once per
 * [attemptCooldownMs]. Whether the start is actually allowed on the ROM
 * (background-activity-start rules) is decided by the system — the caller
 * attempts it and reads the result; see [KioskRecovery].
 */
class KioskReclaimPolicy(
    val idleMs: Long = DEFAULT_IDLE_MS,
    val attemptCooldownMs: Long = DEFAULT_COOLDOWN_MS,
    val nowMs: () -> Long = System::currentTimeMillis,
    val log: (String) -> Unit = { Diag.event("mem", it) },
) {
    private var sawSession = false
    private var lastPlayingAt = -1L
    private var lastAttemptAt = -1L

    /** pkg → playing for every non-Riko media session seen right now. */
    fun onSessions(states: Map<String, Boolean>) {
        if (states.isEmpty()) return
        sawSession = true
        if (states.values.any { it }) lastPlayingAt = nowMs()
    }

    /** True when a bring-Riko-back attempt is due (rate-limited once). */
    fun decide(kioskFront: Boolean): Boolean {
        val now = nowMs()
        if (!sawSession) return false
        if (kioskFront) return false
        // "nothing playing for 30 s" — a player that never played at all
        // (playback state NONE the whole time, the incident case) qualifies
        // immediately once seen.
        val idle = if (lastPlayingAt < 0) Long.MAX_VALUE else now - lastPlayingAt
        if (idle < idleMs) return false
        if (lastAttemptAt >= 0 && now - lastAttemptAt < attemptCooldownMs) return false
        lastAttemptAt = now
        return true
    }

    companion object {
        const val DEFAULT_IDLE_MS = 30_000L
        const val DEFAULT_COOLDOWN_MS = 60_000L
    }
}
