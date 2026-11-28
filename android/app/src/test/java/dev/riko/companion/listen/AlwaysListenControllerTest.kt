package dev.riko.companion.listen

import dev.riko.companion.audio.FrameSource
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Always-listen controller with a fake frame source: source routing (ptt is
 * never vad), echo hold with a warm mic + primed resume, mic-muted
 * detection on digital silence, dead-mic reporting, and the rule that only
 * the reader thread ever touches the stream/scorer.
 */
class AlwaysListenControllerTest {

    private class FakeSource : FrameSource {
        var listener: FrameSource.Listener? = null
        var live = false
        var opens = 0
        val violations = mutableListOf<String>()

        override fun start(listener: FrameSource.Listener) {
            if (live) throw IllegalStateException("mic already open")
            live = true
            opens++
            this.listener = listener
        }

        override fun stop() {
            listener = null
            live = false
        }

        /** Simulates the mic reader thread delivering one 512-sample frame. */
        fun frame(f: ShortArray) {
            if (!live) {
                violations += "frame delivered while stopped"
                return
            }
            listener!!.onFrame(f)
        }
    }

    /** Scorer answering by frame loudness; flags off-reader-thread use. */
    private class ScriptScorer : FrameScorer {
        var loudAreSpeech = true
        var calls = 0
        var resets = 0
        var readerThread: Thread? = null
        val offThread = mutableListOf<String>()

        override fun prob(frame: ShortArray): Float {
            val t = Thread.currentThread()
            if (readerThread == null) readerThread = t
            else if (t != readerThread) offThread += t.name
            calls++
            val loud = frame.any { it.toInt() > 100 }
            return if (loud == loudAreSpeech) 0.9f else 0.05f
        }

        override fun reset() {
            resets++
        }
    }

    private class Recorder : ListenController.Callback {
        val clips = mutableListOf<Triple<String, Double, Double>>()   // source, voiced, mean
        val pttBytes = mutableListOf<ByteArray>()
        val mutes = mutableListOf<Boolean>()
        var micError: String? = null

        override fun onClip(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) {
            clips += Triple(source, voicedSeconds, meanProb)
            if (source == "ptt") pttBytes += pcm16
        }

        override fun onClip(pcm16: ByteArray, source: String) {
            clips += Triple(source, 0.0, 0.0)
        }

        override fun onMicError(message: String) {
            micError = message
        }

        override fun onMutedChanged(muted: Boolean) {
            mutes += muted
        }
    }

    private class Env(val c: AlwaysListenController, val src: FakeSource, val scorer: ScriptScorer, val rec: Recorder)

    private fun env(
        mode: ListenMode = ListenMode.ALWAYS,
        cfg: VadConfig = VadConfig(),
    ): Env {
        val src = FakeSource()
        val scorer = ScriptScorer()
        val rec = Recorder()
        return Env(AlwaysListenController(mode, src, scorer, cfg, rec), src, scorer, rec)
    }

    private fun quiet(src: FakeSource, n: Int) =
        repeat(n) { src.frame(ShortArray(Vad.FRAME_SAMPLES) { 20 }) }   // quiet room, not zeros

    private fun speech(src: FakeSource, n: Int) =
        repeat(n) { src.frame(ShortArray(Vad.FRAME_SAMPLES) { 3000 }) }

    @Test
    fun `a spoken segment reaches the callback as source vad`() {
        val e = env()
        e.c.start()
        quiet(e.src, 10)
        speech(e.src, 20)
        quiet(e.src, 30)
        assertEquals(1, e.rec.clips.size)
        assertEquals("vad", e.rec.clips[0].first)
        assertTrue(e.rec.clips[0].second > 0.5)   // voicedSeconds for the filter
        e.c.stop()
    }

    @Test
    fun `hold silences the scorer but keeps the mic warm and resumes primed`() {
        val cfg = VadConfig(echoTailMs = 100.0, preRollMs = 300.0)
        val e = env(cfg = cfg)
        e.c.start()
        quiet(e.src, 5)
        val beforeHold = e.scorer.calls

        e.c.setHeld(true)               // she started thinking/speaking
        speech(e.src, 60)               // her voice shakes the room anyway
        assertEquals("scorer held during the turn", beforeHold, e.scorer.calls)
        assertTrue("mic stayed warm (no source stop)", e.src.live)

        e.c.setHeld(false)              // her clip's terminal
        quiet(e.src, 10)                // echo tail (100 ms = 4 frames) drains
        val afterResumeCalls = e.scorer.calls
        assertTrue("scorer resumed after the tail", afterResumeCalls > beforeHold)

        // a listener who spoke DURING the hold is not lost: the resume
        // primes the segmenter with the tail, so speech that began there
        // still reaches a segment (pre-roll >= 300 ms of held audio)
        val clipsBefore = e.rec.clips.size
        speech(e.src, 20)
        quiet(e.src, 40)
        assertTrue("post-hold speech segmented", e.rec.clips.size > clipsBefore)
        e.c.stop()
    }

