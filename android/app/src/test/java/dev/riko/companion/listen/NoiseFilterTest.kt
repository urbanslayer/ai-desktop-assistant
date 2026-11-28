package dev.riko.companion.listen

import dev.riko.companion.asr.AsrClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * Noise-filter decision table, ported from the riko/asr.py
 * vad_noise_reason rules (docs/ANDROID.md A2: evidence, never a phrase
 * blocklist — "Thank you." is a real sentence).
 */
class NoiseFilterTest {

    private fun seg(ns: Double?, logp: Double?, cr: Double?) =
        AsrClient.Segment(ns, logp, cr)

    private val good = seg(0.1, -0.3, 1.2)

    @Test
    fun `empty transcripts drop before anything else`() {
        assertEquals("no words", NoiseFilter.reason("", listOf(good), 1.0, 0.9))
        assertEquals("no words", NoiseFilter.reason(null, listOf(good), 1.0, 0.9))
        assertEquals("punctuation only", NoiseFilter.reason("...", listOf(good), 1.0, 0.9))
    }

    @Test
    fun `healthy metrics accept - real short phrases survive`() {
        assertNull(NoiseFilter.reason("Thank you.", listOf(good), 0.8, 0.95))
        assertNull(NoiseFilter.reason("ok.", listOf(good), 0.5, 0.65))
        // meanProb == 0.0 (no Silero evidence supplied) must NOT drop:
        assertNull(NoiseFilter.reason("turn off the lamp", listOf(good), 0.0, 0.0))
    }

    @Test
    fun `whisper no-speech consensus drops`() {
        val a = seg(0.7, -1.5, 1.0)
        val b = seg(0.9, -2.0, 1.1)
        assertEquals(
            "whisper says non-speech",
            NoiseFilter.reason("hmm hmm", listOf(a, b), 0.8, 0.9),
        )
        // only when EVERY segment agrees; one sane segment saves it
        assertNull(NoiseFilter.reason("hmm hmm", listOf(a, good), 0.8, 0.9))
        // high no_speech but confident logprob: not the no-speech shape
        assertNull(NoiseFilter.reason("hmm hmm", listOf(seg(0.9, -0.5, 1.0)), 0.8, 0.9))
    }

    @Test
    fun `compression ratio filler drops`() {
        val rambly = seg(0.1, -0.3, 2.9)
        assertNotNull(NoiseFilter.reason("blah blah blah blah", listOf(rambly), 0.8, 0.9))
        assertNull(NoiseFilter.reason("normal sentence shape", listOf(good), 0.8, 0.9))
    }

    @Test
    fun `weak silero evidence drops when metrics are present`() {
        assertEquals(
            true,
            NoiseFilter.reason("barely there", listOf(good), 0.8, 0.45)
                ?.startsWith("weak silero evidence"),
        )
        assertNull(NoiseFilter.reason("clearly spoken", listOf(good), 0.8, 0.75))
    }

    @Test
    fun `old server without metrics - silero must vouch strictly`() {
        // enough voiced AND high mean prob: accept
        assertNull(NoiseFilter.reason("hello there", emptyList(), 0.5, 0.8))
        assertNull(NoiseFilter.reason("hello there", emptyList(), 0.4, 0.7))
        // too little voiced: drop
        assertNotNull(NoiseFilter.reason("hm", emptyList(), 0.3, 0.9))
        // voiced but weak VAD evidence: drop (0.7, not 0.6 — stricter)
        assertNotNull(NoiseFilter.reason("hm hm hm hm hm hm", emptyList(), 0.8, 0.65))
    }

    @Test
    fun `segments with missing fields are skipped not trusted`() {
        // every usable segment says no-speech -> drop even with a partial row
        val rows = listOf(seg(0.8, -1.5, 1.0), seg(null, null, null))
        assertEquals("whisper says non-speech", NoiseFilter.reason("hmm", rows, 0.8, 0.9))
        // ONLY partial rows -> fall through to the strict Silero path
        assertNotNull(NoiseFilter.reason("hmm", listOf(seg(0.8, null, 1.0)), 0.1, 0.9))
        assertNull(NoiseFilter.reason("clear words", listOf(seg(0.8, null, 1.0)), 0.6, 0.9))
    }
}
