package dev.riko.companion.listen

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.util.Log
import dev.riko.companion.core.Diag
import java.nio.FloatBuffer
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit
import kotlin.math.max

/**
 * One persona's wake-word head: ONNX [1, 16, 96] → raw probability.
 * The pretrained openWakeWord heads are CC BY-NC-SA and NEVER ship in the
 * APK — the trained heads come from the hub
 * (`GET /api/personas/<id>/wakeword`) at runtime.
 */
class OwwHead private constructor(
    val personaId: String,
    private val env: OrtEnvironment,
    private val session: OrtSession,
    private val inputName: String,
) {
    /** raw model probability for the newest 16 embeddings (model.py:300-314) */
    fun predict(features: FloatArray): Float {
        val tensor = OnnxTensor.createTensor(
            env, FloatBuffer.wrap(features),
            longArrayOf(1, OwwFrontEnd.FEATURE_WINDOW.toLong(), OwwFrontEnd.EMBEDDING_DIM.toLong()),
        )
        val out = session.run(mapOf(inputName to tensor))
        return try {
            // onnxruntime unwraps by rank: shape [1] -> float[], [1,1] -> float[][]
            when (val v = out[0].value) {
                is FloatArray -> v[0]
                is Array<*> -> {
                    val row = v[0]
                    when (row) {
                        is FloatArray -> row[0]
                        is Number -> row.toFloat()
                        else -> error("unexpected head row: ${row?.javaClass}")
                    }
                }
                else -> error("unexpected head output: ${v.javaClass}")
            }
        } finally {
            tensor.close()
            out.close()
        }
    }

    /** MEM1: idempotent — controller.stop + pipeline.close must not double-free. */
    private var closed = false

    fun close() {
        if (closed) return
        closed = true
        session.close()
    }

    companion object {
        fun create(personaId: String, modelBytes: ByteArray): OwwHead {
            val env = OrtEnvironment.getEnvironment()
            val opts = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(1)
                setInterOpNumThreads(1)
            }
            val s = env.createSession(modelBytes, opts)
            check(s.inputNames.size == 1) { "wake head must have one input" }
            return OwwHead(personaId, env, s, s.inputNames.first())
        }

        private fun input0(s: OrtSession) = s.inputNames.first()
    }
}

/**
 * Detection state machine over per-chunk head scores — the semantics of
 * openWakeWord `Model.predict` (v0.6.0 model.py:280-386) with the
 * docs/ANDROID.md A7 decisions (threshold 0.5 — A7b: per-head thresholds
 * travel with the heads via `wakeword.threshold`; refractory 2 s):
 *
 *  - warm-up: raw scores are reported 0.0 while fewer than 5 chunks were
 *    reported (model.py:330-333);
 *  - reported value = raw, then patience: `patience` consecutive raw chunks
 *    (this one included) must sit >= threshold before a fire. A7f: the
 *    DEFAULT is 1 (single frame, [DEFAULT_PATIENCE]) — openWakeWord's own
 *    prediction has no patience, and the hub's per-head thresholds
 *    (`tools/wakeword/pick_threshold.py`) were evaluated single-frame, so
 *    A7b's patience 2 silently swallowed every isolated real-speech peak
 *    (owner: window max 0.70 over threshold 0.52, no fire, docs/ANDROID.md
 *    A7f). patience > 1 stays available for noisier placements;
 *  - reported values enter the buffer (model.py:362-363);
 *  - fire = reported >= threshold, suppressed for `refractoryMs` after any
 *    fire of ANY head (the A7 refractory; the reference's debounce_time is
 *    per-label and frame-window based, ours is a wall-clock 2 s window);
 *  - A7f: every raw score >= threshold that does NOT fire reports itself
 *    through [onSuppression] (warm-up / patience / refractory), so the
 *    diag log explains any above-threshold window max.
 *
 * Pure Kotlin: fake score streams drive it in tests. Not thread-safe by
 * design — the riko-oww worker thread owns it via [OwwScorer] (A7c).
 */
