package dev.riko.companion.audio

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import dev.riko.companion.listen.Vad
import kotlin.concurrent.thread

/**
 * ONE thread owns the audio stream (docs/ANDROID.md A2 / voice-input skill):
 * AudioRecord is opened, read and released exclusively by this reader
 * thread; everyone else talks to the controller through frames (512 samples
 * of PCM16) and control calls. A2: always-listen and push-to-talk share THIS
 * stream — a mode switch stops it completely before the next controller
 * opens its own, so the mic is never held twice.
 */
interface FrameSource {
    fun interface FrameListener {
        /** Reader thread only. */
        fun onFrame(frame: ShortArray)
    }

    interface Listener : FrameListener {
        /** Reader thread; the mic died (init or read error). */
        fun onError(message: String) {}
    }

    /** Open the mic and start reading. Throws if the mic is unusable. */
    fun start(listener: Listener)

    /** Stop reading, release the mic, join the reader thread. Idempotent. */
    fun stop()
}

/** AudioRecord-backed FrameSource: 16 kHz mono PCM16, raw mic (no AEC). */
class AudioFrameSource : FrameSource {
    private var record: AudioRecord? = null
    private var worker: Thread? = null

    @SuppressLint("MissingPermission") // the activity checks RECORD_AUDIO first
    override fun start(listener: FrameSource.Listener) {
        if (record != null) throw IllegalStateException("FrameSource already started")
        val min = AudioRecord.getMinBufferSize(
            Vad.SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(Vad.FRAME_SAMPLES * 2 * 4)
        val rec = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                Vad.SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, min * 2,
            )
        } catch (e: Exception) {
            throw IllegalStateException("microphone unavailable: ${e.message}", e)
        }
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            rec.release()
            throw IllegalStateException("microphone unavailable")
        }
        record = rec
        try {
            rec.startRecording()
        } catch (e: Exception) {
            rec.release()
            record = null
            throw IllegalStateException("microphone unavailable: ${e.message}", e)
        }
        worker = thread(name = "riko-mic") {
            // one chunk = 16 frames (512 samples each); AudioRecord hands us
            // shorts, we never touch them anywhere else
            val chunk = ShortArray(Vad.FRAME_SAMPLES * 16)
            try {
                while (record === rec) {
                    val n = rec.read(chunk, 0, chunk.size)
                    if (n <= 0) {
                        if (record === rec) listener.onError("mic read failed ($n)")
                        break
                    }
                    var off = 0
                    while (off + Vad.FRAME_SAMPLES <= n) {
                        listener.onFrame(chunk.copyOfRange(off, off + Vad.FRAME_SAMPLES))
                        off += Vad.FRAME_SAMPLES
                    }
                }
            } catch (e: Exception) {
                if (record === rec) listener.onError("mic read failed: ${e.message}")
            }
        }
    }

    override fun stop() {
        val rec = record ?: return
        record = null
        try {
            rec.stop()   // unblocks the read so the join below succeeds fast
        } catch (e: Exception) { /* already stopped */ }
        worker?.join(2000)
        worker = null
        rec.release()    // released only after the reader thread is gone
    }
}

/** Frame loudness in dBFS (full scale = 32767). Digital silence ≈ -Infinity. */
fun frameDbfs(frame: ShortArray): Double {
    if (frame.isEmpty()) return -120.0
    var sum = 0.0
    for (s in frame) sum += s.toDouble() * s
    val rms = kotlin.math.sqrt(sum / frame.size)
    if (rms <= 0.0) return -120.0
    return 20.0 * kotlin.math.log10(rms / 32767.0)
}
