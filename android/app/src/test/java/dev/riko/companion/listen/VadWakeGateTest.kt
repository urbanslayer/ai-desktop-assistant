package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A7c VAD-gate state machine: fake Silero probability streams drive the
 * arm / hang / catch-up logic (docs/ANDROID.md A7c). No ONNX involved.
 */
class VadWakeGateTest {

    private fun frame(marker: Int = 0) = ShortArray(Vad.FRAME_SAMPLES) { marker.toShort() }

    private val silent = List(100) { frame(1) }

    @Test
    fun `a quiet room never arms the front end`() {
        val gate = VadWakeGate()
        for (f in silent) {
            val a = gate.onFrame(f, 0.05f)
            assertTrue("quiet frame must be None, got $a", a is VadWakeGate.Action.None)
        }
        assertFalse(gate.armed)
    }

    @Test
    fun `crossing the low arm threshold arms with catch-up audio`() {
        val gate = VadWakeGate()          // arm 0.2, catch-up 1.35 s
        for (f in silent) gate.onFrame(f, 0.05f)
        val a = gate.onFrame(frame(7), 0.30f)
        assertTrue("speech frame must arm, got $a", a is VadWakeGate.Action.Arm)
        val catchUp = (a as VadWakeGate.Action.Arm).catchUp
        assertTrue(
            "catch-up must cover the 76-frame mel window + 16 head embeddings " +
                "(16*8*160+480 samples)",
            catchUp.sumOf { it.size } >= 16 * 8 * 160 + 480,
        )
        assertEquals(gate.catchUpFrames, catchUp.size)
        // newest last, and it is THIS frame (no audio gap between replay and live)
        assertEquals(7.toShort(), catchUp.last()[0])
        assertTrue(gate.armed)
    }

    @Test
    fun `the ring caps at 2_5 s and the catch-up is the freshest audio`() {
        val gate = VadWakeGate()
        silent.forEachIndexed { i, _ -> gate.onFrame(frame(i % 100), 0.05f) }
        // ring longer than the cap: older frames were dropped
        val a = gate.onFrame(frame(99), 0.5f) as VadWakeGate.Action.Arm
        assertEquals(99.toShort(), a.catchUp.last()[0])
        // ring tail before this frame ended at marker 99 (one below 100 fed
        // frames); this frame takes the newest slot, the other 42 come from
        // markers 58..99
        assertEquals((99 - (gate.catchUpFrames - 2)).toShort(), a.catchUp.first()[0])
        assertEquals(gate.catchUpFrames, a.catchUp.size)
    }

    @Test
    fun `hang keeps feeding 1_5 s after speech stops then closes`() {
        val gate = VadWakeGate()          // hang 1500 ms = 47 frames at 32 ms
        silent.forEach { gate.onFrame(it, 0.05f) }
        gate.onFrame(frame(7), 0.5f)      // arm
        for (i in 1..gate.hangFrames - 1) {
            val a = gate.onFrame(frame(1), 0.05f)
            assertTrue("hang frame $i must still Feed, got $a", a is VadWakeGate.Action.Feed)
        }
        // the frame that exhausts the hang still feeds; the next is None
        assertTrue(gate.onFrame(frame(1), 0.05f) is VadWakeGate.Action.Feed)
        assertTrue(gate.onFrame(frame(1), 0.05f) is VadWakeGate.Action.None)
        assertFalse(gate.armed)
    }

    @Test
    fun `speech during the hang resets the hang window`() {
        val gate = VadWakeGate()
        gate.onFrame(frame(0), 0.5f)
        repeat(gate.hangFrames - 2) { gate.onFrame(frame(0), 0.05f) }
        gate.onFrame(frame(0), 0.4f)      // speech again -> full hang from here
        repeat(gate.hangFrames - 1) {
            assertTrue(gate.onFrame(frame(0), 0.05f) is VadWakeGate.Action.Feed)
        }
        gate.onFrame(frame(0), 0.05f)     // hang exhausted
        assertTrue(gate.onFrame(frame(0), 0.05f) is VadWakeGate.Action.None)
    }

    @Test
    fun `re-arming after a close replays the fresh ring again`() {
        val gate = VadWakeGate()
        gate.onFrame(frame(1), 0.5f)                            // arm
        repeat(gate.hangFrames + 2) { gate.onFrame(frame(2), 0.0f) }  // hang out
        val a = gate.onFrame(frame(3), 0.9f)                    // new utterance
        assertTrue(a is VadWakeGate.Action.Arm)
        assertEquals(3.toShort(), (a as VadWakeGate.Action.Arm).catchUp.last()[0])
    }

    @Test
    fun `probabilities below the arm threshold never open the gate`() {
        val gate = VadWakeGate(armThreshold = 0.2f)
        for (f in silent) {
            assertTrue(gate.onFrame(f, 0.199f) is VadWakeGate.Action.None)
        }
        assertFalse(gate.armed)
        // exactly at the threshold arms (>=)
        assertTrue(gate.onFrame(frame(0), 0.2f) is VadWakeGate.Action.Arm)
    }

    @Test
    fun `reset closes the gate and drops stale ring audio`() {
        val gate = VadWakeGate()
        repeat(10) { gate.onFrame(frame(5), 0.5f) }
        gate.reset()
        assertFalse(gate.armed)
        // fresh silence after reset: catch-up holds only post-reset frames
        repeat(3) { gate.onFrame(frame(8), 0.05f) }
        val a = gate.onFrame(frame(8), 0.5f) as VadWakeGate.Action.Arm
        assertEquals(4, a.catchUp.size)
    }
}
