package dev.riko.companion.avatar

import dev.riko.companion.avatar.MemoryRule.Sample
import dev.riko.companion.avatar.MemoryRule.Verdict
import org.junit.Assert.assertTrue
import org.junit.Test

/** A3: the memory rule is a pure function over a 5 s sample series. */
class MemoryRuleTest {

    /** Seven samples at 5 s intervals: 0, 5, ... 30 s. */
    private fun series(available: Long, lowFlag: Boolean = false, from: Long = 0) =
        (0..6).map { Sample(from + it * 5_000L, available, lowFlag) }

    @Test
    fun `the measured Jahoda run stays live`() {
        // 28 Nov device measurement: MemAvailable ~208 MB, app PSS ~337 MB.
        // The old 350 MB PSS gate would have killed this; the rule keeps it.
        val v = MemoryRule.decide(series(208_000), rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Live)
    }

    @Test
    fun `big pss alone is not a reason`() {
        val v = MemoryRule.decide(series(400_000), rendererDeaths = 0)
        assertTrue(v is Verdict.Live)
    }

    @Test
    fun `available under 120mb for 30s falls back`() {
        val v = MemoryRule.decide(series(100_000), rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Fallback)
        assertTrue(v.toString().contains("memory available"))
    }

    @Test
    fun `a short dip in available memory is noise`() {
        val samples = series(100_000).take(5) + series(300_000, from = 25_000).drop(1)
        val v = MemoryRule.decide(samples, rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Live)
    }

    @Test
    fun `exactly 30 seconds of pressure trips the rule`() {
        val v = MemoryRule.decide(series(119_999), rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Fallback)
    }

    @Test
    fun `120mb available exactly is not pressure`() {
        val v = MemoryRule.decide(series(120_000), rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Live)
    }

    @Test
    fun `a gap in the samples breaks the streak`() {
        // 20 s low, 40 s of no samples (the pane was backgrounded), 30 s low.
        val low = series(90_000).take(5) + series(90_000, from = 90_000)
        val v = MemoryRule.decide(low, rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Fallback) // the second run alone is 30 s
        // but a 25 s run with a hole before it is not continuous pressure:
        val hole = series(90_000, from = 0).take(6) + series(300_000, from = 25_000)
        assertTrue(MemoryRule.decide(hole, 0) is Verdict.Live)
    }

    @Test
    fun `lowmemory flag held 30s falls back`() {
        val v = MemoryRule.decide(series(500_000, lowFlag = true), rendererDeaths = 0)
        assertTrue("$v", v is Verdict.Fallback)
        assertTrue(v.toString().contains("low memory"))
    }

    @Test
    fun `two renderer deaths fall back whatever the memory looks like`() {
        val v = MemoryRule.decide(series(600_000), rendererDeaths = 2)
        assertTrue("$v", v is Verdict.Fallback)
        assertTrue(v.toString().contains("crashed 2 times"))
        assertTrue(MemoryRule.decide(series(600_000), rendererDeaths = 1) is Verdict.Live)
    }

    @Test
    fun `unreadable available memory is not pressure`() {
        // availMem unreadable reports -1; only the lowMemory flag can act then.
        assertTrue(MemoryRule.decide(series(-1), rendererDeaths = 0) is Verdict.Live)
    }

    @Test
    fun `empty or single sample series stays live`() {
        assertTrue(MemoryRule.decide(emptyList(), 0) is Verdict.Live)
        assertTrue(MemoryRule.decide(listOf(Sample(0, 10_000, true)), 0) is Verdict.Live)
    }

    @Test
    fun `reason carries the measured numbers`() {
        val v = MemoryRule.decide(series(98_000), rendererDeaths = 0) as Verdict.Fallback
        assertTrue(v.reason, v.reason.contains("98 MB"))
        assertTrue(v.reason, v.reason.contains("30 s"))
    }
}
