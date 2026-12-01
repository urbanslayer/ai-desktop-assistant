package dev.riko.companion.listen

import dev.riko.companion.audio.FrameSource
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A7 capture arming on the A2 controller (fake wake feed + fake source):
 * in wake_word mode NO clip reaches the ASR callback unless a wake word
 * armed the capture or a window (post-"yes?" listen / session follow-up)
 * is open. Pre-roll carries the wake word into the clip; the phrase-only
 * case asks "yes?" and opens the 6 s listen window (docs/ANDROID.md A7).
 */
class WakeCaptureTest {

    private var now = 0L
    private val clock = { now }

    private class FakeSource : FrameSource {
        var listener: FrameSource.Listener? = null
        var live = false
        override fun start(listener: FrameSource.Listener) {
            check(!live) { "mic already open" }
            live = true
            this.listener = listener
        }

        override fun stop() {
            listener = null
            live = false
        }

        fun frame(f: ShortArray) {
            check(live) { "frame while stopped" }
            listener!!.onFrame(f)
        }
    }

    /** loud frames = speech; a scripted scorer keeps the wake feed separate. */
    private class ScriptScorer : FrameScorer {
        override fun prob(frame: ShortArray): Float =
            if (frame.any { it.toInt() > 100 }) 0.9f else 0.05f
        override fun reset() {}
    }

    private class FakeWake : WakeFeed {
        override var onFire: ((personaId: String, score: Float) -> Unit)? = null
        var frames = 0
        var resets = 0
        var stopped = 0
        var lastProb = -1f
        var readerThread: Thread? = null
        val offThread = mutableListOf<String>()

        override fun onFrame(frame: ShortArray, speechProb: Float) {
            val t = Thread.currentThread()
            if (readerThread == null) readerThread = t else if (t != readerThread) offThread += t.name
            lastProb = speechProb
            frames++
        }

        override fun reset() {
            resets++
        }

        override fun stop() {
            stopped++
        }

        /** the detector fired (reader thread context in the real system) */
        fun fire(personaId: String, score: Float = 0.8f) = onFire!!.invoke(personaId, score)
    }

    private class Recorder : ListenController.Callback {
        val clips = mutableListOf<Triple<String, Double, Int>>()   // source, voiced, bytes
        val wakes = mutableListOf<Pair<String, Float>>()
        val wakeNothing = mutableListOf<String>()
        val ptt = mutableListOf<ByteArray>()

        override fun onClip(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) {
            clips += Triple(source, voicedSeconds, pcm16.size)
            if (source == "ptt") ptt += pcm16
        }

        override fun onClip(pcm16: ByteArray, source: String) {
            clips += Triple(source, 0.0, pcm16.size)
        }

        override fun onMicError(message: String) = Unit
        override fun onWake(personaId: String, score: Float) {
            wakes += personaId to score
        }

        override fun onWakeNothing(personaId: String) {
            wakeNothing += personaId
        }
    }

    private var followOpen = false
    private lateinit var src: FakeSource
    private lateinit var wake: FakeWake
    private lateinit var rec: Recorder
    private lateinit var c: AlwaysListenController

    private fun controller(): AlwaysListenController {
        followOpen = false
        now = 0L
        src = FakeSource()
        wake = FakeWake()
        rec = Recorder()
        c = AlwaysListenController(
            ListenMode.WAKE_WORD, src, ScriptScorer(), VadConfig(), rec,
            wake = wake,
            followUpOpen = { followOpen },
            wakeListenMs = 6_000,
            clock = clock,
        )
        return c
    }

    private fun quiet(n: Int) = repeat(n) {
        src.frame(ShortArray(Vad.FRAME_SAMPLES) { 20 })
        now += 32
    }

    private fun speech(n: Int) = repeat(n) {
        src.frame(ShortArray(Vad.FRAME_SAMPLES) { 3000 })
        now += 32
    }

    @Test
    fun `wake mode without arming sends nothing to asr`() {
        controller().start()
        quiet(10)
        speech(20)          // a full utterance, but no wake word fired
        quiet(30)
        assertTrue("no clips while not armed", rec.clips.isEmpty())
        assertTrue("the wake feed saw the stream", wake.frames > 0)
        c.stop()
    }

    // ── A7g capture cap (owner log: 28 s of video speech rode one fire) ──