class WakeDetector(
    val headPersonaIds: List<String>,
    val threshold: Float = 0.5f,
    /** A7b: per-persona thresholds shipped with the heads (wakeword.threshold).
     * A persona missing here falls back to [threshold]. */
    val thresholds: Map<String, Float> = emptyMap(),
    /** A7f: 1 = single frame fires (openWakeWord default, [DEFAULT_PATIENCE]). */
    val patience: Int = DEFAULT_PATIENCE,
    val refractoryMs: Long = 2_000,
    private val nowMs: () -> Long = System::currentTimeMillis,
) {
    class HeadState {
        /** raw scores, newest last; maxlen 30 like model.py:198 */
        val raw = ArrayDeque<Float>()
    }

    private val states = headPersonaIds.associateWith { HeadState() }
    private var refractoryUntil = 0L

    /**
     * A7f: called on the scoring thread for every raw score >= threshold
     * that did not produce a fire: (personaId, rawScore, reason). The shell
     * wires it to the diag log (`fire suppressed: <reason>`). Rate-limited
     * inside: at most one report per persona+reason per [refractoryMs].
     */
    var onSuppression: ((personaId: String, score: Float, reason: String) -> Unit)? = null
    private val lastSuppressionAt = HashMap<String, Long>()

    /** A7b: effective cutoff for one head. (A7d: public for the diag log line.) */
    fun thresholdFor(personaId: String): Float = thresholds[personaId] ?: threshold

    /** One prediction chunk of raw per-head scores; returns the fired head. */
    fun update(raw: Map<String, Float>): String? {
        var fired: String? = null
        var firedScore = 0f
        // raw >= threshold but reported below it: explain WHY (A7f)
        val suppressed = ArrayList<Triple<String, Float, String>>()
        for ((personaId, st) in states) {
            val thr = thresholdFor(personaId)
            val score = raw[personaId] ?: 0f
            val warmUp = st.raw.size                         // length BEFORE append
            st.raw.addLast(score)                            // model.py:362-363
            if (st.raw.size > REPORT_BUFFER_MAX) st.raw.removeFirst()
            var reported = score
            // model.py:330-333 — the first 5 chunks of a fresh model are 0
            if (warmUp < WARM_UP_CHUNKS) reported = 0f
            // patience (A7f: default 1 = off): `patience` CONSECUTIVE raw
            // chunks (this one included) must sit >= threshold before a
            // fire. The reference reads its post-mask prediction buffer
            // (model.py:340-352), which cannot bootstrap from its own
            // zeroing; the documented intent says raw wins.
            if (reported != 0f && patience > 1) {
                val recent = lastN(st.raw, patience)
                if (recent.size < patience || recent.any { it < thr }) reported = 0f
            }
            if (reported >= thr) {
                if (reported > firedScore) {
                    fired = personaId
                    firedScore = reported
                }
            } else if (score >= thr) {
                suppressed += Triple(personaId, score, when {
                    warmUp < WARM_UP_CHUNKS ->
                        "warm-up ${WARM_UP_CHUNKS - warmUp} chunks left (threshold %.2f)".format(thr)
                    else ->
                        "patience $patience: neighbour chunk below %.2f".format(thr)
                })
            }
        }
        if (fired == null) {
            suppressed.forEach { reportSuppressed(it.first, it.second, it.third) }
            return null
        }
        val now = nowMs()
        if (now < refractoryUntil) {                         // A7: 2 s refractory
            reportSuppressed(
                fired, firedScore,
                "refractory %d ms left (persona=%s)".format(refractoryUntil - now, fired),
            )
            suppressed.forEach { reportSuppressed(it.first, it.second, it.third) }
            return null
        }
        refractoryUntil = now + refractoryMs
        return fired
    }

    private fun reportSuppressed(personaId: String, score: Float, reason: String) {
        val cb = onSuppression ?: return
        // rate limit per persona+kind so a long hot utterance cannot flood
        // the rolling log; the kind = the text up to the first digit/space
        val kind = reason.takeWhile { it.isLetter() || it == '-' }
        val key = "$personaId/$kind"
        val now = nowMs()
        val last = lastSuppressionAt[key] ?: Long.MIN_VALUE / 2
        if (now - last < refractoryMs.coerceAtLeast(1_000L)) return
        lastSuppressionAt[key] = now
        cb.invoke(personaId, score, reason)
    }

    /** after echo-hold / mode swap: fresh warm-up like Model.reset (model.py:226-229) */
    fun reset() {
        states.values.forEach { it.raw.clear() }
        refractoryUntil = 0
        lastSuppressionAt.clear()
    }

    private fun lastN(d: ArrayDeque<Float>, n: Int): List<Float> =
        d.drop(max(0, d.size - n))

    companion object {
        const val REPORT_BUFFER_MAX = 30               // model.py:198 deque(maxlen=30)

        /** model.py:330-333: chunks of a fresh model that stay reported 0 */
        const val WARM_UP_CHUNKS = 5

        /**
         * A7f: default patience = 1 (single frame). openWakeWord's own
         * `Model.predict` fires on a single chunk crossing the threshold,
         * and the hub's per-head thresholds were picked single-frame
         * (`tools/wakeword/pick_threshold.py`) — A7b's patience 2 required
         * TWO consecutive >= threshold chunks and silently ate isolated
         * peaks (owner's max 0.70 vs 0.52, no fire, no line). Raise it
         * only for a demonstrably noisier placement.
         */
        const val DEFAULT_PATIENCE = 1

        /**
         * A7b: effective cutoff for one head = the hub-supplied per-head
         * `wakeword.threshold` when present (else the locally configured
         * fallback), shifted by the Settings sensitivity offset
         * [-0.2, +0.2] and clamped to [0.2, 0.9]. Pure — unit-tested.
         */
        fun effectiveThreshold(
            hubThreshold: Float?,
            fallbackThreshold: Float,
            sensitivityOffset: Float,
        ): Float = ((hubThreshold ?: fallbackThreshold) + sensitivityOffset).coerceIn(0.2f, 0.9f)
    }
}

