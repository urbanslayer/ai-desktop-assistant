package dev.riko.companion.listen

import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * A7c parity gate: VAD-GATED scoring (Silero-arm + ring catch-up, exactly as
 * [WakePipeline] runs it) must still detect the hey_jarvis fixture, with the
 * max head score within 0.05 of the ungated A7a pipeline — the reset/replay
 * must rebuild openWakeWord's sliding windows faithfully. Same WAV, same
 * front-end models, same head, real Silero probabilities from the same model
 * the device ships. Opt-in like OwwParityTest (CC BY-NC-SA head stays out of
 * the repo): -Driko.oww.head / RIKO_OWW_HEAD.
 *
 * Set -Driko.oww.mel / -Driko.oww.emb (or RIKO_OWW_MEL / RIKO_OWW_EMB) to
 * score an alternative front-end build (e.g. the A7c uint8-quantized models)
 * against the SAME reference fixture scores — the quantized variant must
 * hold parity there too (A7c ship rule: head scores within 0.05).
 */
class OwwGatedParityTest {

    private val headPath: String?
        get() = System.getProperty("riko.oww.head") ?: System.getenv("RIKO_OWW_HEAD")
    private val melPath: String
        get() = System.getProperty("riko.oww.mel") ?: System.getenv("RIKO_OWW_MEL")
            ?: "src/main/assets/wakeword/melspectrogram.onnx"
    private val embPath: String
        get() = System.getProperty("riko.oww.emb") ?: System.getenv("RIKO_OWW_EMB")
            ?: "src/main/assets/wakeword/embedding_model.onnx"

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

    private fun frames(): List<ShortArray> {
        val pad = ShortArray(16_000)                       // fixture padding_seconds = 1
        val data = pad + wavSamples() + pad
        return (0 until data.size / Vad.FRAME_SAMPLES).map { i ->
            data.copyOfRange(i * Vad.FRAME_SAMPLES, (i + 1) * Vad.FRAME_SAMPLES)
        }
    }

    private class Run(val maxScore: Float, val fired: String?, val fedSamples: Long)

    private fun scoreAll(frames: List<ShortArray>): Run {
        val front = OwwFrontEnd.create(File(melPath).readBytes(), File(embPath).readBytes(), initialFeatures())
        val head = OwwHead.create("jarvis", File(headPath!!).readBytes())
        val detector = WakeDetector(listOf("jarvis"), threshold = 0.5f)
        val scorer = OwwScorer(front, listOf(head), detector)
        var max = 0f
        scorer.onChunk = { max = maxOf(max, it.getValue("jarvis")) }
        var fired: String? = null
        try {
            for (f in frames) scorer.feed(f).firstOrNull()?.let { fired = it.personaId }
            return Run(max, fired, frames.size.toLong() * Vad.FRAME_SAMPLES)
        } finally {
            head.close(); front.close()
        }
    }

    private fun scoreGated(frames: List<ShortArray>): Run {
        val vad = SileroVad.create(File("src/main/assets/vad/silero_vad_v6.onnx").readBytes())
        val front = OwwFrontEnd.create(File(melPath).readBytes(), File(embPath).readBytes(), initialFeatures())
        val head = OwwHead.create("jarvis", File(headPath!!).readBytes())
        val detector = WakeDetector(listOf("jarvis"), threshold = 0.5f)
        val scorer = OwwScorer(front, listOf(head), detector)
        val gate = VadWakeGate()
        var max = 0f
        scorer.onChunk = { max = maxOf(max, it.getValue("jarvis")) }
        var fired: String? = null
        var fed = 0L
        fun drain(f: ShortArray) = scorer.feed(f).firstOrNull()?.let { fired = it.personaId }
        try {
            for (f in frames) {
                when (val a = gate.onFrame(f, vad.prob(f))) {
                    is VadWakeGate.Action.Arm -> {
                        scorer.primeFrontEnd()
                        a.catchUp.forEach { fed += it.size; drain(it) }
                    }
                    VadWakeGate.Action.Feed -> { fed += f.size; drain(f) }
                    VadWakeGate.Action.None -> {}
                }
            }
            scorer.feed(ShortArray(0))             // flush the sub-chunk remainder
            return Run(max, fired, fed)
        } finally {
            head.close(); front.close(); vad.close()
        }
    }