    @Test
    fun `armed capture is cut at the 12s cap when speech never pauses`() {
        controller().start()
        quiet(10)
        speech(8)
        wake.fire("p1")
        // continuous video speech: the VAD silence rule never fires, so the
        // cap must cut. 375 frames after the fire (12 000 ms / 32 ms).
        val capFrames = Vad.frameCount(AlwaysListenController.WAKE_MAX_CAPTURE_MS.toDouble())
        speech(capFrames + 25)
        assertEquals("the cap must deliver exactly one cut clip", 1, rec.clips.size)
        assertEquals("wake", rec.clips[0].first)
        // length: pre-roll (10 frames) + the 8 frames before the fire + cap
        val frames = Vad.frameCount(VadConfig().preRollMs) + 8 + capFrames
        assertEquals(
            "cut clip must be pre-roll + speech-before-fire + cap, not the 30 s ceiling",
            frames * Vad.FRAME_SAMPLES * 2, rec.clips[0].third,
        )
        // the tail of the same speech run segments unarmed: no second clip
        quiet(30)
        assertEquals(1, rec.clips.size)
        // a fresh fire re-arms with a fresh cap
        speech(8)
        wake.fire("p1")
        speech(20)
        quiet(30)
        assertEquals(2, rec.clips.size)
        assertEquals("wake", rec.clips[1].first)
        c.stop()
    }

    @Test
    fun `a normal-length wake clip is untouched by the cap`() {
        controller().start()
        quiet(10)
        speech(8)
        wake.fire("p1")
        speech(20)                    // ~0.6 s more than enough for the request
        quiet(30)                     // VAD end well before the cap
        assertEquals(1, rec.clips.size)
        assertEquals("wake", rec.clips[0].first)
        c.stop()
    }

    @Test
    fun `fire during an utterance arms the clip through vad end, pre-roll included`() {
        controller().start()
        quiet(10)
        speech(8)                       // "hey riko…" already inside a segment
        wake.fire("p1")
        assertEquals(listOf("p1" to 0.8f), rec.wakes)
        speech(20)
        quiet(30)                       // VAD end -> the armed clip goes out
        assertEquals(1, rec.clips.size)
        assertEquals("wake", rec.clips[0].first)
        // pre-roll (300 ms) + 28 speech frames reach the clip: the wake word
        // itself is inside the audio the ASR sees
        val speechBytes = 28 * Vad.FRAME_SAMPLES * 2
        assertTrue(
            "clip ${rec.clips[0].third} B should carry speech $speechBytes B + pre-roll",
            rec.clips[0].third > speechBytes,
        )
        c.stop()
    }

    @Test
    fun `phrase only asks yes and the next utterance comes through as wake_follow`() {
        controller().start()
        quiet(10)
        speech(8)
        wake.fire("p1")                 // mid-utterance arm
        quiet(30)                       // …and the utterance was ONLY the phrase
        // the armed segment ended with too little voiced audio? speech(8)=256ms
        // is under minVoicedMs (500) -> dropped audio, "yes?" path:
        assertEquals(listOf("p1"), rec.wakeNothing)
        assertEquals(0, rec.clips.size)
        // the caller shows yes? + chime; the 6 s window listens (controller
        // already armed it in onWakeFired; allowNextUtterance models the
        // session showing the prompt)
        c.allowNextUtterance(6_000)
        quiet(5)
        speech(20)
        quiet(30)
        assertEquals(1, rec.clips.size)
        assertEquals("wake_follow", rec.clips[0].first)
        c.stop()
    }

    @Test
    fun `nothing after yes within the listen window and silence returns`() {
        controller().start()
        quiet(10)
        speech(8)
        wake.fire("p1")
        quiet(30)
        assertEquals(listOf("p1"), rec.wakeNothing)
        now += 6_001                     // the 6 s listen window passes unheard
        speech(20)
        quiet(30)
        assertEquals("expired window must not send", 0, rec.clips.size)
        c.stop()
    }

    @Test
    fun `follow-up window bypasses the wake gate`() {
        controller().start()
        followOpen = true                // the session's A2 follow-up window
        quiet(10)
        speech(20)
        quiet(30)
        assertEquals(1, rec.clips.size)
        assertEquals("vad", rec.clips[0].first)   // the session gate re-accepts
        c.stop()
    }

    @Test
    fun `echo hold resets the wake pipeline with the segmenter`() {
        controller().start()
        quiet(10)
        speech(10)
        wake.fire("p1")
        c.setHeld(true)                  // she answers: ears close mid-utterance
        quiet(1)                         // transitions land on the reader thread
        assertEquals("wake pipeline reset on hold", 1, wake.resets)
        c.setHeld(false)
        quiet(30)                        // tail drains, resume resets too
        assertEquals(2, wake.resets)     // resume also starts fresh
        c.stop()
    }

