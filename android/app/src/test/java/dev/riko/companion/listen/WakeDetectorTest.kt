package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A7 detection state machine on FAKE score streams: threshold 0.5,
 * patience (A7f default 1 = single frame; the helper keeps 2 where the
 * test is about patience), 2 s refractory, per-persona heads, and the
 * fire of another persona's head (docs/ANDROID.md A7 decisions).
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
            thresholds = mapOf("a" to 0.4f), patience = 2, nowMs = { now },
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

    // ── A7f BUG 2 (owner log 16:56:48.489: window max jahoda=0.70/0.52,
    //    no fire, no line): single-frame patience + suppression reasons ──

    @Test
    fun `default patience is one frame - the owners isolated peak fires`() {
        assertEquals(1, WakeDetector.DEFAULT_PATIENCE)
        // warm-up passes (6 low chunks), then the task's stream [0.1, 0.70, 0.2]
        val d = WakeDetector(listOf("jahoda"), threshold = 0.52f, nowMs = { now })
        val stream = listOf(0.1f, 0.1f, 0.1f, 0.1f, 0.1f, 0.1f, 0.1f, 0.70f, 0.2f)
        val fired = stream.map { d.update(mapOf("jahoda" to it)) }
        assertEquals(
            "the isolated 0.70 over the 0.52 threshold must fire, the 0.2 after it must not",
            listOf<String?>(null, null, null, null, null, null, null, "jahoda", null),
            fired,
        )
    }

    @Test
    fun `a patience-suppressed above-threshold score reports its reason`() {
        val d = detector(listOf("a"), patience = 2)   // explicit 2: noisier placement
        val seen = mutableListOf<Triple<String, Float, String>>()
        d.onSuppression = { p, s, r -> seen += Triple(p, s, r) }
        repeat(6) { feed(d, mapOf("a" to 0.1f)) }
        assertNull("isolated peak still needs the neighbour (patience 2)", feed(d, mapOf("a" to 0.9f)))
        assertEquals(1, seen.size)
        assertEquals("a", seen[0].first)
        assertEquals(0.9f, seen[0].second, 1e-6f)
        assertTrue("reason=${seen[0].third}", seen[0].third.startsWith("patience"))
        // and with the neighbour hot it fires, no further report
        assertEquals("a", feed(d, mapOf("a" to 0.9f)))
        assertEquals(1, seen.size)
    }

    @Test
    fun `a refractory-suppressed refire reports its reason once`() {
        val d = detector(listOf("a"), patience = 1)   // single-frame, like the device default
        val seen = mutableListOf<Triple<String, Float, String>>()
        d.onSuppression = { p, s, r -> seen += Triple(p, s, r) }
        repeat(6) { feed(d, mapOf("a" to 0.1f)) }
        assertEquals("a", feed(d, mapOf("a" to 0.9f)))
        now += 100
        assertNull(feed(d, mapOf("a" to 0.95f)))      // refractory
        assertTrue("reason=${seen.firstOrNull()?.third}", seen[0].third.startsWith("refractory"))
        repeat(8) { now += 100; assertNull(feed(d, mapOf("a" to 0.9f))) }
        assertEquals("rate-limited: one line per refractory window", 1, seen.size)
    }

    @Test
    fun `a warm-up above-threshold chunk reports the warm-up reason`() {
        val d = detector(listOf("a"))
        val seen = mutableListOf<Triple<String, Float, String>>()
        d.onSuppression = { p, s, r -> seen += Triple(p, s, r) }
        assertNull("warm-up keeps it silent", feed(d, mapOf("a" to 0.9f)))
        assertEquals(1, seen.size)
        assertTrue("reason=${seen[0].third}", seen[0].third.startsWith("warm-up"))
    }
}
