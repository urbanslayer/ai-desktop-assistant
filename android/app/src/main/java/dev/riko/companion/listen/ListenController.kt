package dev.riko.companion.listen

import dev.riko.companion.core.AppSettings

/**
 * Listen modes (docs/ANDROID.md). A2 implements all three: push-to-talk
 * (A1) plus always-listen (Silero VAD on-device) and wake-word (VAD + the
 * ported name gate). The "coming in the next update" fallback is gone.
 */
enum class ListenMode { PUSH_TO_TALK, ALWAYS, WAKE_WORD }

object ListenPolicy {
    fun fromSetting(raw: String): ListenMode = when (raw) {
        AppSettings.MODE_ALWAYS -> ListenMode.ALWAYS
        AppSettings.MODE_WAKE_WORD -> ListenMode.WAKE_WORD
        else -> ListenMode.PUSH_TO_TALK
    }

    fun isImplemented(mode: ListenMode): Boolean = true   // A2: all of them

    /** What the app actually runs for a requested mode (A2: as requested). */
    fun effectiveMode(raw: String): ListenMode = fromSetting(raw)
}

/**
 * One controller per mode, swapped by the activity when Settings changes.
 * Thread rule (voice-input skill): the controller's audio frames arrive on
 * the mic reader thread ONLY — the controller is the single consumer, and
 * stop() must have fully released the mic before another controller starts.
 */
interface ListenController {
    val mode: ListenMode

    /** Begin capturing/analysing (mic permission already granted). */
    fun start()

    /**
     * Stop for good: release the mic. Push-to-talk never routes here for a
     * finished clip — releasing the button delivers [Callback.onClip] with
     * source tag "ptt" (branch on the clip's SOURCE, never the mode).
     */
    fun stop()

    /**
     * She is thinking/speaking: hold the ears (mic stays warm), resume after
     * the echo tail on the next terminal. Push-to-talk ignores it (the
     * button already blocks during busy).
     */
    fun setHeld(busy: Boolean) {}

    /** Hold-to-talk while this controller owns the mic (always/wake modes). */
    fun startPttTap() {}

    /** Release the button: the tapped clip (source "ptt"), may be empty. */
    fun stopPttTap(): ByteArray = ByteArray(0)

    /**
     * A7: show "yes?" / chime outside — the next utterance is accepted
     * without a wake word (ms = how long to listen).
     */
    fun allowNextUtterance(ms: Long) {}

    interface Callback {
        /**
         * A5 presence: VAD just decided a human started talking (reader
         * thread — post before touching views).
         */
        fun onSpeechStart() {}

        /**
         * A finished 16 kHz mono PCM16 clip. For VAD segments the Silero
         * stats ride along for the evidence noise filter (voicedSeconds /
         * meanProb of the voiced frames); push-to-talk sends zeros — it is
         * intent, never filtered by silence.
         */
        fun onClip(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) {
            onClip(pcm16, source)
        }

        fun onClip(pcm16: ByteArray, source: String)

        fun onMicError(message: String)

        /** Mic went digital-silent (>3 s) or signal came back (A2 chip). */
        fun onMutedChanged(muted: Boolean) {}

        /**
         * A7: an on-device wake-word head fired for this persona (reader
         * thread — post before touching views). The capture is armed; the
         * clip that follows is source "wake" (or "wake_follow").
         */
        fun onWake(personaId: String, score: Float) {}

        /** A7: the wake phrase had nothing after it — "yes?" + chime time. */
        fun onWakeNothing(personaId: String) {}
    }
}
