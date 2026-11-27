package dev.riko.companion

import dev.riko.companion.audio.WavEncoder
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.ByteBuffer
import java.nio.ByteOrder

/** The WAV the ASR server receives must be a valid 16 kHz mono PCM16 file. */
class WavEncoderTest {

    private fun leInt(wav: ByteArray, at: Int) =
        ByteBuffer.wrap(wav, at, 4).order(ByteOrder.LITTLE_ENDIAN).int

    private fun leShort(wav: ByteArray, at: Int) =
        ByteBuffer.wrap(wav, at, 2).order(ByteOrder.LITTLE_ENDIAN).short.toInt()

    private fun tag(wav: ByteArray, at: Int) = String(wav, at, 4, Charsets.US_ASCII)

    @Test
    fun `header bytes are exact`() {
        val pcm = byteArrayOf(1, 0, 2, 0) // two samples
        val wav = WavEncoder.encode(pcm)
        assertEquals(44 + 4, wav.size)
        assertEquals("RIFF", tag(wav, 0))
        assertEquals(36 + 4, leInt(wav, 4))
        assertEquals("WAVE", tag(wav, 8))
        assertEquals("fmt ", tag(wav, 12))
        assertEquals(16, leInt(wav, 16)) // fmt chunk size
        assertEquals(1, leShort(wav, 20)) // PCM
        assertEquals(1, leShort(wav, 22)) // mono
        assertEquals(16000, leInt(wav, 24))
        assertEquals(32000, leInt(wav, 28)) // byte rate = 16000 * 2
        assertEquals(2, leShort(wav, 32)) // block align
        assertEquals(16, leShort(wav, 34))
        assertEquals("data", tag(wav, 36))
        assertEquals(4, leInt(wav, 40))
        assertArrayEquals(pcm, wav.copyOfRange(44, wav.size))
    }

    @Test
    fun `seconds of pcm`() {
        assertEquals(1.0, WavEncoder.secondsOf(32000), 1e-9)
        assertEquals(0.3, WavEncoder.secondsOf(9600), 1e-9)
        assertTrue(WavEncoder.secondsOf(9599) < WavEncoder.MIN_SECONDS)
    }
}
