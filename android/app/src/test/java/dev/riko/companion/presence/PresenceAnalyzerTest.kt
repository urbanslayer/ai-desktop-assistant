package dev.riko.companion.presence

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.lang.reflect.Method
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * A5 analyzer contract: ≤ 4 fps processing budget, and the privacy rule of
 * docs/ANDROID.md — "No image ever leaves the device or is stored": the
 * analyzer's whole public surface is scalars; nothing image-shaped (bytes,
 * buffers, bitmaps, even the float grid) is retained, returned or forwarded.
 */
class PresenceAnalyzerTest {

    private var now = 0L
    private val clock = { now }
    private val w = 160
    private val h = 120

    private fun luma(v: (x: Int, y: Int) -> Int): ByteBuffer {
        val buf = ByteBuffer.allocate(w * h).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until w * h) buf.put(i, v(i % w, i / w).coerceIn(0, 255).toByte())
        return buf
    }

    @Test
    fun throttleCapsAtFourFps() {
        val a = PresenceAnalyzer(clock = clock)
        // 20 fps of camera callbacks over 5 seconds: only every 4th runs.
        var processed = 0
        for (f in 0 until 100) {
            now = f * 50L
            if (a.onLuma(w, h, w, luma { _, _ -> 120 })) processed += 1
        }
        assertEquals("expected 4 fps over 5 s", 20, processed)
        assertEquals(20L, a.processedFrames)
    }

    @Test
    fun exactlyFourFpsPasses() {
        val a = PresenceAnalyzer(clock = clock)
        var processed = 0
        for (f in 0 until 20) {
            now = f * 250L
            if (a.onLuma(w, h, w, luma { _, _ -> 120 })) processed += 1
        }
        assertEquals(20, processed) // first frame + one every 250 ms
    }

    @Test
    fun rowStrideIsHonoured() {
        // Camera2 pads rows: rowStride (200) > width (160). A block sweeping
        // the left half of the plane must downsample to a block sweeping the
        // left of the grid: motion, and a score sized like the block
        // (a sheared read would change nearly every cell every frame).
        val a = PresenceAnalyzer(clock = clock).apply { sensitivity = 0.6f }
        val stride = 200
        fun plane(f: Int): ByteBuffer {
            val buf = ByteBuffer.allocate(stride * h)
            for (y in 0 until h) for (x in 0 until stride) {
                val inBlock = x in (20 + 16 * f) until (60 + 16 * f) && y in 20 until 60
                buf.put(y * stride + x, (if (inBlock) 220 else 40).toByte())
            }
            return buf
        }
        now = 0
        a.onLuma(w, h, stride, plane(0)) // prime
        var motionAt = -1
        for (f in 1 until 12) {
            now = f * 250L
            a.onLuma(w, h, stride, plane(f))
            if (motionAt < 0 && a.lastMotion()) motionAt = f
        }
        assertTrue("padded-plane downsample lost the motion", a.lastMotion())
        assertTrue("motion too late: $motionAt", motionAt in 0..8)
        assertTrue("score too big for a block scene (sheared read?)", a.lastScore() < 0.35f)
    }

    @Test
    fun verdictsAreTheOnlyOutputs_privacySurface() {
        // Reflection gate for "no bitmap/byte path leaves the analyzer":
        // every public method takes/returns only scalars, Unit or Result;
        // the two transient image IN-parameters (camera buffer / float grid)
        // must never be returned, and no public field is image-shaped.
        val banned = setOf(
            "[B", // ByteArray
            "[F", "[I", "[S", // primitive arrays
            "android.graphics.Bitmap",
            "java.nio.ByteBuffer",
        )
        val transientIn = mapOf(
            PresenceAnalyzer::class.java.name to mapOf(
                "onLuma" to "java.nio.ByteBuffer",
            ),
            MotionDetector::class.java.name to mapOf(
                "onFrame" to "[F",
            ),
        )
        for (klass in listOf(PresenceAnalyzer::class.java, MotionDetector::class.java)) {
            val allowed = transientIn.getValue(klass.name)
            val methods = klass.declaredMethods.filter {
                !it.isSynthetic && java.lang.reflect.Modifier.isPublic(it.modifiers)
            }
            for (m in methods) {
                val exempt = allowed[m.name]
                if (exempt != null) {
                    assertTrue(
                        "${m.name} must keep its transient $exempt parameter",
                        m.parameterTypes.any { it.name == exempt },
                    )
                    assertFalse(
                        "${m.name} must not RETURN the transient input",
                        m.returnType.name == exempt,
                    )
                }
                assertFalse(
                    "${klass.simpleName}.${m.name} leaks ${m.returnType}",
                    banned.contains(m.returnType.name) ||
                        // arrays of objects too (e.g. ByteArray[]/Bitmap[])
                        (m.returnType.isArray && banned.contains(m.returnType.componentType?.name)),
                )
                for (p in m.parameterTypes) {
                    if (exempt != null && p.name == exempt) continue
                    assertFalse("${klass.simpleName}.${m.name} takes $p", banned.contains(p.name))
                }
            }
            for (f in klass.declaredFields) {
                if (!java.lang.reflect.Modifier.isPublic(f.modifiers)) continue
                assertFalse("${klass.simpleName}.${f.name} is image-shaped", banned.contains(f.type.name))
            }
        }
    }

    /** The buffer may be recycled the moment onLuma returns. */
    @Test
    fun inputBufferIsNotRetained() {
        val a = PresenceAnalyzer(clock = clock)
        val buf = luma { _, _ -> 90 }
        now = 0
        a.onLuma(w, h, w, buf)
        // Wipe + reuse the same memory; verdicts keep working on scalars.
        for (i in 0 until buf.limit()) buf.put(i, 5)
        now = 250
        assertTrue(a.onLuma(w, h, w, buf))
        now = 500
        assertTrue(a.onLuma(w, h, w, buf))
        assertFalse(a.lastCovered()) // dark, but only for 500 ms — no verdict yet
    }

    @Test
    fun resetClearsVerdicts() {
        val a = PresenceAnalyzer(clock = clock).apply { sensitivity = 0.6f }
        fun plane(f: Int): ByteBuffer {
            val buf = ByteBuffer.allocate(w * h)
            for (i in 0 until w * h) {
                val x = i % w
                val y = i / w
                val inBlock = x in (20 + 16 * f) until (60 + 16 * f) && y in 20 until 60
                buf.put(i, (if (inBlock) 220 else 100).toByte())
            }
            return buf
        }
        for (f in 0 until 10) {
            now = f * 250L
            a.onLuma(w, h, w, plane(f))
        }
        assertTrue(a.lastMotion())
        a.reset()
        assertFalse(a.lastMotion())
        assertEquals(0L, a.processedFrames)
    }
}
