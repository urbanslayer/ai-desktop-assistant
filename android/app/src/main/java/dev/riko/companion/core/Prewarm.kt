package dev.riko.companion.core

/**
 * UX1 latency seam: poke the hub's `POST /api/chat/prewarm` when a turn is
 * about to come (presence arrival, wake word, push-to-talk press-down, VAD
 * speech start) so the LLM warm-up overlaps the user's speech. Fire-and-
 * forget and DEBOUNCED: one send per [source] per [windowMs] (docs/ANDROID.md
 * "Latency"), so holding the mic or a noisy room never turns prewarm into a
 * poll loop. Different sources debounce independently — a wake-word hit must
 * still prewarm right after a PTT press.
 *
 * The clock is injectable so tests fire windows without sleeping; the send
 * lambda must never block (KioskSession launches it on IO).
 */
class Prewarm(
    private val windowMs: Long = DEFAULT_WINDOW_MS,
    private val clock: () -> Long = { android.os.SystemClock.elapsedRealtime() },
    private val send: (persona: String?, source: String) -> Unit,
) {
    private val lastFiredMs = HashMap<String, Long>()

    /** All kiosk trigger sites run on the main thread (mic callbacks post). */
    fun trigger(persona: String?, source: String) {
        val now = clock()
        val last = lastFiredMs[source]
        if (last != null && now - last < windowMs) return
        lastFiredMs[source] = now
        send(persona, source)
    }

    companion object {
        const val DEFAULT_WINDOW_MS = 30_000L
    }
}
