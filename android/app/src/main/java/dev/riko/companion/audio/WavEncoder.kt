package dev.riko.companion.audio

import java.io.ByteArrayOutputStream

/**
 * 16 kHz mono PCM16 → WAV. Same clip shape the desktop's recorder hands to
 * Whisper (riko/asr.py: 16000 Hz, 1 channel, 16-bit, MIN_SECONDS = 0.3).
 */
object WavEncoder {
    const val SAMPLE_RATE = 16000
    const val CHANNELS = 1
    const val BITS_PER_SAMPLE = 16
    const val MIN_SECONDS = 0.3

    fun secondsOf(pcmBytes: Int): Double =
        pcmBytes.toDouble() / (SAMPLE_RATE * CHANNELS * BITS_PER_SAMPLE / 8)

    /** Little-endian RIFF/WAVE header + raw PCM16. */
    fun encode(pcm16: ByteArray, sampleRate: Int = SAMPLE_RATE): ByteArray {
        val byteRate = sampleRate * CHANNELS * BITS_PER_SAMPLE / 8
        val blockAlign = CHANNELS * BITS_PER_SAMPLE / 8
        val out = ByteArrayOutputStream(44 + pcm16.size)
        out.ascii("RIFF")
        out.writeLe32(36 + pcm16.size)
        out.ascii("WAVE")
        out.ascii("fmt ")
        out.writeLe32(16)                      // fmt chunk size
        out.writeLe16(1)                       // PCM
        out.writeLe16(CHANNELS)
        out.writeLe32(sampleRate)
        out.writeLe32(byteRate)
        out.writeLe16(blockAlign)
        out.writeLe16(BITS_PER_SAMPLE)
        out.ascii("data")
        out.writeLe32(pcm16.size)
        out.write(pcm16)
        return out.toByteArray()
    }

    private fun ByteArrayOutputStream.ascii(s: String) = write(s.toByteArray(Charsets.US_ASCII))
    private fun ByteArrayOutputStream.writeLe16(v: Int) {
        write(v and 0xFF); write((v shr 8) and 0xFF)
    }

    private fun ByteArrayOutputStream.writeLe32(v: Int) {
        write(v and 0xFF); write((v shr 8) and 0xFF)
        write((v shr 16) and 0xFF); write((v shr 24) and 0xFF)
    }
}
