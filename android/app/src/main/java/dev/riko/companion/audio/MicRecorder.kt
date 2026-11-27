package dev.riko.companion.audio

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import dev.riko.companion.listen.ListenController
import dev.riko.companion.listen.ListenMode
import java.io.ByteArrayOutputStream
import kotlin.concurrent.thread

/**
 * Push-to-talk capture: AudioRecord, 16 kHz mono PCM16 (docs/ANDROID.md).
 * One thread reads frames while the button is held. A mic delivering pure
 * zeros (the Show's hardware mute lights the red LED — same shape) is
 * reported so the UI can show the "mic muted" chip instead of failing silently.
 */
class MicRecorder : ListenController {
    override val mode = ListenMode.PUSH_TO_TALK

    private var record: AudioRecord? = null
    private var worker: Thread? = null
    private val buffer = ByteArrayOutputStream()
    private val lock = Any()

    @Volatile
    private var running = false

    @SuppressLint("MissingPermission") // the activity checks RECORD_AUDIO before wiring this
    override fun start() {
        synchronized(lock) {
            if (running) return
            val min = AudioRecord.getMinBufferSize(
                WavEncoder.SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            ).coerceAtLeast(4096)
            val rec = AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                WavEncoder.SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, min * 2,
            )
            if (rec.state != AudioRecord.STATE_INITIALIZED) {
                rec.release()
                throw IllegalStateException("microphone unavailable")
            }
            buffer.reset()
            record = rec
            running = true
            rec.startRecording()
            worker = thread(name = "riko-mic") {
                val chunk = ByteArray(min)
                while (running) {
                    val n = rec.read(chunk, 0, chunk.size)
                    if (n > 0) synchronized(lock) { buffer.write(chunk, 0, n) }
                }
            }
        }
    }

    /** Release the button: returns the raw PCM16 clip (may be empty). */
    override fun stop() {
        val pcm: ByteArray
        synchronized(lock) {
            running = false
            worker?.join(1000)
            worker = null
            record?.apply {
                try { stop() } catch (e: Exception) { /* already stopped */ }
                release()
            }
            record = null
            pcm = buffer.toByteArray()
            buffer.reset()
        }
        pendingPcm = pcm
    }

    @Volatile
    var pendingPcm: ByteArray = ByteArray(0)
        private set

    /** True when the last clip was pure digital silence (hardware mic mute). */
    fun lastClipWasSilence(): Boolean {
        val pcm = pendingPcm
        return pcm.isNotEmpty() && pcm.all { it == 0.toByte() }
    }

    interface Callback {
        fun onClip(pcm16: ByteArray)
    }
}
