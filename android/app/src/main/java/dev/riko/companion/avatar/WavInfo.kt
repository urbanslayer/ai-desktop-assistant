package dev.riko.companion.avatar

import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * Spoken length of a hub WAV reply, read from its RIFF header (the viewer
 * passes `seconds` with the say event so the page paces its bubble exactly
 * like on the desktop — sf.info's Android twin for PCM WAV files).
 */
object WavInfo {

    /** Duration in seconds; 0.0 when the bytes are not a readable PCM WAV. */
    fun seconds(file: File): Double =
        runCatching { seconds(file.readBytes()) }.getOrDefault(0.0)

    fun seconds(bytes: ByteArray): Double {
        if (bytes.size < 12) return 0.0
        if (String(bytes, 0, 4) != "RIFF" || String(bytes, 8, 4) != "WAVE") return 0.0
        val buf = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
        buf.position(12)
        var byteRate = 0
        var dataBytes = 0
        while (buf.remaining() >= 8) {
            val id = String(bytes, buf.position(), 4)
            buf.order(ByteOrder.LITTLE_ENDIAN)
            val size = buf.getInt(buf.position() + 4)
            buf.position(buf.position() + 8)
            if (size < 0) return if (byteRate > 0 && dataBytes > 0) dataBytes.toDouble() / byteRate else 0.0
            when (id) {
                "fmt " -> if (buf.remaining() >= 16) {
                    // channels(2) sampleRate(4) byteRate(4)
                    byteRate = buf.getInt(buf.position() + 8)
                }
                "data" -> {
                    dataBytes = minOf(size, buf.remaining())
                    if (byteRate > 0) return dataBytes.toDouble() / byteRate
                }
            }
            buf.position(buf.position() + size + size % 2)
        }
        return if (byteRate > 0 && dataBytes > 0) dataBytes.toDouble() / byteRate else 0.0
    }
}
