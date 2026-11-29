package dev.riko.companion.listen

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.util.Log
import java.nio.FloatBuffer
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

    fun close() = session.close()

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
 * travel with the heads via `wakeword.threshold`; patience 2, refractory 2 s):
 *
 *  - warm-up: raw scores are reported 0.0 while fewer than 5 chunks were
 *    reported (model.py:330-333);
 *  - reported value = raw, then patience (model.py:340-352): the current
 *    chunk is zeroed unless the previous `patience` REPORTED scores were all
 *    >= threshold; reported values (after zeroing) enter the buffer
 *    (model.py:362-363);
 *  - fire = reported >= threshold, suppressed for `refractoryMs` after any
 *    fire of ANY head (the A7 refractory; the reference's debounce_time is
 *    per-label and frame-window based, ours is a wall-clock 2 s window).
 *
 * Pure Kotlin: fake score streams drive it in tests. Not thread-safe by
 * design — the reader thread owns it (voice-input skill rule).
 */
class WakeDetector(
    val headPersonaIds: List<String>,
    val threshold: Float = 0.5f,
    /** A7b: per-persona thresholds shipped with the heads (wakeword.threshold).
     * A persona missing here falls back to [threshold]. */
    val thresholds: Map<String, Float> = emptyMap(),
    val patience: Int = 2,
    val refractoryMs: Long = 2_000,
    private val nowMs: () -> Long = System::currentTimeMillis,
) {
    class HeadState {
        /** raw scores, newest last; maxlen 30 like model.py:198 */
        val raw = ArrayDeque<Float>()
    }

    private val states = headPersonaIds.associateWith { HeadState() }
    private var refractoryUntil = 0L

    /** A7b: effective cutoff for one head. */
    private fun thresholdFor(personaId: String): Float = thresholds[personaId] ?: threshold

    /** One prediction chunk of raw per-head scores; returns the fired head. */
    fun update(raw: Map<String, Float>): String? {
        var fired: String? = null
        var firedScore = 0f
        for ((personaId, st) in states) {
            val thr = thresholdFor(personaId)
            val score = raw[personaId] ?: 0f
            val warmUp = st.raw.size                         // length BEFORE append
            st.raw.addLast(score)                            // model.py:362-363
            if (st.raw.size > REPORT_BUFFER_MAX) st.raw.removeFirst()
            var reported = score
            // model.py:330-333 — the first 5 chunks of a fresh model are 0
            if (warmUp < 5) reported = 0f
            // A7 "patience 2": `patience` CONSECUTIVE raw chunks (this one
            // included) must sit >= threshold before a fire. The reference
            // reads its post-mask prediction buffer (model.py:340-352),
            // which cannot bootstrap from its own zeroing; the A7 decision
            // in docs/ANDROID.md states the documented intent, so raw wins.
            if (reported != 0f && patience > 1) {
                val recent = lastN(st.raw, patience)
                if (recent.size < patience || recent.any { it < thr }) reported = 0f
            }
            if (reported >= thr && reported > firedScore) {
                fired = personaId
                firedScore = reported
            }
        }
        if (fired == null) return null
        val now = nowMs()
        if (now < refractoryUntil) return null         // A7: 2 s refractory
        refractoryUntil = now + refractoryMs
        return fired
    }

    /** after echo-hold / mode swap: fresh warm-up like Model.reset (model.py:226-229) */
    fun reset() {
        states.values.forEach { it.raw.clear() }
        refractoryUntil = 0
    }

    private fun lastN(d: ArrayDeque<Float>, n: Int): List<Float> =
        d.drop(max(0, d.size - n))

    companion object {
        const val REPORT_BUFFER_MAX = 30               // model.py:198 deque(maxlen=30)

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
 * What [AlwaysListenController] needs from the wake pipeline on the reader
 * thread (interface so tests can drive fires without ONNX models).
 */
interface WakeFeed {
    /** set before start(); called on the reader thread at each fire */
    var onFire: ((personaId: String, score: Float) -> Unit)?
    fun onFrame(frame: ShortArray)
    fun reset()
}

/**
 * Reader-thread wake pipeline: mic frames → OwwFrontEnd → every head →
 * WakeDetector → fire callbacks. Prediction per chunk mirrors
 * `Model.predict` (model.py:287-302): on a boundary the newest 16-embedding
 * window is scored; when several windows were produced by one oversized
 * feed, the max over the shifted windows wins.
 */
class WakePipeline(
    private val frontEnd: OwwFrontEnd,
    private val heads: List<OwwHead>,
    private val detector: WakeDetector,
) : WakeFeed {
    /** set before start(); called on the reader thread at each fire */
    override var onFire: ((personaId: String, score: Float) -> Unit)? = null

    private var budgetFrames = 0
    private var budgetMs = 0.0

    /** fed 512-sample mic frames on the reader thread */
    override fun onFrame(frame: ShortArray) {
        val t0 = System.nanoTime()
        val processed = frontEnd.process(frame)
        if (processed < OwwFrontEnd.CHUNK_SAMPLES) return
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
        val fired = detector.update(results)
        val ms = (System.nanoTime() - t0) / 1e6
        budgetMs += ms
        budgetFrames += 1
        if (budgetFrames >= 25) {                      // ~2 s of audio
            val avg = budgetMs / budgetFrames
            Log.d(TAG, "wake pipeline: %.1f ms/chunk avg (80 ms budget, %.1f%%)".format(avg, avg / 80.0 * 100.0))
            budgetFrames = 0
            budgetMs = 0.0
        }
        if (fired != null) {
            val score = results.getValue(fired)
            Log.i(TAG, "wake word: $fired @ %.2f".format(score))
            onFire?.invoke(fired, score)
        }
    }

    /** echo hold started: fresh buffers, like Model.reset (model.py:226-229) */
    override fun reset() {
        frontEnd.reset()
        detector.reset()
    }

    fun close() {
        heads.forEach { it.close() }
        frontEnd.close()
    }

    companion object {
        private const val TAG = "Riko"
    }
}
