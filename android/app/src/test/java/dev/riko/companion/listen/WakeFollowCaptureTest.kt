package dev.riko.companion.listen

import dev.riko.companion.audio.FrameSource
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * A7d end-to-end wake path (owner: "she wouldn't respond on the wake word
 * setting"): the recorded `hey_jarvis` fixture through the REAL front end,
 * the REAL WakePipeline worker (A7c threading), the REAL Silero VAD and the
 * REAL controller — then the post-fire follow-up speech captured while the
 * session's gate window is open.
 *
 * Chain asserted here: wake fires → a "wake" clip goes out (mid-utterance
 * arm, ring catch-up, or the A7d late-fire replay — any of the three opens
 * the follow-up leg) → with the follow-up window open, the next utterance
 * rides out as a segment for ASR. The ASR/chat legs run over the same head
 * fixture in [dev.riko.companion.WakeEndToEndTest] (session level, opt-in).
 *
 * Opt-in like OwwGatedParityTest: -Driko.oww.head / RIKO_OWW_HEAD.
 */
class WakeFollowCaptureTest {

    private val headPath: String?
        get() = System.getProperty("riko.oww.head") ?: System.getenv("RIKO_OWW_HEAD")

    private fun resource(name: String, dir: String): ByteArray =
        requireNotNull(javaClass.classLoader.getResourceAsStream("$dir/$name")) {
            "missing fixture $dir/$name"
        }.readBytes()

    private fun wavSamples(): ShortArray {
        val all = resource("hey_jarvis_16k.wav", "listen")
        var pos = 12
        var dataStart = -1
        var dataLen = 0
        while (pos + 8 <= all.size) {
            val id = String(all, pos, 4, Charsets.US_ASCII)
            val len = ByteBuffer.wrap(all, pos + 4, 4).order(ByteOrder.LITTLE_ENDIAN).int
            if (id == "data") { dataStart = pos + 8; dataLen = len; break }
            pos += 8 + len + (len % 2)
        }
        assertTrue("no data chunk", dataStart >= 0)
        return ShortArray(dataLen / 2) {
            ((all[dataStart + 2 * it + 1].toInt() shl 8) or
                (all[dataStart + 2 * it].toInt() and 0xFF)).toShort()
        }
    }

    private fun initialFeatures(): List<FloatArray> {
        val o = org.json.JSONObject(String(resource("hey_jarvis_scores.json", "wakeword")))
        val init = o.getJSONArray("initial_features")
        return List(init.length()) { i ->
            val row = init.getJSONArray(i)
            FloatArray(row.length()) { j -> row.getDouble(j).toFloat() }
        }
    }

    /** paced source: 2 ms per frame keeps the MIN_PRIORITY worker current
     *  without pretending audio arrives infinitely fast */
    private class PacedSource(private val frames: List<ShortArray>) : FrameSource {
        @Volatile private var live = false
        override fun start(listener: FrameSource.Listener) {
            live = true
            Thread {
                for (f in frames) {
                    if (!live) return@Thread
                    listener.onFrame(f)
                    try { Thread.sleep(2) } catch (e: InterruptedException) { return@Thread }
                }
                // then low-level quiet forever (the room after the fixture)
                val quiet = ShortArray(Vad.FRAME_SAMPLES) { 20 }
                while (live) {
                    listener.onFrame(quiet)
                    try { Thread.sleep(2) } catch (e: InterruptedException) { return@Thread }
                }
            }.apply { name = "fake-mic"; isDaemon = true }.start()
        }

        override fun stop() { live = false }
    }

    private class Rec : ListenController.Callback {
        val wakes = mutableListOf<Pair<String, Float>>()
        val clips = mutableListOf<Triple<String, Int, Double>>()   // source, bytes, voiced
        val nothing = mutableListOf<String>()
        @Volatile var followOpen = false
        @Volatile var forceSpeech = false
        override fun onClip(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) {
            clips += Triple(source, pcm16.size, voicedSeconds)
        }

        override fun onClip(pcm16: ByteArray, source: String) {
            clips += Triple(source, pcm16.size, 0.0)
        }

        override fun onWake(personaId: String, score: Float) { wakes += personaId to score }
        override fun onWakeNothing(personaId: String) { nothing += personaId }
        override fun onMicError(message: String) = Unit
    }

    private fun await(deadlineMs: Long = 30_000, what: String, cond: () -> Boolean) {
        val end = System.currentTimeMillis() + deadlineMs
        while (!cond() && System.currentTimeMillis() < end) Thread.sleep(20)
        assertTrue("timeout waiting: $what", cond())
    }

    @Test
    fun `wake fire sends a wake clip and follow-up speech rides out window-open`() {
        assumeTrue(
            "reference head missing — run with -Driko.oww.head=/path/hey_jarvis_v0.1.onnx",
            headPath != null && File(headPath).isFile,
        )
        val vad = SileroVad.create(File("src/main/assets/vad/silero_vad_v6.onnx").readBytes())
        val front = OwwFrontEnd.create(
            File("src/main/assets/wakeword/melspectrogram.onnx").readBytes(),
            File("src/main/assets/wakeword/embedding_model.onnx").readBytes(),
            initialFeatures(),
        )
        val head = OwwHead.create("p-jahoda", File(headPath).readBytes())
        val scorer = OwwScorer(front, listOf(head), WakeDetector(listOf("p-jahoda"), threshold = 0.5f))
        val pipeline = WakePipeline(scorer)
        val rec = Rec()
        try {
            val frames = ArrayList<ShortArray>()
            val pad = ShortArray(16_000)                       // fixture padding
            val data = pad + wavSamples() + pad
            frames += (0 until data.size / Vad.FRAME_SAMPLES).map { i ->
                data.copyOfRange(i * Vad.FRAME_SAMPLES, (i + 1) * Vad.FRAME_SAMPLES)
            }
            val controller = AlwaysListenController(
                ListenMode.WAKE_WORD, PacedSource(frames),
                object : FrameScorer {
                    override fun prob(frame: ShortArray): Float =
                        if (rec.forceSpeech) 0.9f else vad.prob(frame)
                    override fun reset() {}
                },
                VadConfig(), rec, wake = pipeline,
                followUpOpen = { rec.followOpen },
            )
            controller.start()
            try {
                await(what = "wake clip (wakes=${rec.wakes} clips=${rec.clips.map { it.first }})") {
                    rec.clips.any { it.first == "wake" }
                }
                assertTrue("wake head never fired", rec.wakes.isNotEmpty())
                // the session's onWake/runWakeTurn restarts the gate window:
                rec.followOpen = true
                rec.forceSpeech = true
                Thread.sleep(1_000)                 // ~1 s of "follow-up speech"
                rec.forceSpeech = false             // …then quiet: VAD ends it
                // the follow-up speech must be loud enough to pass the mute
                // gate; the scorer is forced, the segmenter sees prob 0.9
                await(what = "follow-up segment (clips=${rec.clips.map { it.first }})") {
                    rec.clips.count { it.first == "vad" } >= 1
                }
                val follow = rec.clips.last { it.first == "vad" }
                assertTrue("follow-up clip too short: $follow", follow.second > 4 * 1024)
            } finally {
                controller.stop()
            }
        } finally {
            pipeline.stop()
            head.close()
            front.close()
            vad.close()
        }
    }
}