/**
 * A7c: VAD-gate state machine that decides when the (expensive) openWakeWord
 * front end may run. Silero's per-frame speech probability (already computed
 * for segmentation — the gate adds no inference) arms the front end on any
 * hint of speech and keeps it fed for [hangMs] after speech stops; on the
 * arm transition the gate hands back its raw-audio ring's last [catchUpMs]
 * so a "hey <name>" that started BEFORE the probability crossed the (low)
 * arm threshold is still fully scored.
 *
 * Semantics (docs/ANDROID.md A7c):
 *  - the ring always keeps the last [ringSeconds] (>= 2.5 s) of frames;
 *  - arm at a LOW probability ([armThreshold] 0.2 — misses nothing speechy,
 *    noise-only rooms rarely cross it);
 *  - hang: keep feeding [hangMs] after prob drops below the threshold, so
 *    the tail of the phrase + trailing chunks finish scoring;
 *  - catch-up on arm: the last [catchUpMs] of ring audio — >= 1.31 s, enough
 *    for the 76-frame mel window + 16 head embeddings
 *    (16*8*160 + 480 samples) — replayed after a front-end reset;
 *  - the machine is pure and drives from a fake probability stream in tests.
 */
class VadWakeGate(
    val armThreshold: Float = 0.2f,
    hangMs: Long = 1_500,
    ringSeconds: Double = 2.5,
    catchUpMs: Long = 1_350,
) {
    sealed interface Action {
        /** gate closed: nothing reaches the openWakeWord front end */
        object None : Action

        /** gate just opened: feed [catchUp] (newest last, this frame last)
         *  after resetting the front-end state, then keep feeding live frames */
        data class Arm(val catchUp: List<ShortArray>) : Action

        /** gate open (speech or hang window): feed this frame */
        object Feed : Action
    }

    val hangFrames = Vad.frameCount(hangMs.toDouble())
    val catchUpFrames = Vad.frameCount(catchUpMs.toDouble())
    private val ringCap = max(catchUpFrames + 2, Vad.frameCount(ringSeconds * 1000.0))
    private val ring = ArrayDeque<ShortArray>()
    private var hangLeft = 0

    var armed = false
        private set

    /**
     * Consume one mic frame + its Silero speech probability. Frames are
     * COPIED into the ring (the reader reuses its buffer). Cheap: one memcpy
     * + a couple of comparisons per 32 ms frame.
     */
    fun onFrame(frame: ShortArray, prob: Float): Action {
        ring.addLast(frame.copyOf())
        while (ring.size > ringCap) ring.removeFirst()
        if (prob >= armThreshold) {
            hangLeft = hangFrames
            if (!armed) {
                armed = true
                return Action.Arm(ring.takeLast(catchUpFrames).map { it.copyOf() })
            }
            return Action.Feed
        }
        if (armed) {
            hangLeft -= 1
            if (hangLeft <= 0) armed = false
            return Action.Feed       // the frame at hang expiry still gets fed
        }
        return Action.None
    }

    /** hold/mode change: closed gate, ring emptied (fresh audio after resume). */
    fun reset() {
        armed = false
        hangLeft = 0
        ring.clear()
    }
}

