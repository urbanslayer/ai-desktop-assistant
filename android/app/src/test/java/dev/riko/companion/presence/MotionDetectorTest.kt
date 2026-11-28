package dev.riko.companion.presence

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs

/**
 * Synthetic Y-plane sequences (docs/ANDROID.md A5 test contract): static
 * noise must NOT read as motion, a moving block must read as motion within
 * a few frames, a slow global light change must NOT, and a dark/flat stream
 * must declare the shutter covered instead of pretending to see motion.
 * Frames arrive at the analyzer's 4 fps (250 ms steps) with an injected
 * clock — fully deterministic (LCG noise, no Random()).
 */
class MotionDetectorTest {

    private val w = MotionDetector.DOWN_W
    private val h = MotionDetector.DOWN_H
    private val frameMs = 250L

    /** Deterministic hash noise in [-amp, amp] for (cell, frame). */
    private fun noise(i: Int, f: Int, amp: Float): Float {
        var x = (i * 2654435761L) xor (f * 40503L)
        x = (x shr 13) * x
        x = ((x xor (x shr 16)) and 0x7FFFFFFF)
        return (x.toFloat() / 0x3FFFFFFF - 1f) * amp
    }

    private fun feed(
        d: MotionDetector,
        frames: Int,
        startMs: Long = 0L,
        gen: (f: Int, cell: FloatArray) -> Unit,
    ): List<MotionDetector.Result> {
        val out = ArrayList<MotionDetector.Result>(frames)
        val grid = FloatArray(w * h)
        for (f in 0 until frames) {
            gen(f, grid)
            out += d.onFrame(grid, startMs + f * frameMs)
        }
        return out
    }

    @Test
    fun staticNoiseNeverMotions() {
        val d = MotionDetector(sensitivity = 0.5f)
        val res = feed(d, 120) { f, g ->
            for (i in g.indices) g[i] = 128f + noise(i, f, 8f)
        }
        assertTrue(res.none { it.motion })
        assertFalse("lit noisy scene is not 'covered'", res.last().covered)
    }

    @Test
    fun movingBlockMotionsWithinFewFrames() {
        val d = MotionDetector(sensitivity = 0.5f)
        var motionAt = -1
        val res = feed(d, 30) { f, g ->
            for (i in g.indices) g[i] = 128f + noise(i, f, 2f)
            // Bounce left-right so the "person" stays in frame for all 30 s.
            val bx = 6 + (if ((f / 12) % 2 == 0) f % 12 else 11 - f % 12) * 3
            stampBlock(g, bx, 20, 12, 210f)
            if (motionAt < 0 && d.lastMotion()) motionAt = f
        }
        assertTrue("no motion for a moving block", res.last().motion)
        assertTrue("motion took too long: frame $motionAt", motionAt in 0..8)
    }

    @Test
    fun motionEndsWhenTheBlockStopsAndLeaves() {
        val d = MotionDetector(sensitivity = 0.5f)
        feed(d, 20) { f, g ->
            for (i in g.indices) g[i] = 128f + noise(i, f, 2f)
            stampBlock(g, 6 + f * 3, 20, 12, 210f)
        }
        assertTrue(d.lastMotion())
        // The person walks out of frame; the scene is empty again.
        val res = feed(d, 40, startMs = 20 * frameMs) { f, g ->
            for (i in g.indices) g[i] = 128f + noise(i + 7, f, 2f)
        }
        assertFalse("motion stuck after the scene emptied", res.last().motion)
    }

    @Test
    fun slowLightRampIsNotMotion() {
        // Sunset / lamp on: every cell drifts together (+2 gray per frame).
        val d = MotionDetector(sensitivity = 0.5f)
        val res = feed(d, 100) { f, g ->
            val base = (60 + 2 * f).coerceAtMost(235)
            for (i in g.indices) g[i] = base + noise(i, f, 3f)
            stampBlock(g, 30, 20, 14, base + 45f) // static structure
        }
        assertTrue("slow light ramp read as motion", res.none { it.motion })
        assertFalse(res.last().covered)
    }

    @Test
    fun darkFlatStreamDeclaresCoveredAndStaysStill() {
        val d = MotionDetector(sensitivity = 0.5f)
        val res = feed(d, 24) { _, g -> for (i in g.indices) g[i] = 0f }
        assertFalse(res.first().covered)
        assertTrue("closed shutter never declared", res.last().covered)
        assertTrue(res.none { it.motion })
        // Reopening must NOT explode into a false motion burst:
        val open = feed(d, 6, startMs = 24 * frameMs) { f, g ->
            for (i in g.indices) g[i] = 128f + noise(i, f + 900, 6f)
            stampBlock(g, 40, 20, 12, 200f)
        }
        assertFalse("false motion right after uncover", open.first().motion)
        assertFalse("uncover not recognised", open.last().covered)
    }

    @Test
    fun darkNoisyNightStillSeesMotion() {
        // Night without light: mean 25, strong sensor noise — the adaptive
        // per-cell floor must still catch a moving visitor.
        val d = MotionDetector(sensitivity = 0.6f)
        feed(d, 10) { f, g ->
            for (i in g.indices) g[i] = 25f + noise(i, f, 6f)
        }
        val res = feed(d, 12, startMs = 10 * frameMs) { f, g ->
            for (i in g.indices) g[i] = 25f + noise(i, f, 6f)
            stampBlock(g, 10 + f * 3, 20, 12, 95f)
        }
        assertTrue("night motion missed", res.any { it.motion })
    }

    @Test
    fun sensitivityMovesTheThreshold() {
        // The same tiny mover: invisible at low sensitivity, visible at high
        // (the knob the Settings row exposes).
        val low = MotionDetector(sensitivity = 0.0f)
        val high = MotionDetector(sensitivity = 1.0f)
        val gen: (Int, FloatArray) -> Unit = { f, g ->
            for (i in g.indices) g[i] = 128f + noise(i, f, 2f)
            if (f >= 3) stampBlock(g, (f - 3) * 3 % 60, 20, 6, 210f)
        }
        val rLow = feed(low, 40, gen = gen)
        val rHigh = feed(high, 40, gen = gen)
        assertTrue("low sensitivity saw motion in the flicker", rLow.none { it.motion })
        assertTrue("high sensitivity missed the small mover", rHigh.any { it.motion })
    }

    private fun stampBlock(g: FloatArray, x0: Int, y0: Int, size: Int, v: Float) {
        for (dy in 0 until size) {
            val y = y0 + dy
            if (y !in 0 until h) continue
            for (dx in 0 until size) {
                val x = x0 + dx
                if (x in 0 until w) g[y * w + x] = v
            }
        }
    }

    /** The scene stats the shutter verdict rides on are sane. */
    @Test
    fun sceneStatsAreReported() {
        val d = MotionDetector()
        val grid = FloatArray(w * h) { 100f }
        d.onFrame(grid, 0)
        grid[0] = 200f
        val r = d.onFrame(grid, frameMs)
        assertEquals(100f, r.meanLuma, 1f)
        assertTrue(abs(r.score) >= 0f)
    }
}
