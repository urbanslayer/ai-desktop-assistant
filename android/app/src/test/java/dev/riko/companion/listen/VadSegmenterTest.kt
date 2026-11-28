package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.ceil

/**
 * VAD state machine with a fake frame source: threshold open, min speech,
 * silence end + tail overhang drop, pre-roll, the never-enough-speech
 * abort, hysteresis through dips, the hard cap (riko/vad.py rules; 32 ms
 * windows, 512 samples @ 16 kHz).
 */
class VadSegmenterTest {

    private val frame = ShortArray(Vad.FRAME_SAMPLES) { 100 }

    private fun seg(
        threshold: Double = 0.5,
        minSpeechMs: Double = 200.0,
        silenceMs: Double = 800.0,
        preRollMs: Double = 300.0,
        maxSeconds: Double = 30.0,
        minVoicedMs: Double = 500.0,
    ) = Segmenter(threshold, minSpeechMs, silenceMs, preRollMs, maxSeconds, minVoicedMs)

    private fun run(s: Segmenter, probs: List<Double>): SegmentEnd? {
        var last: SegmentEnd? = null
        for (p in probs) s.push(frame, p)?.let { last = it }
        return last
    }

    @Test
    fun `opens on threshold closes after silence with audio`() {
        val s = seg()
        // 5 silence + 20 speech + 30 silence (> 800 ms)
        val end = run(s, List(5) { 0.1 } + List(20) { 0.9 } + List(30) { 0.1 })
        assertNotNull(end)
        assertNotNull(end!!.audio)
        assertTrue("voiced ${end.voicedSeconds}", end.voicedSeconds in 0.55..0.70)
        // pre-roll (~10 windows) + speech + kept tail (~16 windows after the
        // 500 ms overhang drop) — never the full 30-window silence run
        val frames = end.audio!!.size / Vad.FRAME_SAMPLES
        assertTrue("frames $frames", frames in 35..55)
    }

    @Test
    fun `preroll reaches into audio before the opening frame`() {
        // long silence before the speech: the ring must be full when it opens
        val end = run(seg(), List(30) { 0.2 } + List(20) { 0.9 } + List(30) { 0.1 })
        assertNotNull(end)
        val frames = end!!.audio!!.size / Vad.FRAME_SAMPLES
        // speech alone is 20 windows; pre-roll + tail push it well past that
        assertTrue("frames $frames", frames >= 20 + 10)
    }

    @Test
    fun `blip below min voiced closes with null audio`() {
        val s = seg()
        // 8 frames speech (past minSpeech=7 so it opens) then long silence
        val end = run(s, List(8) { 0.9 } + List(30) { 0.1 })
        assertNotNull(end)
        assertNull(end!!.audio)   // ~256 ms voiced < 500 ms minVoiced
        assertTrue(end.voicedSeconds < 0.5)
    }

    @Test
    fun `never reaching min speech aborts silently`() {
        val s = seg()
        // 3 speech frames (below minSpeech) then > max-silence: no emit ever
        val end = run(s, List(3) { 0.9 } + List(950) { 0.05 })
        assertNull(end)
        // and a real utterance AFTER the abort still segments cleanly
        val end2 = run(s, List(20) { 0.9 } + List(30) { 0.1 })
        assertNotNull(end2)
        assertNotNull(end2!!.audio)
    }

    @Test
    fun `hysteresis - dips reset the silence countdown`() {
        val s = seg()
        val probs = ArrayList<Double>()
        repeat(20) { probs += 0.9; probs += 0.1 }   // 20 voiced + 20 dips
        probs += List(30) { 0.1 }                   // real end-silence
        val end = run(s, probs)
        assertNotNull(end)
        assertTrue(end!!.voicedSeconds in 0.58..0.65)  // 19 scored speech windows
        assertNotNull(end.audio)
    }

    @Test
    fun `hard cap closes a rambling segment`() {
        val s = seg(maxSeconds = 2.0)
        val end = run(s, List(200) { 0.9 })   // 6.4 s of speech
        assertNotNull(end)
        assertNotNull(end!!.audio)
        val capFrames = ceil(2.0 * 1000 / Vad.FRAME_MS).toInt()
        assertTrue(end.seconds <= capFrames * Vad.FRAME_MS / 1000.0 + 0.04)
        // after the cap the machine is ready for the next utterance
        val end2 = run(s, List(20) { 0.9 } + List(30) { 0.1 })
        assertNotNull(end2)
    }

    @Test
    fun `reset drops the open segment and the ring`() {
        val s = seg()
        List(10) { 0.9 }.forEach { s.push(frame, it) }   // mid-segment
        s.reset()
        val end = run(s, List(30) { 0.1 })
        assertNull(end)   // nothing was open to close
    }
}
