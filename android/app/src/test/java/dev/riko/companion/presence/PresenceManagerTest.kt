package dev.riko.companion.presence

import android.content.pm.PackageManager
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.core.KeyValueStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.ByteBuffer

/**
 * A5 presence lifecycle around the pure state machine: camera port opened
 * ONLY when presence wants it (foreign open/close = violation), released on
 * stop and on Settings-off, chips for denial/breakage, greet cooldown with
 * persisted last-greeting, and the frame night window driving NIGHT.
 */
class PresenceManagerTest {

    private class FakePort(var hasCamera: Boolean = true) : CameraPort {
        val events = mutableListOf<String>()
        var onFrame: ((Int, Int, Int, ByteBuffer) -> Unit)? = null
        var startOk = true

        override fun available() = hasCamera
        override fun running() = events.count { it == "open" } > events.count { it == "close" }
        override fun start(
            onFrame: (Int, Int, Int, ByteBuffer) -> Unit,
            onStatus: (String) -> Unit,
        ): Boolean {
            events += "open"
            this.onFrame = onFrame
            return startOk
        }

        override fun stop() {
            events += "close"
            onFrame = null
        }
    }

    private class Recorder : PresenceManager.Listener {
        val effects = mutableListOf<PresenceState.Effect>()
        val chips = mutableListOf<RikoChip>()
        var debug: String? = null
        override fun onEffects(effects: List<PresenceState.Effect>) {
            this.effects += effects
        }

        override fun onChip(chip: RikoChip) {
            chips += chip
        }

        override fun onDebugLine(line: String?) {
            debug = line
        }

        override fun onPresenceLog(line: String) = Unit
    }

    private var now = 1_000_000L
    private var hour = 12
    private var granted = PackageManager.PERMISSION_GRANTED
    private val store = KeyValueStore.MapStore()
    private val settings = AppSettings(store)
    private val frame = FrameSettings(store)
    private val port = FakePort()
    private val rec = Recorder()
    private val analyzer = PresenceAnalyzer(clock = { now })
    private lateinit var manager: PresenceManager

    private fun newManager() {
        manager = PresenceManager(
            settings, frame, port, analyzer,
            clock = { now },
            hour = { hour },
            permission = { granted },
            mainPost = { it() },
            listener = rec,
        )
    }

    @Test
    fun cameraOpensOnlyWhileResumedAndClosesOnStop() {
        newManager()
        assertEquals(emptyList<String>(), port.events) // not before resume
        manager.onActivityResume()
        assertEquals("resume opens", listOf("open"), port.events)
        manager.onTick()
        assertEquals(listOf("open"), port.events)
        repeat(10) { now += 1_000; manager.onTick() }
        assertEquals("no churn", listOf("open"), port.events)
        manager.onActivityStop()
        manager.onTick()
        assertEquals("released on stop", listOf("open", "close"), port.events)
        manager.onActivityResume()
        manager.onTick()
        assertEquals("re-opened on resume", listOf("open", "close", "open"), port.events)
    }

