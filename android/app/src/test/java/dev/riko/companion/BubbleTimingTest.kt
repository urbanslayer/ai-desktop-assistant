package dev.riko.companion

import org.junit.Assert.assertEquals
import org.junit.Test

/** Bubble lifetime numbers, exactly as the owner specified (A3 review). */
class BubbleTimingTest {

    @Test
    fun `spoken line hides 6 s after the clip ended`() {
        assertEquals(6_000L, BubbleTiming.AFTER_VOICE_MS)
    }

    @Test
    fun `text-only line waits 4 s plus 60 ms per character`() {
        // "Jahoda, reporting for duty!" = 27 chars → 4000 + 27*60 = 5620
        assertEquals(5_620L, BubbleTiming.textOnlyDelayMs("Jahoda, reporting for duty!"))
        assertEquals(4_000L, BubbleTiming.textOnlyDelayMs(""))
        assertEquals(4_060L, BubbleTiming.textOnlyDelayMs("a"))
    }

    @Test
    fun `text-only wait is capped at 20 s`() {
        // 266 chars: 4000 + 266*60 = 19960 ms — one char under the cap
        assertEquals(19_960L, BubbleTiming.textOnlyDelayMs("x".repeat(266)))
        // 267 chars would be 20020 → capped at 20000
        assertEquals(BubbleTiming.TEXT_MAX_MS, BubbleTiming.textOnlyDelayMs("x".repeat(267)))
        assertEquals(BubbleTiming.TEXT_MAX_MS, BubbleTiming.textOnlyDelayMs("x".repeat(10_000)))
    }
}
