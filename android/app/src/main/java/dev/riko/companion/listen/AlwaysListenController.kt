package dev.riko.companion.listen

import android.util.Log
import dev.riko.companion.audio.FrameSource
import dev.riko.companion.audio.frameDbfs
import dev.riko.companion.core.Diag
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
    /**
     * A7: the on-device wake-word pipeline, set in wake_word mode when at
     * least one persona head loaded. NO audio reaches ASR unless a wake
     * word armed the capture or the follow-up window is open (docs:
     * A7 decisions); with no head the A2 text-name-gate behavior stays.
     */
    private val wake: WakeFeed? = null,
    /** The session's follow-up window (gateWindow): A2 composition. NOTE
     * (A7f): that is the Settings "follow-up window" (default 12 s, opens
     * after an accepted reply). It is a DIFFERENT thing from the post-"yes?"
     * listen window below — docs/ANDROID.md A7 keeps the two separate. */
    private val followUpOpen: () -> Boolean = { false },
    /** "yes?" listen window after a wake word with nothing after it
     *  (docs/ANDROID.md A7: up to 6 s — NOT the follow-up-window setting). */
    private val wakeListenMs: Long = WAKE_LISTEN_WINDOW_MS,
    /** A7g: hard cap on the armed capture after a fire — continuous speech
     *  (a TV/video never pauses for the VAD's silence rule) must not run to
     *  the segmenter's 30 s ceiling; the clip is cut at this length, sent,
     *  and the ASR name check decides. */
    private val wakeMaxCaptureMs: Long = WAKE_MAX_CAPTURE_MS,
    private val clock: () -> Long = System::currentTimeMillis,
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
    // T2 mic revive: when the mute started, and whether the current mute
    // episode survived a stream reopen (then the signal-back line says so).
    @Volatile
    private var mutedSinceMs = 0L
    @Volatile
    private var reopenedWhileMuted = false
    @Volatile
    private var running = false
    private var errorReported = false

    // reader-thread-only
    private var lastHeld = false
    private var lastSpeech = false
    private var silenceAccumMs = 0.0
    private var hbFrames = 0
    private var hbCycles = 0
    private var hbPeak = -120.0
    private val tail = ArrayDeque<ShortArray>()

    // ptt tap buffer (written by the reader, swapped out from the UI thread)
    private val pttBuffer = ByteArrayOutputStream()
    private val pttLock = Any()

    // ── A7 wake-word capture arming (reader-thread only) ──
    private var armed = false
    private var lastWakePersona = ""
    /** A7g: frames left of [wakeMaxCaptureMs] once armed; -1 = unused. */
    private var armedCapFrames = -1
    @Volatile
    private var listenUntilMs = 0L

    /**
     * A7d fix: the fire is computed on the oww worker and delivered on the
     * NEXT reader frame — under load (continuous speech = the gate stays
     * open, A7c CPU caveat) the worker can lag long enough that the whole
     * "hey <name> <request>" segment has already CLOSED before the fire
     * arrives. The old code then answered that fire with "yes?" and silently
     * dropped the segment that contained the actual request: the owner's
     * "wake word does nothing" (docs/ANDROID.md A7d). Keep the last unarmed
     * dropped segment so a late fire can replay it instead.
     */
    private var lastDroppedEnd: SegmentEnd? = null
    private var lastDroppedAtMs = 0L

    override fun start() {
        running = true
        errorReported = false
        Diag.event("listen", "start mode=$mode wake=${wake != null}")
        source.start(this)
    }

    override fun stop() {
        running = false
        tailArmed = false
        pttTapping = false
        Diag.event("listen", "stop mode=$mode")
        source.stop()   // joins the reader thread; it alone releases the mic
        wake?.stop()    // A7c: the openWakeWord worker ends with the controller
        // MEM1: stop() is terminal — free the native models too. Before this
        // every persona-switch/mode rebuild leaked its Silero + front-end +
        // head ORT sessions on top of the next generation's set.
        wake?.close()
        if (!scorerClosed) {          // reopenStream never stops the scorer
            scorerClosed = true
            scorer.close()
        }
    }

    private var scorerClosed = false

    /**
     * T2 mic revive (reviewer must-fix): Android 11's while-in-use mic rule
     * freezes a backgrounded app's AudioRecord into pure digital zeros, and
     * the stream STAYS at zeros after the app returns — only reopening heals
     * it. Reopening the stream in place suffices: the controller, models and
     * wake pipeline stay warm. The mute state survives the reopen, so the
     * "mic muted" chip clears only when real samples come back through the
     * new stream. Callers rate-limit (MicRevive, >= 10 s) and must not call
     * this from a frame callback. Returns the silence duration so far in ms
     * (0 when not currently muted); throws like start() when the mic dies.
     */
    @Synchronized
    fun reopenStream(): Long {
        if (!running) return 0L
        val silentMs = if (muted) System.currentTimeMillis() - mutedSinceMs else 0L
        source.stop()
        silenceAccumMs = 0.0
        segmenter.reset()
        source.start(this)
        reopenedWhileMuted = muted
        Diag.event("mic", "stream reopened (muted=$muted)")
        return silentMs.coerceAtLeast(0L)
    }

    /** She started thinking/speaking (true) or her clip hit its terminal. */
    override fun setHeld(busy: Boolean) {
        Diag.event("listen", if (busy) "hold on (thinking/speaking)" else "hold off (echo tail)")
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
            wake?.reset()          // A7: fresh warm-up when the ears close
            lastDroppedEnd = null  // A7d: audio before her voice is stale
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
                wake?.reset()      // A7: the resume gets fresh detector state
                armed = false
                armedCapFrames = -1
                lastDroppedEnd = null
                // A7f BUG 1: an OPEN post-"yes?" listen window survives the
                // echo hold. It is a promise to the owner ("say it now"),
                // made by the controller or by the session AT/while she is
                // speaking (the yes? prompt itself goes through this hold) —
                // the old blanket `listenUntilMs = 0` here wiped a window
                // opened 150 ms earlier, and the owner's follow-up utterance
                // 4.8 s later died as "segment ignored (not armed)"
                // (docs/ANDROID.md A7f). With the window open we also skip
                // the tail priming: primed audio is HER voice, and feeding
                // it to the segmenter would let her own echo spend the
                // window on a garbage clip.
                if (listenUntilMs > clock()) {
                    Diag.event("listen", "resume keeps open post-wake window")
                } else {
                    listenUntilMs = 0
                    segmenter.prime(primed.takeLast(segmenter.preRoll + segmenter.needSpeech))
                }
            }
            return
        }

        // mic-muted detection (only while we are actually listening)
        val db = frameDbfs(frame)
        hbFrames += 1
        if (db > hbPeak) hbPeak = db
        if (hbFrames >= 100) {   // ~3.2 s at 32 ms/frame: keep the VAD visible
            Log.d(TAG, "vad alive: %d frames, peak %.1f dBFS".format(hbFrames, hbPeak))
            hbCycles += 1
            if (hbCycles >= 9) { // ~30 s: one line in the rolling diag log
                Diag.event("vad", "alive frames=$hbFrames peak=%.1f dBFS".format(hbPeak))
                hbCycles = 0
            }
            hbFrames = 0; hbPeak = -120.0
        }
        if (db > cfg.muteDbfs) {
            silenceAccumMs = 0.0
            if (muted) {
                muted = false
                if (reopenedWhileMuted) {
                    reopenedWhileMuted = false
                    val silentS =
                        (System.currentTimeMillis() - mutedSinceMs).coerceAtLeast(0L) / 1000.0
                    Log.i(TAG, "mic reopened after background (was silent %.1fs) — signal back"
                        .format(silentS))
                    Diag.event(
                        "mic",
                        "[mic] reopened after background (was silent %.0fs) — signal back"
                            .format(silentS),
                    )
                } else {
                    Log.i(TAG, "mic signal back — resuming segmentation")
                    Diag.event("mic", "signal back — segmentation resumed")
                }
                callback.onMutedChanged(false)
            }
        } else {
            silenceAccumMs += Vad.FRAME_MS
            if (!muted && silenceAccumMs >= cfg.muteAfterMs) {
                muted = true
                mutedSinceMs = System.currentTimeMillis()
                segmenter.reset()   // pause segmenting; the mic stays warm
                Log.i(TAG, "mic muted (digital silence %.1fs) — pausing segmentation"
                    .format(silenceAccumMs))
                Diag.event("mic", "muted (digital silence %.1fs) — segmentation paused"
                    .format(silenceAccumMs))
                callback.onMutedChanged(true)
            }
            if (muted) return
        }

        // A7c: score Silero ONCE per frame. The wake gate decides from the
        // same probability when the openWakeWord front end may run (quiet
        // room = front end OFF, A7c CPU fix); the segmenter segments the
        // frame. One stream, one consumer (voice-input skill rule): the
        // reader thread only runs the gate + a PCM copy into its queue.
        val prob = scorer.prob(frame).toDouble()
        wake?.onFrame(frame, prob.toFloat())

        val end = segmenter.push(frame, prob)
        // A5 presence: fire once at the START of an utterance (someone is
        // clearly there — don't wait for the clip to finish).
        val speaking = segmenter.speaking()
        if (speaking && !lastSpeech) callback.onSpeechStart()
        lastSpeech = speaking
        expireListenWindow()
        if (wake != null && mode == ListenMode.WAKE_WORD) {
            if (end != null) {
                routeWakeSegment(end)
                return
            }
            // A7g: armed and the speaker never pauses (video/TV speech) —
            // the VAD's silence rule would run the segment to its 30 s
            // ceiling (device log: 28 s of video captured behind one fire).
            // Cut at the cap, send what is there, let the ASR name check
            // decide in the session.
            if (armed && armedCapFrames >= 0 && segmenter.speaking()) {
                armedCapFrames -= 1
                if (armedCapFrames <= 0) {
                    armedCapFrames = -1
                    val cut = segmenter.forceClose()
                    if (cut != null) {
                        Diag.event(
                            "wake",
                            "capture cap %.1fs reached — cut and sent (%.2fs voiced)"
                                .format(wakeMaxCaptureMs / 1000.0, cut.voicedSeconds),
                        )
                        routeWakeSegment(cut)
                    } else {
                        armed = false
                    }
                }
            }
            return
        }
        if (end == null) return
        if (end.audio == null) {
            // a cough blip or a door: the noise filter never even sees it
            Log.d(TAG, "segment dropped: only %.2fs voiced".format(end.voicedSeconds))
        } else {
            Diag.event("vad", "segment sent %.2fs (%.2fs voiced)".format(end.seconds, end.voicedSeconds))
            callback.onClip(pcmOf(end), "vad", end.voicedSeconds, end.meanProb)
        }
    }

    /** A7: segments in wake_word mode reach ASR only armed or window-open. */
    private fun routeWakeSegment(end: SegmentEnd) {
        val now = clock()
        when {
            armed -> {
                armed = false
                armedCapFrames = -1            // A7g: cap served (or disarmed)
                lastDroppedEnd = null
                if (end.audio == null) {
                    Log.i(TAG, "wake armed, only %.2fs voiced — nothing followed"
                        .format(end.voicedSeconds))
                    Diag.event("wake", "armed segment: only %.2fs voiced — nothing followed"
                        .format(end.voicedSeconds))
                    callback.onWakeNothing(lastWakePersona)
                    listenUntilMs = now + wakeListenMs
                } else {
                    Log.i(TAG, "wake clip: %.2fs (%.2fs voiced)".format(end.seconds, end.voicedSeconds))
                    Diag.event("wake", "clip sent %.2fs (%.2fs voiced)".format(end.seconds, end.voicedSeconds))
                    callback.onClip(pcmOf(end), "wake", end.voicedSeconds, end.meanProb)
                }
            }
            listenUntilMs > 0 && now < listenUntilMs -> {
                listenUntilMs = 0
                if (end.audio == null) {
                    Log.d(TAG, "post-wake blip dropped: %.2fs voiced".format(end.voicedSeconds))
                    Diag.event("wake", "post-wake blip dropped: %.2fs voiced".format(end.voicedSeconds))
                } else {
                    Diag.event("wake", "follow-up clip sent %.2fs (%.2fs voiced)"
                        .format(end.seconds, end.voicedSeconds))
                    callback.onClip(pcmOf(end), "wake_follow", end.voicedSeconds, end.meanProb)
                }
            }
            followUpOpen() -> {
                // A2 composition: the session's follow-up window is open,
                // the gate there re-accepts and restarts it
                if (end.audio == null) {
                    Log.d(TAG, "segment dropped: only %.2fs voiced".format(end.voicedSeconds))
                } else {
                    Diag.event("vad", "follow-up-window segment sent %.2fs (%.2fs voiced)"
                        .format(end.seconds, end.voicedSeconds))
                    callback.onClip(pcmOf(end), "vad", end.voicedSeconds, end.meanProb)
                }
            }
            else -> {
                Log.i(TAG, "segment ignored (not armed): %.2fs voiced".format(end.voicedSeconds))
                Diag.event("wake", "segment ignored (not armed): %.2fs voiced".format(end.voicedSeconds))
                if (end.audio != null) {
                    // A7d: keep it — a wake fire arriving within LATE_FIRE_REPLAY_MS
                    // of this drop replays it instead of asking "yes?" again.
                    lastDroppedEnd = end
                    lastDroppedAtMs = now
                }
            }
        }
    }

    /** wake detector fired (reader thread): arm the capture or ask "yes?" */
    private fun onWakeFired(personaId: String, score: Float) {
        if (held) {
            // A7f: the UI thread closed the ears between the gate check at
            // the top of onFrame and this delivery (a turn started) — the
            // audio ahead is her voice, not the owner's. Explain the
            // above-threshold score instead of vanishing (task A7f-3).
            Diag.event("wake", "fire suppressed: busy — turn in flight " +
                "persona=$personaId score=%.2f".format(score))
            return
        }
        lastWakePersona = personaId
        callback.onWake(personaId, score)
        if (segmenter.speaking()) {
            armed = true
            armedCapFrames = Vad.frameCount(wakeMaxCaptureMs.toDouble())  // A7g
            listenUntilMs = 0
            lastDroppedEnd = null
            Log.i(TAG, "wake: capture armed through VAD end (cap %.0fs)"
                .format(wakeMaxCaptureMs / 1000.0))
            Diag.event("wake", "fire persona=$personaId score=%.2f — armed through VAD end, "
                .format(score) + "cap %.0fs".format(wakeMaxCaptureMs / 1000.0))
        } else {
            val dropped = lastDroppedEnd
            val late = dropped != null && clock() - lastDroppedAtMs <= LATE_FIRE_REPLAY_MS
            if (late && dropped != null) {
                // A7d: the fire was computed while this segment (the whole
                // "hey <name> <request>") was still open but arrived after it
                // closed unheard — send it now as the wake clip.
                lastDroppedEnd = null
                listenUntilMs = 0
                Log.i(TAG, "wake: late fire — replaying the just-dropped segment (%.2fs voiced)"
                    .format(dropped.voicedSeconds))
                Diag.event("wake", "fire persona=$personaId score=%.2f late — replaying dropped %.2fs voiced"
                    .format(score, dropped.voicedSeconds))
                callback.onClip(pcmOf(dropped), "wake", dropped.voicedSeconds, dropped.meanProb)
            } else {
                // the phrase finished (and closed its segment) with nothing after
                callback.onWakeNothing(personaId)
                listenUntilMs = clock() + wakeListenMs
                Log.i(TAG, "wake: nothing after the phrase — listening %.0fs"
                    .format(wakeListenMs / 1000.0))
                Diag.event("wake", "fire persona=$personaId score=%.2f — nothing after phrase, "
                    .format(score) + "listening %.0fs".format(wakeListenMs / 1000.0))
            }
        }
    }

    /** "yes?" listen window expired with no utterance. */
    private fun expireListenWindow() {
        val until = listenUntilMs
        if (until > 0 && clock() >= until) {
            listenUntilMs = 0
            Log.i(TAG, "post-wake listen window closed unheard")
            Diag.event("wake", "post-wake listen window closed unheard")
        }
    }

    /** Session-side "yes?" was shown: take the next utterance without a
     *  wake word (the 6 s listen window). */
    override fun allowNextUtterance(ms: Long) {
        listenUntilMs = clock() + ms
    }

    private fun pcmOf(end: SegmentEnd): ByteArray {
        val pcm = ByteArray(end.audio!!.size * 2)
        val bb = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN)
        for (s in end.audio!!) bb.putShort(s)
        return pcm
    }

    init {
        wake?.onFire = ::onWakeFired
    }

    override fun onError(message: String) {
        if (errorReported) return
        errorReported = true
        Log.w(TAG, "dead mic: $message")
        Diag.event("mic", "error: $message")
        callback.onMicError(message)
    }

    private fun rememberTail(frame: ShortArray) {
        tail.addLast(frame)
        // a tail longer than the pre-roll can ever use is pure memory
        while (tail.size > segmenter.preRoll + segmenter.needSpeech + 8) tail.removeFirst()
    }

    companion object {
        private const val TAG = "Riko"

        /** A7d: how fresh a dropped unarmed segment must be for a late fire
         *  to replay it as the wake clip (covers worker lag + fire delivery). */
        const val LATE_FIRE_REPLAY_MS = 3_000L

        /** A7 / docs/ANDROID.md: after a wake phrase with nothing after it
         *  she shows "yes?" + chime and listens this long for the request.
         *  A7f: ONE constant — the controller default AND the activity's
         *  allowNextUtterance call use it (the session's 12 s follow-up
         *  window after an accepted reply is the Settings knob
         *  followUpSeconds, a different thing). */
        const val WAKE_LISTEN_WINDOW_MS = 6_000L

        /** A7g: max speech captured after a wake fire (owner log: 28 s of
         *  video speech rode one fire to ASR). Continuous speech is cut and
         *  sent at this length; the session's name check decides. */
        const val WAKE_MAX_CAPTURE_MS = 12_000L
    }
}