    @Test
    fun settingsOffReleasesCameraAndForcesPresent() {
        newManager()
        settings.presenceAwayMinutes = 1
        manager.onActivityResume()
        manager.onTick()
        // go away: 60 s of nothing
        repeat(65) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.AWAY, manager.state.state)
        assertTrue(rec.effects.contains(PresenceState.Effect.IdleScreen(true)))
        // camera off in Settings = presence off: dashboard, camera released,
        // no greeting.
        rec.effects.clear()
        settings.presenceCameraOn = false
        manager.onTick()
        assertEquals(listOf("open", "close"), port.events)
        assertEquals(PresenceState.State.PRESENT, manager.state.state)
        assertTrue(rec.effects.contains(PresenceState.Effect.IdleScreen(false)))
        assertFalse(
            "must not greet on presence-off return",
            rec.effects.filterIsInstance<PresenceState.Effect.Wake>().any { it.greet },
        )
        // and it never leaves the dashboard again while off
        repeat(120) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.PRESENT, manager.state.state)
        assertEquals("camera stays closed", listOf("open", "close"), port.events)
    }

    @Test
    fun wakeGreetsPastCooldownButNotBefore_andSurvivesRestart() {
        newManager()
        settings.presenceAwayMinutes = 1
        manager.onActivityResume()
        manager.onTick()
        // Startup greeting just happened (the app records it).
        manager.noteGreeting()
        repeat(65) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.AWAY, manager.state.state)
        // wake inside the cooldown: no greet
        manager.onMotionWake()
        val wake1 = rec.effects.filterIsInstance<PresenceState.Effect.Wake>()
        assertEquals(listOf(false), wake1.map { it.greet })
        // away again, greet cooldown (default 60 min) expired: greet once
        rec.effects.clear()
        now += 61L * 60_000
        repeat(65) { now += 1_000; manager.onTick() }
        manager.onMotionWake()
        assertEquals(listOf(true), rec.effects.filterIsInstance<PresenceState.Effect.Wake>().map { it.greet })
        manager.noteGreeting()
        // Simulated app restart: same store, new manager — cooldown holds.
        val rec2 = Recorder()
        val port2 = FakePort()
        val m2 = PresenceManager(
            settings, frame, port2, PresenceAnalyzer(clock = { now }),
            clock = { now }, hour = { hour }, permission = { granted },
            mainPost = { it() }, listener = rec2,
        )
        m2.onActivityResume()
        m2.onTick()
        now += 3 * 60_000
        repeat(65) { now += 1_000; m2.onTick() }
        assertEquals(PresenceState.State.AWAY, m2.state.state)
        m2.onTouch()
        assertFalse(
            "restart must not reset the greet cooldown",
            rec2.effects.filterIsInstance<PresenceState.Effect.Wake>().any { it.greet },
        )
    }

    @Test
    fun nightArrivalWakesWithoutGreetingAndOverlayIsTheFrameBlank() {
        newManager()
        settings.presenceAwayMinutes = 1
        frame.nightEnabled = true
        frame.nightStartHour = 23
        frame.nightEndHour = 7
        hour = 23
        manager.onActivityResume()
        manager.onTick()
        repeat(65) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.NIGHT, manager.state.state)
        assertTrue(rec.effects.contains(PresenceState.Effect.Blank(true)))
        rec.effects.clear()
        // Arrival inside night: wake to the dashboard, never greet.
        manager.onTouch()
        assertEquals(PresenceState.State.PRESENT, manager.state.state)
        assertTrue(rec.effects.contains(PresenceState.Effect.Blank(false)))
        assertTrue(rec.effects.filterIsInstance<PresenceState.Effect.Wake>().none { it.greet })
        // Away again at night: black overlay returns after away_minutes.
        rec.effects.clear()
        repeat(65) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.NIGHT, manager.state.state)
        assertTrue(rec.effects.contains(PresenceState.Effect.Blank(true)))
    }

    @Test
    fun motionThroughTheRealAnalyzerWakes() {
        newManager()
        settings.presenceAwayMinutes = 1
        manager.onActivityResume()
        manager.onTick()
        // Feed a still scene at the native grid size.
        for (i in 0 until 12) {
            now += 300
            port.onFrame!!.invoke(80, 60, 80, plane(40, 20))
        }
        repeat(65) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.AWAY, manager.state.state)
        rec.effects.clear()
        // A block walking across -> motion within a few throttled frames.
        for (f in 0 until 10) {
            now += 300
            port.onFrame!!.invoke(80, 60, 80, plane(40 + f * 3, 20))
        }
        assertTrue(analyzer.lastMotion())
        assertEquals(PresenceState.State.PRESENT, manager.state.state)
        assertTrue(rec.effects.any { it == PresenceState.Effect.IdleScreen(false) })
    }

    @Test
    fun coveredStreamChipsOnceAndStopsFakingAbsence() {
        newManager()
        manager.onActivityResume()
        manager.onTick()
        // Dark flat stream for longer than the cover window (3 s).
        for (i in 0 until 20) {
            now += 300
            port.onFrame!!.invoke(80, 60, 80, plane(0, 0, luma = 3f, blockLuma = 3f))
        }
        val chipOn = rec.effects.count { it == PresenceState.Effect.CameraChip(true) }
        assertEquals("one chip per episode", 1, chipOn)
        // Regression (device night check): continuing the dark stream for
        // many cover-windows must NOT re-trigger — the covered verdict is
        // sticky until light returns (an old reset() in the covered branch
        // made covered flip every 3 s, zeroing fps and spamming chips).
        rec.effects.clear()
        for (i in 0 until 100) {
            now += 300
            port.onFrame!!.invoke(80, 60, 80, plane(0, 0, luma = 3f, blockLuma = 3f))
        }
        assertTrue(
            "no chip churn while shutter stays closed",
            rec.effects.none { it is PresenceState.Effect.CameraChip },
        )
        // Shutter lifts: chip clears.
        for (i in 0 until 6) {
            now += 300
            port.onFrame!!.invoke(80, 60, 80, plane(40, 20, luma = 120f))
        }
        assertTrue(
            rec.effects.any { it == PresenceState.Effect.CameraChip(false) },
        )
    }

    @Test
    fun deniedPermissionIsPresenceOffWithOneChip() {
        granted = PackageManager.PERMISSION_DENIED
        newManager()
        manager.onActivityResume()
        manager.onTick()
        assertEquals(listOf(RikoChip.CAMERA_DENIED), rec.chips)
        assertEquals("never opens", emptyList<String>(), port.events)
        settings.presenceAwayMinutes = 1
        repeat(70) { now += 1_000; manager.onTick() }
        assertEquals("presence off stays on the dashboard", PresenceState.State.PRESENT, manager.state.state)
        assertEquals("chip only once", listOf(RikoChip.CAMERA_DENIED), rec.chips)
        // Later granted: opens again, chip flag reset.
        granted = PackageManager.PERMISSION_GRANTED
        manager.onTick()
        assertEquals(listOf("open"), port.events)
    }

    @Test
    fun busyNeverGoesAwayMidReply() {
        newManager()
        settings.presenceAwayMinutes = 1
        manager.onActivityResume()
        manager.onTick()
        manager.onBusy(true)
        repeat(120) { now += 1_000; manager.onTick() }
        assertEquals("thinking/speaking holds the dashboard", PresenceState.State.PRESENT, manager.state.state)
        manager.onBusy(false)
        repeat(65) { now += 1_000; manager.onTick() }
        assertEquals(PresenceState.State.AWAY, manager.state.state)
    }

    /** Feed a motion verdict through the state machine directly. */
    private fun PresenceManager.onMotionWake() = onTouch()

    /** 80x60 luma plane with a 12x20 block of 210 at (bx, by). */
    private fun plane(
        bx: Int,
        by: Int,
        luma: Float = 100f,
        blockLuma: Float = 210f,
    ): ByteBuffer {
        val w = 80
        val h = 60
        val bytes = ByteArray(w * h) { luma.toInt().toByte() }
        for (y in by until by + 20) {
            for (x in bx until bx + 12) {
                bytes[y * w + x] = blockLuma.toInt().toByte()
            }
        }
        return ByteBuffer.wrap(bytes)
    }
}