/**
 * A7c: the synchronous openWakeWord scoring path — frames → [OwwFrontEnd] →
 * every head → [WakeDetector] → fires. Prediction per chunk mirrors
 * `Model.predict` (model.py:287-302): on a boundary the newest 16-embedding
 * window is scored; when several windows were produced by one oversized
 * feed, the max over the shifted windows wins.
 *
 * NOT thread-safe by design: exactly one consumer — in production the
 * dedicated low-priority [WakePipeline] worker; tests feed it inline.
 * On-device the front end costs ~56 ms of the 80 ms chunk budget on the
 * Show (A7a measurement), which is why it never touches the mic reader
 * thread and only runs while the [VadWakeGate] is open.
 */
interface WakeScorer {
    /** feed one frame (any length); returns the chunks that fired */
    fun feed(frame: ShortArray): List<WakeFire>

    /** fresh front-end buffers AND fresh detector warm-up (echo hold / resume) */
    fun reset()

    /** A7c gate arm: fresh front-end buffers, detector KEEPS its warm-up */
    fun primeFrontEnd()

    /** A7e: the VAD gate just closed — emit the window summary (no-op without a window) */
    fun endWindow() {}

    fun close()
}

/** One fired wake word. */
data class WakeFire(val personaId: String, val score: Float)

class OwwScorer(
    val frontEnd: OwwFrontEnd,
    private val heads: List<OwwHead>,
    private val detector: WakeDetector,
    /** A7e: per-gate-window summary + optional clip tap (null = off) */
    private val window: WakeWindow? = null,
) : WakeScorer {
    /** fed to the caller at each scored chunk (raw per-head scores, newest only) */
    var onChunk: ((Map<String, Float>) -> Unit)? = null

    // timing stats (the A7 budget log; owned by the single consumer thread)
    private var budgetFrames = 0
    private var budgetMs = 0.0
    var chunks = 0L; private set
    var lateChunks = 0L; private set

    /** Feed one frame (any length; the mic hands over 512-sample frames). */
    override fun feed(frame: ShortArray): List<WakeFire> {
        val t0 = System.nanoTime()
        window?.frame(frame)                      // A7e clip PCM (cheap memcpy)
        val processed = frontEnd.process(frame)
        if (processed < OwwFrontEnd.CHUNK_SAMPLES) return emptyList()
        val windows = processed / OwwFrontEnd.CHUNK_SAMPLES
        val results = HashMap<String, Float>(heads.size)
        for (head in heads) {
            var best = 0f
            for (i in (windows - 1) downTo 0) {        // model.py:287-298
                // get_features(16, start_ndx=-16-i): the newest window for
                // i=0, shifted one embedding back per extra window
                val feats = frontEnd.features(
                    OwwFrontEnd.FEATURE_WINDOW,
                    startNdx = -(OwwFrontEnd.FEATURE_WINDOW + i),
                ) ?: continue
                best = max(best, head.predict(feats))
            }
            results[head.personaId] = best
        }
        onChunk?.invoke(results)
        // A7e: per-window MAX per head lands in the single summary line the
        // gate close emits (see WakeWindow) — replaces A7d's per-chunk
        // score>=0.3 lines, which missed every sub-0.3 real-life attempt.
        window?.chunk(results)
        val fired = detector.update(results)
        if (fired != null) window?.noteFire(fired, results.getValue(fired))  // A7g tag
        val ms = (System.nanoTime() - t0) / 1e6
        chunks += 1
        if (ms > CHUNK_BUDGET_MS) lateChunks += 1
        budgetMs += ms
        budgetFrames += 1
        if (budgetFrames >= 25) {                      // ~2 s of audio
            val avg = budgetMs / budgetFrames
            Log.d(
                TAG, "wake pipeline: %.1f ms/chunk avg (80 ms budget, %.1f%%), "
                    .format(avg, avg / CHUNK_BUDGET_MS * 100.0) +
                    "late %d/%d".format(lateChunks, chunks),
            )
            budgetFrames = 0
            budgetMs = 0.0
        }
        if (fired != null) {
            val score = results.getValue(fired)
            Log.i(TAG, "wake word: $fired @ %.2f".format(score))
            return listOf(WakeFire(fired, score))
        }
        return emptyList()
    }

    /** fresh front-end buffers AND fresh detector warm-up (echo hold / resume). */
    override fun reset() {
        frontEnd.reset()
        detector.reset()
        window?.cancel()                          // A7e: held audio is stale
    }

    /** A7c: fresh front-end buffers on each gate arm; the detector KEEPS its
     *  warm-up so the catch-up replay can score (and fire) immediately. */
    override fun primeFrontEnd() {
        window?.arm()                             // A7e: new window starts at the arm
        frontEnd.reset()
    }

    /** A7e: gate closed — flush the window summary (+ clip if opted in). */
    override fun endWindow() {
        window?.close()
    }

    override fun close() {
        if (closed) return
        closed = true
        heads.forEach { it.close() }
        frontEnd.close()
    }

    /** MEM1: stop() + close() must free the ORT sessions exactly once. */
    private var closed = false

    companion object {
        private const val TAG = "Riko"
        private const val CHUNK_BUDGET_MS = 80.0
    }
}

