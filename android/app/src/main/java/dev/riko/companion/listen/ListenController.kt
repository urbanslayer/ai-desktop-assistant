package dev.riko.companion.listen

import dev.riko.companion.core.AppSettings

/**
 * Listen modes (docs/ANDROID.md): all three are selectable in Settings today,
 * but A1 ships push-to-talk only — `always` and `wake_word` fall back to
 * push-to-talk and show "coming in the next update". A2 implements the real
 * controllers behind [ListenController] and this fallback disappears there.
 */
enum class ListenMode { PUSH_TO_TALK, ALWAYS, WAKE_WORD }

object ListenPolicy {
    fun fromSetting(raw: String): ListenMode = when (raw) {
        AppSettings.MODE_ALWAYS -> ListenMode.ALWAYS
        AppSettings.MODE_WAKE_WORD -> ListenMode.WAKE_WORD
        else -> ListenMode.PUSH_TO_TALK
    }

    fun isImplemented(mode: ListenMode): Boolean = mode == ListenMode.PUSH_TO_TALK

    /** What the app ACTUALLY runs for a requested mode (A1: always ptt). */
    fun effectiveMode(raw: String): ListenMode {
        val requested = fromSetting(raw)
        return if (isImplemented(requested)) requested else ListenMode.PUSH_TO_TALK
    }
}

/**
 * Seam A2 fills: always-listen (Silero VAD) and wake-word (name gate) plug in
 * here without touching the activity. Push-to-talk is the built-in one.
 */
interface ListenController {
    val mode: ListenMode

    /** Begin capturing/analysing (mic permission already granted). */
    fun start()

    /**
     * Stop. For push-to-talk this is "released the button": finish the clip
     * and hand it to [onClip] (source tag "ptt", docs/ANDROID.md: branch on
     * the clip's SOURCE, never the mode).
     */
    fun stop()

    interface Callback {
        /** A finished 16 kHz mono PCM16 clip, in seconds-order bytes. */
        fun onClip(pcm16: ByteArray, source: String)

        fun onMicError(message: String)
    }
}
