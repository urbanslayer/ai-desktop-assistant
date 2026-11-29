package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * A7 detection state machine on FAKE score streams: threshold 0.5,
 * patience 2, 2 s refractory, per-persona heads, and the fire of another
 * persona's head (docs/ANDROID.md A7 decisions).
 */
class WakeDetectorTest {

    private var now = 1000L
    private fun detector(
        heads: List<String>,
        threshold: Float = 0.5f,
        patience: Int = 2,
        refractoryMs: Long = 2_000,
    ) = WakeDetector(heads, threshold, patience = patience,
                     refractoryMs = refractoryMs, nowMs = { now })

    private fun feed(d: WakeDetector, scores: Map<String, Float>): String? = d.update(scores)

    @Test
    fun `two consecutive chunks over threshold fire - an isolated spike does not`() {
        val d = detector(listOf("a"))
        val lows = mapOf("a" to 0.1f)
        val highs = mapOf("a" to 0.9f)
        repeat(6) { assertNull("warm-up must stay silent", feed(d, lows)) }
        // one hot chunk (patience 2): previous chunk was low -> no fire
        assertNull(feed(d, highs))
        // second consecutive hot chunk -> fire
        assertEquals("a", feed(d, highs))
        // isolated spike after lows: warm-up done, but the neighbour is low
        val d2 = detector(listOf("a"))
        repeat(10) { feed(d2, lows) }
        assertNull(feed(d2, highs))
        assertNull(feed(d2, lows))
    }

    @Test
    fun `scores below threshold never fire however long they run`() {
        val d = detector(listOf("a"))
        repeat(30) { assertNull(feed(d, mapOf("a" to 0.49f))) }
    }

    @Test
    fun `refractory swallows refires for two seconds then a new fire is allowed`() {
        val d = detector(listOf("a"))
        val highs = mapOf("a" to 0.9f)
        repeat(5) { feed(d, mapOf("a" to 0.1f)) }
        feed(d, highs)
        assertEquals("a", feed(d, highs))                 // fire at t=now
        repeat(15) {                                      // 1.5 s of hot audio
            now += 100
            assertNull("refire suppressed at +$now", feed(d, highs))
        }
        now += 600                                        // now past the refractory
        assertNull(feed(d, mapOf("a" to 0.1f)))           // cool for the patience window
        assertNull(feed(d, highs))                        // patience neighbour still low
        assertEquals("a", feed(d, highs))                 // fires again past the refractory
    }

    @Test
    fun `the refractory is shared - persona b cannot fire right after persona a`() {
        val d = detector(listOf("a", "b"))
        repeat(6) { feed(d, mapOf("a" to 0.1f, "b" to 0.1f)) }
        feed(d, mapOf("a" to 0.9f, "b" to 0.1f))
        assertEquals("a", feed(d, mapOf("a" to 0.9f, "b" to 0.1f)))
        // b hot immediately after a's fire: suppressed by the shared refractory
        feed(d, mapOf("a" to 0.1f, "b" to 0.9f))
        assertNull(feed(d, mapOf("a" to 0.1f, "b" to 0.9f)))
        now += 2_000
        // b's raw patience already bootstrap-during the refractory, so b
        // wins the very first chunk past it — and re-arms the refractory.
        assertEquals("b", feed(d, mapOf("a" to 0.1f, "b" to 0.9f)))
        assertNull(feed(d, mapOf("a" to 0.1f, "b" to 0.9f)))
    }

    @Test
    fun `the strongest head wins one chunk`() {
        val d = detector(listOf("a", "b", "c"))
        repeat(6) { feed(d, mapOf("a" to 0.1f, "b" to 0.1f, "c" to 0.1f)) }
        feed(d, mapOf("a" to 0.7f, "b" to 0.95f, "c" to 0.2f))
        assertEquals("b", feed(d, mapOf("a" to 0.7f, "b" to 0.95f, "c" to 0.2f)))
    }

    @Test
    fun `reset restarts the warm-up like Model_reset`() {
        val d = detector(listOf("a"))
        val highs = mapOf("a" to 0.9f)
        repeat(6) { feed(d, mapOf("a" to 0.1f)) }
        feed(d, highs)
        assertEquals("a", feed(d, highs))
        now += 3_000
        d.reset()
        // warm-up again: the first 5 hot chunks stay silent, the 6th fires
        repeat(5) { assertNull("warm-up after reset", feed(d, highs)) }
        assertEquals("a", feed(d, highs))
    }

    @Test
    fun `raw buffer caps at 30 chunks like the reference deque`() {
        val d = detector(listOf("a"))
        repeat(100) { feed(d, mapOf("a" to 0.1f)) }
        // detector still functional after the cap
        feed(d, mapOf("a" to 0.9f))
        assertEquals("a", feed(d, mapOf("a" to 0.9f)))
    }

    // ── A7b: per-persona thresholds that ship with the heads ──────────

    @Test
    fun `per-head threshold overrides the global one`() {
        val d = WakeDetector(
            listOf("a", "b"), threshold = 0.5f,
            thresholds = mapOf("a" to 0.3f), nowMs = { now },
        )
        val hot = mapOf("a" to 0.35f, "b" to 0.35f)
        // 5 hot chunks: warm-up keeps them silent, patience lands on the 6th
        repeat(5) { assertNull("warm-up must stay silent", feed(d, hot)) }
        // 0.35 >= a's 0.3 (warm-up done, patience neighbour hot) but < b's 0.5
        assertEquals("a", feed(d, hot))
        // b alone with the same stream never fires
        val b = WakeDetector(
            listOf("b"), threshold = 0.5f,
            thresholds = mapOf("a" to 0.3f), nowMs = { now },
        )
        repeat(30) { assertNull("b keeps the global 0.5", feed(b, hot)) }
    }

    @Test
    fun `patience uses the head's own threshold`() {
        val d = WakeDetector(
            listOf("a"), threshold = 0.5f,
            thresholds = mapOf("a" to 0.4f), nowMs = { now },
        )
        repeat(6) { feed(d, mapOf("a" to 0.1f)) }
        // the patience neighbour at 0.45 passes a's 0.4 but not the global 0.5
        assertNull(feed(d, mapOf("a" to 0.45f)))
        assertEquals("a", feed(d, mapOf("a" to 0.45f)))
    }

    @Test
    fun `effectiveThreshold prefers hub threshold and applies the offset`() {
        // hub threshold present: base = hub value, offset shifts it
        assertEquals(0.4f, WakeDetector.effectiveThreshold(0.45f, 0.5f, -0.05f), 1e-6f)
        assertEquals(0.5f, WakeDetector.effectiveThreshold(0.45f, 0.6f, 0.05f), 1e-6f)
        // hub threshold absent: fallback base + offset
        assertEquals(0.45f, WakeDetector.effectiveThreshold(null, 0.5f, -0.05f), 1e-6f)
        // clamp to [0.2, 0.9]
        assertEquals(0.2f, WakeDetector.effectiveThreshold(0.3f, 0.5f, -0.2f), 1e-6f)
        assertEquals(0.9f, WakeDetector.effectiveThreshold(0.8f, 0.5f, 0.2f), 1e-6f)
    }
}