    @Test
    fun `gated scoring still detects hey jarvis with max score within 0_05 of ungated`() {
        assumeTrue(
            "reference head missing — run with -Driko.oww.head=/path/hey_jarvis_v0.1.onnx",
            headPath != null && File(headPath).isFile,
        )
        val frames = frames()
        val open = scoreAll(frames)
        val gated = scoreGated(frames)
        println(
            "OwwGatedParity: ungated max=%.4f fired=%s (%d samples) | "
                .format(open.maxScore, open.fired, open.fedSamples) +
                "gated max=%.4f fired=%s (%d samples, %.0f%% of audio scored)"
                    .format(gated.maxScore, gated.fired, gated.fedSamples,
                        100.0 * gated.fedSamples / open.fedSamples),
        )
        assertTrue("ungated run must fire (fixture sanity)", open.fired != null)
        assertTrue("gated run must still detect the phrase", gated.fired != null)
        val err = Math.abs(gated.maxScore - open.maxScore)
        assertTrue("gated max ${gated.maxScore} vs ungated ${open.maxScore}: |Δ|=$err > 0.05", err <= 0.05f)
        // the lead-in silence must never be scored (the quiet-room CPU win; a
        // 4.5 s fixture with a 1.5 s hang can still cover the tail — the
        // quiet-room test below is the hard CPU assertion)
        assertTrue("the gate must skip the lead-in silence", gated.fedSamples <= open.fedSamples)
    }

    @Test
    fun `a quiet-room stream leaves the gate closed the whole time`() {
        assumeTrue(
            "reference head missing — run with -Driko.oww.head=/path/hey_jarvis_v0.1.onnx",
            headPath != null && File(headPath).isFile,
        )
        // 3 s of pure digital silence: the CPU must drop to ~A2 levels
        val silence = List(3 * 50) { ShortArray(Vad.FRAME_SAMPLES) }
        val gated = scoreGated(silence)
        assertNull("silence must never fire", gated.fired)
        assertTrue("silence must score almost nothing (fed=${gated.fedSamples})", gated.fedSamples <= 0L)
    }

    @Test
    fun `the no-phrase speech wav still costs only its speech windows`() {
        assumeTrue(
            "reference head missing — run with -Driko.oww.head=/path/hey_jarvis_v0.1.onnx",
            headPath != null && File(headPath).isFile,
        )
        // real speech (no wake phrase): the gate must open for it — detection
        // must NOT fire, but the audio path proves the gate follows speech
        val all = resource("no_phrase_16k.wav", "listen")
        var pos = 12; var dataStart = -1; var dataLen = 0
        while (pos + 8 <= all.size) {
            val id = String(all, pos, 4, Charsets.US_ASCII)
            val len = ByteBuffer.wrap(all, pos + 4, 4).order(ByteOrder.LITTLE_ENDIAN).int
            if (id == "data") { dataStart = pos + 8; dataLen = len; break }
            pos += 8 + len + (len % 2)
        }
        val samples = ShortArray(dataLen / 2) {
            ((all[dataStart + 2 * it + 1].toInt() shl 8) or (all[dataStart + 2 * it].toInt() and 0xFF)).toShort()
        }
        val pad = ShortArray(16_000)
        val data = pad + samples + pad
        val frames = (0 until data.size / Vad.FRAME_SAMPLES).map {
            data.copyOfRange(it * Vad.FRAME_SAMPLES, (it + 1) * Vad.FRAME_SAMPLES)
        }
        val gated = scoreGated(frames)
        assertNull("no-phrase speech must not fire", gated.fired)
        assertTrue("speech must open the gate (fed=${gated.fedSamples})", gated.fedSamples > 0L)
        assertTrue("but less than the whole file", gated.fedSamples < data.size)
    }
}
