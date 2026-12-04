package dev.riko.companion.kiosk

/**
 * DIM1 inactivity dimmer (docs/ANDROID.md "Round DIM1"): the screen dims
 * after [afterMs] without touch or voice; music playing does NOT count as
 * activity (there is deliberately no music/playing input — the in-app
 * Sendspin player, MediaWatch sessions and Spotify never touch this class).
 * Pure Kotlin like [dev.riko.companion.presence.PresenceState]: no Android
 * imports, clock injected, every transition unit-testable on the plain JVM.
 *
 * Inputs are [activity] (touch / wake / ptt / vad / voiced timer turn),
 * [tick] (the shell's 1 s pump), [resume] (activity back to the front),
 * [setNightBlank] (the A4/A5 night blank) and [configure] (Settings >
 * Kiosk). Every call returns the [Change] it produced (null = nothing
 * changed) so the shell logs one `Riko.dim` line per change; the one output
 * is [brightness] — the window brightness override the shell's SINGLE owner
 * of `window.attributes.screenBrightness` must apply (null = system).
 *
 * Rules carried in code: dim happens exactly at the threshold, never
 * before; every wake reason undims AND restarts the timer; Off (afterMs 0)
 * disables and undims; a settings change while dimmed applies live; the
 * night blank wins — while [nightBlank] is set the blank's 0 goes out, and
 * when it ends the dimmer's own state is re-applied.
 */
class ScreenDimmer(private val clock: () -> Long) {

    /** Interaction kinds that wake a dimmed screen and restart the timer. */
    enum class WakeReason(val label: String) {
        TOUCH("touch"),
        WAKE("wake"),
        PTT("ptt"),
        VAD("vad"),

        /** A timer turn she voiced — the owner sees what rang. */
        TIMER("timer"),
    }

    /** What the produced state change means for the shell (log + re-apply). */
    sealed class Change {
        /** The idle timeout fired: brightness goes to [ScreenDimmer.level]. */
        data class DimOn(val idleMs: Long) : Change()

        /** Back to system brightness — a [WakeReason] label or "setting"/"resume". */
        data class Undim(val reason: String) : Change()

        /** Dim state unchanged, but the applied value did (settings / blank end). */
        object Reapply : Change()
    }

    /** Idle time before dimming; 0 = Off (never dim). */
    var afterMs: Long = DEFAULT_AFTER_MS
        private set

    /** Window brightness override while dimmed (0..1). */
    var level: Float = DEFAULT_LEVEL
        private set

    var dimmed: Boolean = false
        private set

    /** The A4/A5 night blank holds the screen off — it wins over the dim. */
    var nightBlank: Boolean = false
        private set

    private var lastActivityMs = clock()

    /** Idle time so far (shell log lines only). */
    fun idleMs(now: Long = clock()): Long = now - lastActivityMs

    /** Touch / voice interaction: undims (when dimmed) and restarts the timer. */
    fun activity(reason: WakeReason): Change? {
        lastActivityMs = clock()
        return undimNow(reason.label)
    }

    /**
     * The kiosk came back to the front (onStart): the timer counts from the
     * return, and a dimmed screen is not brought back dimmed.
     */
    fun resume(): Change? {
        lastActivityMs = clock()
        return undimNow("resume")
    }

    /** The 1 s pump. Dims exactly when the idle time reaches [afterMs]. */
    fun tick(now: Long = clock()): Change? {
        if (afterMs > 0L && !dimmed && now - lastActivityMs >= afterMs) {
            dimmed = true
            return Change.DimOn(now - lastActivityMs)
        }
        return null
    }

    /** Night blank on/off (FrameController). While on, its 0 brightness wins. */
    fun setNightBlank(on: Boolean): Change? {
        if (nightBlank == on) return null
        nightBlank = on
        // Ending a blank over a still-dimmed screen re-applies our own state.
        return if (!on && dimmed) Change.Reapply else null
    }

    /** Settings > Kiosk edit (afterMs 0 = Off). Returns the resulting change. */
    fun configure(afterMs: Long, levelPct: Int): Change? {
        val a = setAfterMs(afterMs)
        val l = setLevelPct(levelPct)
        return a ?: l
    }

    /** Change the "Dim screen after" row made (0 = Off: disables AND undims). */
    fun setAfterMs(ms: Long): Change? {
        afterMs = if (ms < 0L) 0L else ms
        return if (afterMs == 0L) undimNow("setting") else null
    }

    /** Change the "Dim brightness" row made (clamped 1–30 %). */
    fun setLevelPct(pct: Int): Change? {
        val newLevel = pct.coerceIn(MIN_LEVEL_PCT, MAX_LEVEL_PCT) / 100f
        val same = newLevel == level
        level = newLevel
        return if (dimmed && !same) Change.Reapply else null
    }

    /**
     * The one output: the window brightness override to apply right now.
     * null = [android.view.WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE]
     * (system brightness); 0f while night-blanked (blank wins); else the dim
     * level while dimmed.
     */
    fun brightness(): Float? = when {
        nightBlank -> 0f
        dimmed && afterMs > 0L -> level
        else -> null
    }

    private fun undimNow(reason: String): Change? {
        if (!dimmed) return null
        dimmed = false
        return Change.Undim(reason)
    }

    companion object {
        const val DEFAULT_AFTER_MS = 10 * 60_000L
        const val DEFAULT_LEVEL = 0.03f
        const val MIN_LEVEL_PCT = 1
        const val MAX_LEVEL_PCT = 30
    }
}
