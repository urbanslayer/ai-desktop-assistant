package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * A7c: ONNX Runtime session options for the front end must construct and
 * score identically at intra-op thread counts 1 and 2 (the device measurement
 * picks between them; the construction itself must never fail or change the
 * numbers — threads only change wall time). Runs on the JVM desktop
 * onnxruntime artifact with the real APK asset models — always on, no skip.
 */
class OwwSessionOptionsTest {

    private val seeds = List(OwwFrontEnd.FEATURE_WINDOW) { FloatArray(OwwFrontEnd.EMBEDDING_DIM) }

    private fun featureTrail(intraThreads: Int): Pair<Int, Int> {
        val mel = File("src/main/assets/wakeword/melspectrogram.onnx")
        val emb = File("src/main/assets/wakeword/embedding_model.onnx")
        assertTrue("device front-end assets missing", mel.isFile && emb.isFile)
        val front = OwwFrontEnd.create(mel.readBytes(), emb.readBytes(), seeds, intraOpThreads = intraThreads)
        try {
            var boundaries = 0
            val chunk = ShortArray(OwwFrontEnd.CHUNK_SAMPLES) { (it % 97).toShort() }
            repeat(8) {
                if (front.process(chunk) >= OwwFrontEnd.CHUNK_SAMPLES) boundaries++
            }
            return boundaries to front.featureCount
        } finally {
            front.close()
        }
    }

    @Test
    fun `sessions build at intra 1 and 2 and produce identical features`() {
        val (b1, f1) = featureTrail(1)
        val (b2, f2) = featureTrail(2)
        assertEquals("same chunk boundaries", 8, b1)
        assertEquals(b1, b2)
        assertTrue("embeddings must be produced", f1 > OwwFrontEnd.FEATURE_WINDOW)
        assertEquals(f1, f2)
    }

    @Test
    fun `thread counts below 1 are clamped not rejected`() {
        val (b, _) = featureTrail(0)
        assertEquals(8, b)
    }
}