/**
 * What [AlwaysListenController] needs from the wake pipeline (interface so
 * tests can drive fires without ONNX models). A7c: [onFrame] also carries
 * the Silero speech probability of the SAME frame — the gate decides from it
 * whether the openWakeWord front end may run (quiet room = front end off).
 */
interface WakeFeed {
    /** set before start(); called on the reader thread at each fire */
    var onFire: ((personaId: String, score: Float) -> Unit)?

    /** called on the mic reader thread for every live frame */
    fun onFrame(frame: ShortArray, speechProb: Float)

    fun reset()
    /** tear the worker down; safe to call once after [onFrame] stopped flowing */
    fun stop() {}

    /**
     * MEM1: release the ONNX sessions (front end + heads). [stop] only ends
     * the worker thread; every controller rebuild (persona switch, mode
     * change) used to leak the whole set — the 12:55Z incident process
     * carried TWO generation sets when the killer took it. Safe to call twice.
     */
    fun close() {}
}

/**
 * Reader-thread facade: the mic reader only runs the cheap [VadWakeGate]
 * state machine and COPIES PCM into a bounded queue; ALL openWakeWord
 * inference runs on one dedicated low-priority worker thread (A7c rule:
 * the reader thread must never be late for AudioRecord). Queue overflow
 * drops the OLDEST frames (stale audio is worthless; real-time audio is
 * not backpressure-able) and logs once per open gate.
 *
 * Fires are computed on the worker but delivered on the NEXT reader frame —
 * [WakeFeed.onFire] keeps its documented reader-thread contract, and
 * [AlwaysListenController]'s reader-only arming state stays race-free.
 */
