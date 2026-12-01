package dev.riko.companion.listen

import dev.riko.companion.audio.FrameSource
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * T2 mic-reopen gate (reviewer must-fix): one reopen when returning from the
 * background, one on a digital-silence report while resumed, and never more
 * than one per 10 s window — a hardware mute must not spin the mic open and
 * closed forever.
 */
class MicReviveTest {

    private class Clock(var now: Long = 1_000_000L) : () -> Long {
        override fun invoke(): Long = now
        fun advance(ms: Long) { now += ms }
    }

    @Test
    fun `a plain resume without background never reopens`() {
        val r = MicRevive(clock = Clock())
        assertFalse(r.onResume())
        assertFalse(r.onResume())
    }

    @Test
    fun `first resume after background reopens once and the rate-limit blocks the rest`() {
        val c = Clock()
        val r = MicRevive(clock = c)
        r.onBackgrounded()
        assertTrue("reopen on the way back", r.onResume())
        // another app flashes over us again right away: still rate-limited
        r.onBackgrounded()
        assertFalse(r.onResume())
        c.advance(9_999)
        r.onBackgrounded()
        assertFalse(r.onResume())
        c.advance(2)
        r.onBackgrounded()
        assertTrue(r.onResume())
    }

    @Test
    fun `silence while resumed tries once and shares the 10 s budget`() {
        val c = Clock()
        val r = MicRevive(clock = c)
        assertTrue(r.onSilence())            // the frozen stream was spotted
        assertFalse(r.onSilence())           // hardware mute: no reopen storm
        r.onBackgrounded()
        assertFalse("resume burns the same budget", r.onResume())
        c.advance(10_000)
        r.onBackgrounded()
        assertTrue("after the gap, the background resume reopens", r.onResume())
    }

    @Test
    fun `gap is configurable`() {
        val c = Clock()
        val r = MicRevive(minGapMs = 1_000L, clock = c)
        assertTrue(r.onSilence())
        c.advance(1_000)
        assertTrue(r.onSilence())
    }

    // ── end-to-end with the fake recorder ───────────────────

    private class Source : FrameSource {
        var listener: FrameSource.Listener? = null
        var live = false
        var opens = 0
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

        fun frame(f: ShortArray) {
            check(live) { "frame delivered while stopped" }
            listener!!.onFrame(f)
        }
    }

    private class Scorer : FrameScorer {
        override fun prob(frame: ShortArray): Float = if (frame.any { it > 100 }) 0.9f else 0.05f
        override fun reset() = Unit
    }

    private class Callback : ListenController.Callback {
        val mutes = mutableListOf<Boolean>()
        override fun onClip(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) = Unit
        override fun onClip(pcm16: ByteArray, source: String) = Unit
        override fun onMicError(message: String) = Unit
        override fun onMutedChanged(muted: Boolean) { mutes += muted }
    }

    /**
     * Zeros after background, real audio after the reopen: the controller
     * mutes on the frozen stream, `reopenStream()` swaps the stream in place
     * (exactly one extra open), the mute chip state clears only when real
     * samples return — the reopen heals the device freeze without a restart.
     */
    @Test
    fun `fake recorder - zeros after background heal after one reopen`() {
        val revive = MicRevive(clock = Clock())
        val src = Source()
        val rec = Callback()
        val controller = AlwaysListenController(
            ListenMode.ALWAYS, src, Scorer(), VadConfig(), rec,
        )
        controller.start()
        repeat(10) { src.frame(ShortArray(Vad.FRAME_SAMPLES) { 20 }) }

        // the app is backgrounded and Android 11 freezes the stream at zeros
        revive.onBackgrounded()
        repeat(120) { src.frame(ShortArray(Vad.FRAME_SAMPLES)) }
        assertTrue("controller flagged the mute", controller.muted)
        assertTrue("chip reported it", rec.mutes.last())

        // Riko returns to the front: the gate allows exactly one reopen
        assertTrue(revive.onResume())
        val silentMs = controller.reopenStream()
        assertTrue("reopen reports the silent stretch", silentMs >= 0)
        assertEquals("stream reopened in place, once", 2, src.opens)
        assertTrue("chip stays until real audio returns", controller.muted)
        assertFalse("gate closed again", revive.onResume())

        repeat(5) { src.frame(ShortArray(Vad.FRAME_SAMPLES) { 3000 }) }
        assertFalse("real audio cleared the mute", controller.muted)
        assertEquals(listOf(true, false), rec.mutes)
        controller.stop()
    }
}
