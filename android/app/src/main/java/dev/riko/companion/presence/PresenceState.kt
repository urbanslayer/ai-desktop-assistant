package dev.riko.companion.presence

/**
 * A5 presence state machine (docs/ANDROID.md "Presence"). Pure Kotlin, no
 * Android imports, clock injected — every transition is unit-testable on the
 * plain JVM.
 *
 * States (docs/ANDROID.md owner decision "Presence (camera)"):
 *  - [State.PRESENT] dashboard + avatar pane (the normal kiosk),
 *  - [State.AWAY]     nobody for `awayMs`: the photo frame runs fullscreen
 *                     as the idle screen (A4 `showFrameAsIdleScreen`),
 *  - [State.NIGHT]    away DURING the shared night window: black overlay
 *                     (camera + mic keep running — the activity stays
 *                     resumed), which is the contract's "screen off".
 *
 * Inputs are [onMotion]/[onTouch]/[onSpeech] (activity),
 * [setNightWindow]/[setCameraAvailable]/[setShutterClosed]/[setBusy] (shell)
 * and [tick] (the shell's 1 s pump). Every call returns the list of
 * [Effect]s the transition produced; the shell (PresenceManager →
 * KioskActivity) applies them. Effects are idempotent-by-intent, so the
 * activity may also receive the same visual command from its own touch path.
 *
 * Rules carried in code comments: while she is thinking/speaking
 * ([setBusy] true) we NEVER go away; a night arrival wakes the screen to the
 * dashboard but never greets; arrivals outside night greet only when the
 * last greeting (startup greeting included — the shell records both through
 * [recordGreeting]) is older than `greetCooldownMs`.
 */
class PresenceState(
    private val clock: () -> Long,
    lastGreetingMs: Long = 0L,
) {
    enum class State { PRESENT, AWAY, NIGHT }

    /** What the shell must apply, in order, after an input produced it. */
    sealed class Effect {
        /** Idle screen on (away/NIGHT entered) / off (a wake returned to the dashboard). */
        data class IdleScreen(val on: Boolean) : Effect()

        /** Black overlay (night blanking via FrameController.requestBlank). */
        data class Blank(val on: Boolean) : Effect()

        /**
         * We woke from absence. `greet` says she should greet once now —
         * false for NIGHT arrivals (docs/ANDROID.md: night arrivals wake but
         * don't greet) and while the greet cooldown is still running.
         */
        data class Wake(val greet: Boolean) : Effect()

        /**
         * One-time chip when the physical camera shutter reads closed/covered
         * ("camera covered"), cleared when it opens again. Presence then
         * works on touch/voice only (docs/ANDROID.md: no silent dark-frame
         * absence forever).
         */
        data class CameraChip(val covered: Boolean) : Effect()
    }

    var state: State = State.PRESENT
        private set

    /** Settings seam (PresenceManager copies AppSettings in on every tick). */
    var enabled: Boolean = true
    var awayMs: Long = 5 * 60_000L
    var greetCooldownMs: Long = 60 * 60_000L

    /** Last greeting time (persisted by the shell through recordGreeting). */
    var lastGreetingMs: Long = lastGreetingMs
        private set

    /** True while a motion/voice/touch-free period is counting down. */
    private var lastActivityMs = clock()

    /** For the debug line only (how much of the away countdown is left). */
    fun lastActivityMs(): Long = lastActivityMs
    private var busy = false
    private var nightWindow = false
    private var cameraAvailable = true
    private var shutterClosed = false

    fun onMotion(now: Long = clock()): List<Effect> = activity(now)
    fun onTouch(now: Long = clock()): List<Effect> = activity(now)
    fun onSpeech(now: Long = clock()): List<Effect> = activity(now)

    /** She is thinking/speaking: never go away while true (docs contract). */
    fun setBusy(busy: Boolean) {
        this.busy = busy
    }

    /** The shell computes this from the SHARED night window settings. */
    fun setNightWindow(inNight: Boolean): List<Effect> {
        if (nightWindow == inNight) return emptyList()
        nightWindow = inNight
        return when {
            // Night fell while the frame was the idle screen: black overlay.
            inNight && state == State.AWAY -> {
                state = State.NIGHT
                listOf(Effect.Blank(true))
            }
            // Night ended while blanked: show the photo frame instead.
            !inNight && state == State.NIGHT -> {
                state = State.AWAY
                listOf(Effect.Blank(false))
            }
            else -> emptyList()
        }
    }

    /** False = no camera signal at all (denied/off/unplugged): touch/voice only. */
    fun setCameraAvailable(available: Boolean): List<Effect> {
        if (cameraAvailable == available) return emptyList()
        cameraAvailable = available
        return emptyList() // no visual effect; motion input simply stops
    }

    /** The physical shutter slider read from the image stream (analyzer). */
    fun setShutterClosed(closed: Boolean): List<Effect> {
        if (shutterClosed == closed) return emptyList()
        shutterClosed = closed
        // Say it once per episode (docs/ANDROID.md: don't count dark frames
        // as absence forever without saying so); presence keeps working on
        // touch/voice meanwhile.
        return listOf(Effect.CameraChip(closed))
    }

    /** The shell persists both the startup greeting and wake greetings. */
    fun recordGreeting(now: Long = clock()) {
        lastGreetingMs = now
    }

    /**
     * 1 s pump from the shell: apply the away countdown and the night
     * rendering. `enabled=false` (camera off in Settings) forces the
     * dashboard: presence is simply off (docs/ANDROID.md).
     */
    fun tick(now: Long = clock()): List<Effect> {
        if (!enabled && state != State.PRESENT) return wake(now, greet = false)
        if (enabled && state == State.PRESENT) {
            // Her thinking/speaking pauses the countdown (never go away
            // mid-reply); the timer picks up when onBusy(false) arrives.
            if (busy) return emptyList()
            if (now - lastActivityMs >= awayMs) {
                lastActivityMs = now // a fresh absence period starts now
                return if (nightWindow) {
                    state = State.NIGHT
                    // The frame is still what is under the black overlay, so
                    // the wake path knows to unblank + leave it.
                    listOf(Effect.IdleScreen(true), Effect.Blank(true))
                } else {
                    state = State.AWAY
                    listOf(Effect.IdleScreen(true))
                }
            }
        }
        return emptyList()
    }

    private fun activity(now: Long): List<Effect> {
        lastActivityMs = now
        if (state == State.PRESENT || !enabled) return emptyList()
        // NIGHT arrivals never greet (docs/ANDROID.md); AWAY arrivals greet
        // only past the cooldown.
        val greet = state == State.AWAY &&
            now - lastGreetingMs >= greetCooldownMs
        return wake(now, greet)
    }

    private fun wake(now: Long, greet: Boolean): List<Effect> {
        lastActivityMs = now
        val wasNight = state == State.NIGHT
        state = State.PRESENT
        val effects = ArrayList<Effect>(3)
        if (wasNight) effects += Effect.Blank(false)
        effects += Effect.IdleScreen(false)
        effects += Effect.Wake(greet)
        return effects
    }
}