class WakePipeline(
    private val scorer: WakeScorer,
    private val gate: VadWakeGate = VadWakeGate(),
    queueCapacityFrames: Int = 64,                    // ~2 s of audio
    /** A7e: attached window (the scorer must share it) — null = no summaries */
    private val window: WakeWindow? = null,
) : WakeFeed {
    override var onFire: ((personaId: String, score: Float) -> Unit)? = null

    private sealed interface Job
    private class ArmJob(val frames: List<ShortArray>) : Job
    private class FrameJob(val frame: ShortArray) : Job
    private object ResetJob : Job
    private object EndJob : Job
    private object StopJob : Job

    private val queue = ArrayBlockingQueue<Job>(max(4, queueCapacityFrames))
    private val pendingFires = ConcurrentLinkedQueue<Pair<String, Float>>()
    @Volatile private var overflowLogged = false
    var droppedFrames = 0L; private set

    /** A7e (reader side): a window is open from Arm until the gate closes */
    private var windowOpen = false

    /** true while the current open gate has already logged an overflow (test seam) */
    val overflowActive: Boolean get() = overflowLogged

    /** exposed for tests: frames currently queued or being scored */
    val queueDepth: Int get() = queue.size

    private val worker = Thread({ run() }, "riko-oww").apply {
        priority = Thread.MIN_PRIORITY                // the kiosk stays responsive
        isDaemon = true
    }

    init { worker.start() }

    /** Reader thread: gate + copy + non-blocking offer. Never blocks. */
    override fun onFrame(frame: ShortArray, speechProb: Float) {
        when (val action = gate.onFrame(frame, speechProb)) {
            is VadWakeGate.Action.Arm -> {
                overflowLogged = false                // one overflow log per open gate
                windowOpen = true                     // A7e: episode starts at the arm
                offer(ArmJob(action.catchUp))
            }
            VadWakeGate.Action.Feed -> offer(FrameJob(frame.copyOf()))
            VadWakeGate.Action.None -> {}
        }
        // A7e: the frame that expires the hang still fed above; close the
        // window behind it so the worker scores it BEFORE the summary.
        if (window != null && windowOpen && !gate.armed) {
            windowOpen = false
            offer(EndJob)
        }
        // deliver worker-computed fires on the reader thread (<= 1 frame late)
        val fire = onFire
        if (fire != null) {
            while (true) {
                val f = pendingFires.poll() ?: break
                fire.invoke(f.first, f.second)
            }
        }
    }

    private fun offer(job: Job) {
        if (queue.offer(job)) return
        if (!overflowLogged) {                        // log once per open gate
            Log.w(TAG, "wake worker queue full — dropping oldest audio")
            Diag.event("wake", "worker queue full — dropping oldest audio")
            overflowLogged = true
        }
        droppedFrames += 1
        queue.poll()                                  // drop oldest, keep real-time
        queue.offer(job)
    }

    /** Reader thread (echo hold / resume): fresh gate + fresh scorer. */
    override fun reset() {
        gate.reset()
        queue.removeIf { it is FrameJob || it is ArmJob }
        // A7f: a fire the worker computed but the reader never delivered
        // (her answer closed the ears first) dies here — say so, so an
        // above-threshold window max without a fire explains itself.
        val dropped = pendingFires.size
        pendingFires.clear()
        if (dropped > 0) {
            Diag.event("wake", "fire suppressed: hold — $dropped undelivered, echo hold reset")
        }
        overflowLogged = false
        windowOpen = false                            // A7e: stale window (ResetJob cancels it)
        queue.offer(ResetJob)
    }

    override fun stop() {
        queue.offer(StopJob)
        worker.join(2_000)
        if (droppedFrames > 0) Log.i(TAG, "wake worker dropped $droppedFrames stale frames")
        // MEM1: after the worker is done, free the ORT sessions too —
        // close() is idempotent and the controller never restarts after stop.
        close()
    }

    private fun run() {
        try {
            while (true) {
                val job = queue.poll(250, TimeUnit.MILLISECONDS) ?: continue
                when (job) {
                    is StopJob -> break
                    is ResetJob -> scorer.reset()
                    is EndJob -> scorer.endWindow()   // A7e: summary after the last frame scored
                    is ArmJob -> {
                        // A7c: rebuild the sliding windows by replaying the ring;
                        // the detector keeps its warm-up (see OwwScorer.primeFrontEnd)
                        scorer.primeFrontEnd()
                        for (f in job.frames) deliver(scorer.feed(f))
                    }
                    is FrameJob -> deliver(scorer.feed(job.frame))
                }
            }
        } catch (e: InterruptedException) {
            // stopping: nothing to do
        } catch (e: Exception) {
            Log.w(TAG, "wake worker died: ${e.javaClass.simpleName}: ${e.message}")
            Diag.event("wake", "worker died: ${e.javaClass.simpleName}")
        }
    }

    private fun deliver(fires: List<WakeFire>) {
        for (f in fires) pendingFires.add(f.personaId to f.score)
    }

    private var closed = false

    override fun close() {
        if (closed) return
        closed = true
        scorer.close()
    }

    companion object {
        private const val TAG = "Riko"
    }
}

/**
 * Production wiring: front end + heads → scorer → gated worker pipeline
 * (docs/ANDROID.md A7c: the gate keeps the front end off in a quiet room,
 * the worker keeps it off the mic reader thread).
 */
fun createWakePipeline(
    frontEnd: OwwFrontEnd,
    heads: List<OwwHead>,
    detector: WakeDetector,
    gate: VadWakeGate = VadWakeGate(),
    window: WakeWindow? = null,
): WakePipeline = WakePipeline(OwwScorer(frontEnd, heads, detector, window), gate, window = window)