    @Test
    fun `wake feed only runs on the reader thread`() {
        controller().start()
        val reader = Thread {
            quiet(20)
            speech(10)
            wake.fire("p1")              // fires in reader-thread context
            speech(10)
            quiet(30)
        }
        reader.name = "fake-reader"
        reader.start()
        reader.join()
        assertTrue(wake.offThread.isEmpty())
        assertEquals("fake-reader", wake.readerThread?.name)
        assertEquals(1, rec.clips.size)
        assertEquals("wake", rec.clips[0].first)
        c.stop()
    }

    @Test
    fun `ptt tap in wake mode bypasses arming entirely`() {
        controller().start()
        quiet(10)
        c.startPttTap()
        speech(15)
        val bytes = c.stopPttTap()
        assertEquals(15 * Vad.FRAME_SAMPLES * 2, bytes.size)
        quiet(30)
        // the tap frames also segmented while tapping — but nothing armed:
        assertEquals(0, rec.clips.size)
        assertNull(wake.readerThread?.let { if (wake.offThread.isNotEmpty()) it else null })
        c.stop()
    }

    // ── A7d late-fire replay (owner: "she wouldn't respond on the wake word") ──

    @Test
    fun `late fire replays the just-dropped segment instead of answering yes`() {
        controller().start()
        quiet(10)
        speech(20)
        quiet(30)                       // whole "hey <name> <request>" closes unarmed
        assertEquals(0, rec.clips.size)
        assertEquals(0, rec.wakes.size)
        wake.fire("p1", 0.9f)           // the worker delivered it after the close
        quiet(5)
        assertEquals(listOf("p1" to 0.9f), rec.wakes)
        assertEquals("the request segment must ride out as the wake clip", 1, rec.clips.size)
        assertEquals("wake", rec.clips[0].first)
        assertEquals("no yes? when the request itself is there", 0, rec.wakeNothing.size)
        c.stop()
    }

    @Test
    fun `late fire too old falls back to the yes prompt`() {
        controller().start()
        quiet(10)
        speech(20)
        quiet(30)
        now += AlwaysListenController.LATE_FIRE_REPLAY_MS + 500
        wake.fire("p1")
        quiet(5)
        assertEquals(0, rec.clips.size)
        assertEquals(listOf("p1"), rec.wakeNothing)
        c.stop()
    }

    @Test
    fun `dropped segment goes stale when her voice starts`() {
        controller().start()
        quiet(10)
        speech(20)
        quiet(30)                       // a dropped segment is pending
        c.setHeld(true)                 // she starts answering — audio is stale
        quiet(1)                        // transition lands on the reader thread
        c.setHeld(false)
        quiet(20)                       // echo tail drains, resume resets
        wake.fire("p1")
        quiet(5)
        assertEquals("pre-hold audio must not replay", 0, rec.clips.size)
        assertEquals(listOf("p1"), rec.wakeNothing)
        c.stop()
    }

    // ── A7f BUG 1 (owner log 16:56:32.930→37.746): the follow-up after
    //    "yes?" must survive the echo tail around the prompt itself ──

    @Test
    fun `yes prompt window survives the echo tail and the later request rides out`() {
        controller().start()
        quiet(10)
        speech(20)
        quiet(30)                       // "hey <name> <request>" closed unarmed (worker lag)
        wake.fire("p1", 0.91f)          // late fire — A7d replays it as the wake clip
        assertEquals(1, rec.clips.size)
        assertEquals("wake", rec.clips[0].first)
        // the session transcribes it: phrase only -> "yes?" prompt + window.
        // her prompt goes through the echo hold, and the UI opens the window
        // WHILE the ears are still held (device: :32.930 vs hold-off :33.086):
        c.setHeld(true)
        quiet(1)
        c.allowNextUtterance(AlwaysListenController.WAKE_LISTEN_WINDOW_MS)
        c.setHeld(false)                // "hold off (echo tail)" — the old resume
        quiet(10)                       // tail drains (:33.09) and WIPED the window
        // the owner answers ~4.8 s after the prompt (device: :37.746):
        quiet(125)                      // +4 s of silence inside the 6 s window
        speech(20)
        quiet(30)                       // the follow-up segment closes in-window
        assertEquals(
            "the follow-up must ride out (2 clips total: wake replay + follow-up)",
            2, rec.clips.size,
        )
        assertEquals("wake_follow", rec.clips[1].first)
        c.stop()
    }
}
