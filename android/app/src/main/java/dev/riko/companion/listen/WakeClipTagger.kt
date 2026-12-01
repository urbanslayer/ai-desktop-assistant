package dev.riko.companion.listen

import java.io.File

/**
 * A7g: parking lot between a wake-window close (the audio exists, the fire
 * is known) and the session's second-stage ASR verdict (was the persona's
 * name really in the clip?). Only then does [WakeClipStore] write the WAV —
 * tagged `accepted` (a real wake) or `rejected` (the head fired on video
 * speech and the transcript has no name: a hard negative for retraining).
 * Unfired windows never come here; the activity stores them untagged as
 * before.
 *
 * Verdicts arrive on the session's IO thread, windows close on the oww
 * worker — hence the synchronized map. Parked audio is bounded in number,
 * age and size: a fire whose verdict never arrives (echo hold ate the clip)
 * is dropped on expiry without ever touching the disk.
 */
class WakeClipTagger(
    private val store: WakeClipStore,
    /** Settings > Voice > "Save wake attempts for tuning" (checked per event) */
    private val saveEnabled: () -> Boolean = { false },
    private val nowMs: () -> Long = System::currentTimeMillis,
    private val maxPending: Int = 4,
    private val expiryMs: Long = 60_000,
) {
    private class Pending(val pcm: ShortArray, val summary: WakeSummary, val atMs: Long)

    private val pending = LinkedHashMap<String, Pending>()

    /** A window that contained a head fire closed (oww worker thread). */
    fun onFireWindow(summary: WakeSummary, pcm: ShortArray) {
        val personaId = summary.firePersona ?: return
        if (!saveEnabled() || pcm.isEmpty()) return
        synchronized(pending) {
            evictExpired()
            pending[personaId] = Pending(pcm.copyOf(), summary, nowMs())
            while (pending.size > maxPending) {
                pending.remove(pending.keys.first())      // oldest parked first
            }
        }
    }

    /**
     * The session's verdict for the fired persona (A7g wake verification):
     * write the parked window tagged, or nothing when it was never parked.
     * Returns the file (null when nothing was pending / on IO failure).
     */
    fun onVerdict(personaId: String, accepted: Boolean): File? = synchronized(pending) {
        evictExpired()
        val p = pending.remove(personaId) ?: return null
        // the switch may have been flipped off while the clip was parked
        if (!saveEnabled()) return null
        store.save(p.pcm, p.summary, p.atMs, if (accepted) "accepted" else "rejected")
    }

    /** drop-without-write when the verdict never came (hold reset etc.). */
    fun clear(personaId: String) {
        synchronized(pending) { pending.remove(personaId) }
    }

    private fun evictExpired() {
        val now = nowMs()
        val it = pending.entries.iterator()
        while (it.hasNext()) {
            if (now - it.next().value.atMs > expiryMs) it.remove()
        }
    }
}
