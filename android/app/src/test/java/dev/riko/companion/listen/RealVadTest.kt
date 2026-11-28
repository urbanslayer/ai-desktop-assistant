package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * Real-speech VAD test: the SAME silero_vad_v6.onnx the device ships, run
 * through the desktop (JVM) onnxruntime artifact over a REAL recording —
 * the live hub's /api/tts voice of Jahoda ("Jahoda, what's the weather like
 * tomorrow?") resampled to 16 kHz mono, padded with 1 s of silence on both
 * sides. Exactly ONE segment must come out, covering the speech. A room
 * noise bed must produce none.
 */
class RealVadTest {

    private fun wavFrames(resource: String): List<ShortArray> {
        // test resources (git fixtures) on the classpath; tiny WAV reader
        // (Android's bootclasspath has no javax.sound)
        val stream = requireNotNull(javaClass.classLoader.getResourceAsStream("listen/$resource")) {
            "missing fixture listen/$resource"
        }
        val all = stream.readBytes()
        val sampleRate = java.nio.ByteBuffer.wrap(all, 24, 4).order(java.nio.ByteOrder.LITTLE_ENDIAN).int
        assertEquals("16 kHz expected", 16000, sampleRate)
        var pos = 12
        var dataStart = -1
        var dataLen = 0
        while (pos + 8 <= all.size) {
            val id = String(all, pos, 4, Charsets.US_ASCII)
            val len = java.nio.ByteBuffer.wrap(all, pos + 4, 4).order(java.nio.ByteOrder.LITTLE_ENDIAN).int
            if (id == "data") {
                dataStart = pos + 8
                dataLen = len
                break
            }
            pos += 8 + len + (len % 2)
        }
        assertTrue("no data chunk", dataStart >= 0)
        val shorts = ShortArray(dataLen / 2) {
            ((all[dataStart + 2 * it + 1].toInt() shl 8) or (all[dataStart + 2 * it].toInt() and 0xFF)).toShort()
        }
        return shorts.toList().chunked(Vad.FRAME_SAMPLES).filter { it.size == Vad.FRAME_SAMPLES }
            .map { it.toShortArray() }
    }

    private class WavEvidence {
        val segments = mutableListOf<SegmentEnd>()
    }

    private fun runModel(resource: String): Pair<WavEvidence, Int> {
        val modelFile = File("src/main/assets/vad/silero_vad_v6.onnx")
        assertTrue("device model asset missing: $modelFile", modelFile.isFile)
        val vad = SileroVad.create(modelFile.readBytes())
        val cfg = VadConfig()
        val seg = Segmenter(
            cfg.threshold, cfg.minSpeechMs, cfg.silenceMs,
            cfg.preRollMs, cfg.maxSeconds, cfg.minVoicedMs,
        )
        val ev = WavEvidence()
        var frames = 0
        try {
            for (f in wavFrames(resource)) {
                frames++
                seg.push(f, vad.prob(f).toDouble())?.let { ev.segments += it }
            }
        } finally {
            vad.close()
        }
        return ev to frames
    }

    @Test
    fun `real TTS speech yields exactly one segment covering the utterance`() {
        val (ev, frames) = runModel("voice_jahoda_16k.wav")
        assertTrue("fixture should be ~4.8 s of audio", frames in 140..160)
        assertEquals("exactly one segment expected, got ${ev.segments.size}", 1, ev.segments.size)
        val end = ev.segments[0]
        assertNotNull("the utterance must carry audio (not a blip)", end.audio)
        // the spoken line is 2.8 s inside 1 s of padding on each side
        assertTrue("voiced ${end.voicedSeconds}s should cover most of 2.8s", end.voicedSeconds >= 1.5)
        assertTrue("segment ${end.seconds}s", end.seconds in 2.5..4.8)
        // strong speech evidence for the noise filter's numbers
        assertTrue("mean prob ${end.meanProb}", end.meanProb > 0.5)
    }

    @Test
    fun `room noise yields no speech segments`() {
        val (ev, frames) = runModel("noise_room_16k.wav")
        assertTrue(frames > 150)
        val audible = ev.segments.filter { it.audio != null }
        assertEquals("noise must not produce segments: ${ev.segments}", 0, audible.size)
    }
}