    @Test
    fun `ptt tap in wake_word mode rides the same stream as source ptt`() {
        val e = env(mode = ListenMode.WAKE_WORD)
        e.c.start()
        val clipsBefore = e.rec.clips.size
        e.c.startPttTap()
        repeat(15) { e.src.frame(ShortArray(Vad.FRAME_SAMPLES) { 500 }) }
        val bytes = e.c.stopPttTap()
        assertEquals(15 * Vad.FRAME_SAMPLES * 2, bytes.size)
        // transport contract: the controller hands the tap bytes to the
        // caller (the session submits them as source="ptt", never gated);
        // it must not fire its own vad/ptt callbacks for the tap
        assertEquals(0, e.rec.clips.count { it.first == "ptt" })
        assertEquals(1, e.src.opens)                            // ONE mic owner
        // the tap frames were quiet-ish (500): no vad blips beyond before
        assertEquals(clipsBefore, e.rec.clips.count { it.first == "vad" })
        e.c.stop()
    }

    @Test
    fun `digital silence for over three seconds flags muted and clears`() {
        val e = env()
        e.c.start()
        repeat(100) { e.src.frame(ShortArray(Vad.FRAME_SAMPLES)) }   // zeros, 3.2 s
        assertEquals(listOf(true), e.rec.mutes)
        assertTrue(e.c.muted)
        val callsWhileMuted = e.scorer.calls
        repeat(10) { e.src.frame(ShortArray(Vad.FRAME_SAMPLES)) }    // segmentation paused
        assertEquals(callsWhileMuted, e.scorer.calls)
        e.src.frame(ShortArray(Vad.FRAME_SAMPLES) { 300 })           // signal back
        assertEquals(listOf(true, false), e.rec.mutes)
        assertFalse(e.c.muted)
        e.c.stop()
    }

    @Test
    fun `dead mic reports exactly one error`() {
        val e = env()
        e.c.start()
        e.src.listener!!.onError("read failed (-1)")
        e.src.listener!!.onError("read failed (-1) again")
        assertEquals("read failed (-1)", e.rec.micError)
        e.c.stop()
    }

    @Test
    fun `mode switch - stop fully releases before the next controller starts`() {
        val src = FakeSource()
        var controller: ListenController =
            AlwaysListenController(ListenMode.ALWAYS, src, ScriptScorer(), VadConfig(), Recorder())
        repeat(3) {
            val opensBefore = src.opens
            controller.start()
            assertEquals("one open per generation", 1, src.opens - opensBefore)
            controller.stop()
            assertFalse("mic released", src.live)
            controller = AlwaysListenController(
                ListenMode.WAKE_WORD, src, ScriptScorer(), VadConfig(), Recorder(),
            )
        }
        controller.start()   // the same source object again — no leak
        controller.stop()
        assertEquals(emptyList<String>(), src.violations)
    }

    @Test
    fun `no frames may be delivered after stop`() {
        val e = env()
        e.c.start()
        e.c.stop()
        e.src.frame(ShortArray(Vad.FRAME_SAMPLES) { 10 })
        assertEquals(1, e.src.violations.size)
    }

    @Test
    fun `scorer only ever runs on the reader thread`() {
        val e = env()
        e.c.start()
        val reader = Thread {
            repeat(60) { e.src.frame(ShortArray(Vad.FRAME_SAMPLES) { 20 }) }
        }
        reader.name = "fake-reader"
        reader.start()
        reader.join()
        // control calls arrive from the UI thread and must not score:
        e.c.setHeld(true)
        e.c.setHeld(false)
        e.c.startPttTap()
        e.c.stopPttTap()
        assertTrue(e.scorer.offThread.isEmpty())
        assertEquals("fake-reader", e.scorer.readerThread?.name)
        e.c.stop()
    }
}
