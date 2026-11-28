package dev.riko.companion.presence

import android.content.pm.PackageManager
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.pages.frame.NightWindow
import java.nio.ByteBuffer
import java.util.Calendar

/**
 * The A5 shell between [PresenceState] and the world (docs/ANDROID.md
 * "Presence"). Thread-free on purpose: KioskActivity calls [onTick] from a
 * 1 s main-handler loop, camera verdicts arrive through [cameraFrameProcessed]
 * (posted from the camera thread after the analyzer ran), touch/speech/busy
 * from their own hooks, and every side effect leaves through [Listener] —
 * so the whole lifecycle (open on resume, close on stop/off, chips, greet +
 * cooldown, last-greeting persistence) is unit-testable with a fake
 * [CameraPort]. The fake records every open/close: the manager must open
 * exactly when it wants the camera and close it on stop/disable — any
 * foreign open or lingering stream is a test failure.
 *
 * Night window decision (docs/ANDROID.md A5): presence REUSES the photo
 * frame's night window (`frame_night_*`) — one shared window, so the frame
 * blanking and the NIGHT overlay can never disagree.
 */
class PresenceManager(
    private val settings: AppSettings,
    private val frame: FrameSettings,
    private val port: CameraPort,
    private val analyzer: PresenceAnalyzer,
    private val clock: () -> Long = System::currentTimeMillis,
    private val hour: () -> Int = { Calendar.getInstance().get(Calendar.HOUR_OF_DAY) },
    /** The app's own runtime permission state (never `pm grant`ed aside). */
    private val permission: () -> Int = { PackageManager.PERMISSION_GRANTED },
    /** Posts camera-thread work to main (the activity supplies a Handler;
     *  tests inject a synchronous passthrough). */
    private val mainPost: ((() -> Unit) -> Unit) = { it() },
    private val listener: Listener,
) {
    interface Listener {
        fun onEffects(effects: List<PresenceState.Effect>)
        fun onChip(chip: RikoChip)

        /** Debug line (Settings > presence debug): null = hide. */
        fun onDebugLine(line: String?)
    }

    val state = PresenceState(clock, settings.presenceLastGreetingMs)

    /** True while the activity is started — the camera may only run then. */
    private var activityResumed = false
    private var lastMotion = false
    private var lastCovered = false
    private var deniedChipSent = false
    private var lastDebugFrames = 0L
    private var lastDebugMs = clock()

    // ── lifecycle (KioskActivity onStart/onStop) ────────────

    fun onActivityResume() {
        activityResumed = true
        syncCamera()
    }

    /** Screen truly off / settings on top: release the camera entirely. */
    fun onActivityStop() {
        activityResumed = false
        if (port.running()) {
            port.stop()
            analyzer.reset()
        }
    }

    // ── inputs ──────────────────────────────────────────────

    fun onTouch() {
        apply(state.onTouch())
    }

    fun onSpeech() {
        apply(state.onSpeech())
    }

    fun onBusy(busy: Boolean) {
        state.setBusy(busy)
    }

    /** The startup or a wake greeting happened now (persisted). */
    fun noteGreeting() {
        state.recordGreeting()
        settings.presenceLastGreetingMs = clock()
    }

    /** Call on main after [analyzer] processed a frame off-main. */
    fun cameraFrameProcessed() {
        val motion = analyzer.lastMotion()
        val covered = analyzer.lastCovered()
        var effects = emptyList<PresenceState.Effect>()
        if (covered != lastCovered) {
            lastCovered = covered
            effects += state.setShutterClosed(covered)
            // Shutter closed = no usable signal: touch/voice only for now
            // (docs/ANDROID.md: say it, don't fake absence forever).
            effects += state.setCameraAvailable(!covered)
            if (covered) analyzer.reset()
        }
        if (motion && !lastMotion) effects += state.onMotion()
        lastMotion = motion
        apply(effects)
    }

    /** 1 s pump. Settings are re-read every tick (cheap store reads) so a
     *  change applies even without an activity restart. */
    fun onTick() {
        val granted = permission() == PackageManager.PERMISSION_GRANTED
        state.enabled = wantCamera()
        state.awayMs = settings.presenceAwayMinutes * 60_000L
        state.greetCooldownMs = settings.presenceGreetCooldownMinutes * 60_000L
        analyzer.sensitivity = settings.presenceSensitivity
        syncCamera()
        if (settings.presenceCameraOn && !granted && activityResumed && !deniedChipSent) {
            deniedChipSent = true
            listener.onChip(RikoChip.CAMERA_DENIED)
        }
        if (granted) deniedChipSent = false
        apply(
            state.setNightWindow(
                NightWindow.inWindow(
                    frame.nightEnabled, frame.nightStartHour, frame.nightEndHour, hour(),
                ),
            ),
        )
        apply(state.tick())
        listener.onDebugLine(if (settings.presenceDebugLine) debugLine() else null)
    }

    // ── camera policy ───────────────────────────────────────

    /** Presence camera on + permission + activity resumed + hardware there. */
    private fun wantCamera(): Boolean =
        settings.presenceCameraOn &&
            permission() == PackageManager.PERMISSION_GRANTED &&
            activityResumed &&
            port.available()

    /** Open/close strictly on transitions. */
    private fun syncCamera() {
        val want = wantCamera()
        if (want && !port.running()) {
            val ok = port.start(
                // Runs on the camera thread: luma -> analyzer (throttled);
                // processed verdicts are posted to main. Nothing else leaves.
                { w, h, stride, y ->
                    if (analyzer.onLuma(w, h, stride, y)) {
                        mainPost { cameraFrameProcessed() }
                    }
                },
                { status -> onCameraStatus(status) },
            )
            if (ok) {
                analyzer.reset()
                lastMotion = false
                lastCovered = false
            } else {
                listener.onChip(RikoChip.CAMERA_BROKEN)
            }
        } else if (!want && port.running()) {
            port.stop()
            analyzer.reset()
            lastMotion = false
            lastCovered = false
        }
    }

    private fun onCameraStatus(status: String) {
        when (status) {
            "denied" -> listener.onChip(RikoChip.CAMERA_DENIED)
            "open failed", "open timeout", "camera disconnected", "no camera",
            "no small YUV size",
            -> listener.onChip(RikoChip.CAMERA_BROKEN)
        }
    }

    private fun apply(effects: List<PresenceState.Effect>) {
        if (effects.isNotEmpty()) listener.onEffects(effects)
    }

    private fun debugLine(): String {
        val now = clock()
        val dt = (now - lastDebugMs).coerceAtLeast(1L)
        val frames = analyzer.processedFrames
        val fps = (frames - lastDebugFrames) * 1000.0 / dt
        lastDebugFrames = frames
        lastDebugMs = now
        val remain = (state.awayMs - (now - state.lastActivityMs())).coerceAtLeast(0L)
        return "%s %.1ffps score %.2f luma %.0f away in %02d:%02d".format(
            state.state.name.lowercase(),
            fps,
            analyzer.lastScore(),
            analyzer.lastLuma(),
            remain / 60_000,
            (remain / 1000) % 60,
        )
    }
}

/** Chip identities the activity maps to strings (kept Android-free here). */
enum class RikoChip { CAMERA_DENIED, CAMERA_BROKEN }

/** Extra byte-protocol used by [CameraPort.start] for readability. */
typealias LumaFrame = (width: Int, height: Int, rowStride: Int, y: ByteBuffer) -> Unit
