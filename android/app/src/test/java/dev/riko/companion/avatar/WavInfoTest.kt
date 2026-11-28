package dev.riko.companion.avatar

import org.junit.Assert.assertEquals
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

class WavInfoTest {

    private fun wav(byteRate: Int, dataBytes: Int): ByteArray {
        val out = ByteArrayOutputStream()
        val le = { v: Int -> ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putInt(v).array() }
        out.write("RIFF".toByteArray())
        out.write(le(36 + dataBytes))
        out.write("WAVE".toByteArray())
        out.write("fmt ".toByteArray())
        out.write(le(16))
        out.write(
            ByteBuffer.allocate(16).order(ByteOrder.LITTLE_ENDIAN)
                .putShort(1).putShort(1).putInt(byteRate).putInt(byteRate)
                .putShort(2).putShort(16).array(),
        )
        out.write("data".toByteArray())
        out.write(le(dataBytes))
        out.write(ByteArray(dataBytes))
        return out.toByteArray()
    }

    @Test
    fun pcmDuration() {
        assertEquals(1.0, WavInfo.seconds(wav(32_000, 32_000)), 1e-9)
        assertEquals(2.5, WavInfo.seconds(wav(16_000, 40_000)), 1e-9)
    }

    @Test
    fun truncatedFileMeasuresWhatIsThere() {
        val bytes = wav(32_000, 32_000).copyOf(12_000) // data chunk claims more
        val expected = (12_000 - 44).toDouble() / 32_000.0
        assertEquals(expected, WavInfo.seconds(bytes), 0.001)
    }

    @Test
    fun garbageIsZeroNotCrash() {
        assertEquals(0.0, WavInfo.seconds("hello world".toByteArray()), 1e-9)
        assertEquals(0.0, WavInfo.seconds(ByteArray(0)), 1e-9)
        assertEquals(0.0, WavInfo.seconds(wav(32_000, 32_000).copyOfRange(0, 6)), 1e-9)
    }

    @Test
    fun oddSizedExtraChunksAreSkipped() {
        val list = "LIST".toByteArray() +
            ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putInt(5).array() +
            "junk!".toByteArray() + byteArrayOf(0) // odd chunk + pad byte
        val bytes = wav(32_000, 32_000)
        val head = bytes.copyOfRange(0, 12 + 24) // RIFF header + fmt chunk
        val dataPart = bytes.copyOfRange(12 + 24, bytes.size)
        val fixed = head + list + dataPart + ByteArray(3) // trailing junk ok
        assertEquals(1.0, WavInfo.seconds(fixed), 1e-9)
    }
}
