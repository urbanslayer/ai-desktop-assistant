package dev.riko.companion.listen

import android.util.Log
import dev.riko.companion.audio.FrameSource
import dev.riko.companion.audio.frameDbfs
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * A2 listen modes: always (Silero VAD segments) and wake_word (VAD + the
 * name gate, which the SESSION runs on the transcript — the gate needs the
 * words). Push-to-talk keeps working in every mode: while this controller
 * owns the mic, the button TAPS THE SAME STREAM (voice-input skill: only the
 * reader thread touches the audio stream), and its clip is source="ptt" —
 * never gated, keeps its chips (branch on the SOURCE, not the mode).
 *
 * Echo rule (skill): hold while she thinks/speaks with the mic WARM, then
 * resume echo_tail_ms after her clip's terminal, priming the segmenter with
 * ~300 ms of audio recorded during the tail so words said across the resume
 * reach the next clip.
 *
 * No VAD status chip before the filter passes: accepted segments go to
 * onClip; ignored/dropped ones are logcat-only (tag Riko).
 */
class VadConfig(
    // character_config.yaml desktop.always_listen defaults:
    val threshold: Double = 0.5,
    val minSpeechMs: Double = 200.0,
    val silenceMs: Double = 800.0,
    val preRollMs: Double = 300.0,
    val maxSeconds: Double = 30.0,
    val minVoicedMs: Double = 500.0,
    val echoTailMs: Double = 200.0,
    // mic-muted detection (docs/ANDROID.md A2): > 3 s of digital silence
    val muteAfterMs: Double = 3000.0,
    val muteDbfs: Double = -85.0,
)

class AlwaysListenController(
    override val mode: ListenMode,
    private val source: FrameSource,
    private val scorer: FrameScorer,
    private val cfg: VadConfig,
    private val callback: ListenController.Callback,
) : ListenController, FrameSource.Listener {

    private val segmenter = Segmenter(
        cfg.threshold, cfg.minSpeechMs, cfg.silenceMs,
        cfg.preRollMs, cfg.maxSeconds, cfg.minVoicedMs,
    )

    // ── cross-thread flags (effects always applied on the reader thread) ──
    @Volatile
    private var held = false
    private var tailFramesLeft = 0
    @Volatile
    private var tailArmed = false
    @Volatile
    private var pttTapping = false
    @Volatile
    var muted = false
        private set
    @Volatile
    private var running = false
    private var errorReported = false

    // reader-thread-only
    private var lastHeld = false
    private var lastSpeech = false
    private var silenceAccumMs = 0.0
    private var hbFrames = 0
    private var hbPeak = -120.0
    private val tail = ArrayDeque<ShortArray>()

    // ptt tap buffer (written by the reader, swapped out from the UI thread)
    private val pttBuffer = ByteArrayOutputStream()
    private val pttLock = Any()

    override fun start() {
        running = true
        errorReported = false
        source.start(this)
    }

    override fun stop() {
        running = false
        tailArmed = false
        pttTapping = false
        source.stop()   // joins the reader thread; it alone releases the mic
    }

    /** She started thinking/speaking (true) or her clip hit its terminal. */
    override fun setHeld(busy: Boolean) {
        if (busy) {
            held = true
            tailArmed = false
        } else {
            // resume after the echo tail, mic kept warm the whole time
            tailFramesLeft = Vad.frameCount(cfg.echoTailMs)
            held = false
            tailArmed = true
        }
    }

    override fun startPttTap() {
        synchronized(pttLock) { pttBuffer.reset() }
        pttTapping = true
    }

    override fun stopPttTap(): ByteArray {
        pttTapping = false
        synchronized(pttLock) { return pttBuffer.toByteArray() }
    }

    /** FrameSource.Listener — the reader thread is the ONLY consumer. */
    override fun onFrame(frame: ShortArray) {
        if (!running) return
        if (pttTapping) {
            val bytes = ByteArray(frame.size * 2)
            val bb = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
            for (s in frame) bb.putShort(s)
            synchronized(pttLock) { pttBuffer.write(bytes) }
        }

        // hold transitions run here so the scorer/segmenter stay single-thread
        if (held && !lastHeld) {
            tail.clear()
            scorer.reset()
            segmenter.reset()
        }
        lastHeld = held

        if (held) {
            rememberTail(frame)
            return
        }
        if (tailArmed) {
            rememberTail(frame)
            tailFramesLeft -= 1
            if (tailFramesLeft <= 0) {
                tailArmed = false
                // resume: fresh detector state, ring primed with the tail —
                // words said during it still reach the next segment
                val primed = tail.toList()
                tail.clear()
                scorer.reset()
                segmenter.reset()
                segmenter.prime(primed.takeLast(segmenter.preRoll + segmenter.needSpeech))
            }
            return
        }

        // mic-muted detection (only while we are actually listening)
        val db = frameDbfs(frame)
        hbFrames += 1
        if (db > hbPeak) hbPeak = db
        if (hbFrames >= 100) {   // ~3.2 s at 32 ms/frame: keep the VAD visible
            Log.d(TAG, "vad alive: %d frames, peak %.1f dBFS".format(hbFrames, hbPeak))
            hbFrames = 0; hbPeak = -120.0
        }
        if (db > cfg.muteDbfs) {
            silenceAccumMs = 0.0
            if (muted) {
                muted = false
                Log.i(TAG, "mic signal back — resuming segmentation")
                callback.onMutedChanged(false)
            }
        } else {
            silenceAccumMs += Vad.FRAME_MS
            if (!muted && silenceAccumMs >= cfg.muteAfterMs) {
                muted = true
                segmenter.reset()   // pause segmenting; the mic stays warm
                Log.i(TAG, "mic muted (digital silence %.1fs) — pausing segmentation"
                    .format(silenceAccumMs))
                callback.onMutedChanged(true)
            }
            if (muted) return
        }

        val end = segmenter.push(frame, scorer.prob(frame).toDouble())
        // A5 presence: fire once at the START of an utterance (someone is
        // clearly there — don't wait for the clip to finish).
        val speaking = segmenter.speaking()
        if (speaking && !lastSpeech) callback.onSpeechStart()
        lastSpeech = speaking
        if (end == null) return
        if (end.audio == null) {
            // a cough blip or a door: the noise filter never even sees it
            Log.d(TAG, "segment dropped: only %.2fs voiced".format(end.voicedSeconds))
        } else {
            val pcm = ByteArray(end.audio.size * 2)
            val bb = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN)
            for (s in end.audio) bb.putShort(s)
            Log.d(TAG, "segment %.2fs (%.2fs voiced @ %.2f)".format(end.seconds, end.voicedSeconds, end.meanProb))
            callback.onClip(pcm, "vad", end.voicedSeconds, end.meanProb)
        }
    }

    override fun onError(message: String) {
        if (errorReported) return
        errorReported = true
        Log.w(TAG, "dead mic: $message")
        callback.onMicError(message)
    }

    private fun rememberTail(frame: ShortArray) {
        tail.addLast(frame)
        // a tail longer than the pre-roll can ever use is pure memory
        while (tail.size > segmenter.preRoll + segmenter.needSpeech + 8) tail.removeFirst()
    }

    companion object {
        private const val TAG = "Riko"
    }
}
