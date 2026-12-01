package dev.riko.companion.listen

import dev.riko.companion.audio.FrameSource
import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * MEM1 teardown rule (12:55Z incident: the 2nd controller generation was
 * built on top of a first whose ORT sessions were never released, and the
 * process died of memory pressure mid-rebuild): stopping an
 * AlwaysListenController must release BOTH native model sets — Silero
 * (FrameScorer) and the wake pipeline (WakeFeed) — and a WakePipeline stop
 * must reach its scorer. All calls idempotent.
 */
class MemTeardownTest {

    private class Src : FrameSource {
        var started = 0
        override fun start(listener: FrameSource.Listener) { started++ }
        override fun stop() = Unit
    }

    private class Scoring : FrameScorer {
        var closes = 0
        override fun prob(frame: ShortArray) = 0.1f
        override fun close() { closes++ }
    }

    private class Feed : WakeFeed {
        override var onFire: ((personaId: String, score: Float) -> Unit)? = null
        var stops = 0
        var closes = 0
        override fun onFrame(frame: ShortArray, speechProb: Float) = Unit
        override fun reset() = Unit
        override fun stop() { stops++ }
        override fun close() { closes++ }
    }

    private object NoopCallback : ListenController.Callback {
        override fun onClip(pcm16: ByteArray, source: String) = Unit
        override fun onMicError(message: String) = Unit
    }

    @Test
    fun `controller stop releases silero and the wake feed`() {
        val src = Src()
        val scorer = Scoring()
        val wake = Feed()
        val c = AlwaysListenController(
            ListenMode.WAKE_WORD, src, scorer, VadConfig(), NoopCallback, wake = wake,
        )
        c.start()
        c.stop()
        assertEquals("wake worker stopped", 1, wake.stops)
        assertEquals("wake ORT sessions closed", 1, wake.closes)
        assertEquals("silero session closed", 1, scorer.closes)
    }

    @Test
    fun `double stop never closes the shared scorer twice`() {
        val scorer = Scoring()
        val c = AlwaysListenController(
            ListenMode.ALWAYS, Src(), scorer, VadConfig(), NoopCallback,
        )
        c.start()
        c.stop()
        c.stop()
        assertEquals("scorer closed exactly once", 1, scorer.closes)
    }

    private class Scorer : WakeScorer {
        var resets = 0
        var closes = 0
        override fun feed(frame: ShortArray) = emptyList<WakeFire>()
        override fun reset() { resets++ }
        override fun primeFrontEnd() {}
        override fun close() { closes++ }
    }

    @Test
    fun `wake pipeline stop closes its scorer (the ORT sessions)`() {
        val scorer = Scorer()
        val p = WakePipeline(scorer, VadWakeGate())
        p.reset()
        p.stop()
        assertEquals("stop() must free the front-end + head sessions", 1, scorer.closes)
        p.close()  // idempotent contract: safe after stop
        assertEquals(1, scorer.closes)
    }
}
