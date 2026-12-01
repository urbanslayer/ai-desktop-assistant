package dev.riko.companion.listen

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import java.nio.FloatBuffer

/**
 * Streaming openWakeWord front end: raw PCM16 → 80 ms chunks → 96-d
 * embeddings. Ported EXACTLY from openWakeWord v0.6.0
 * (github.com/dscripka/openWakeWord, Apache-2.0) `openwakeword/utils.py`
 * class `AudioFeatures`, ONNX branch — buffers, sizes and the
 * chunk-accumulation quirk mirror the Python line-for-line so scores match
 * the reference within float noise (see OwWParityTest).
 *
 * References (openWakeWord v0.6.0, `openwakeword/utils.py`):
 *  - buffers with empty/random data .................. utils.py:163-170
 *  - mel transform `x/10 + 2` ........................ utils.py:180-208
 *  - embeddings: 76-frame windows, step 8 ............ utils.py:210-236
 *  - streaming melspectrogram (re-runs the last
 *    n+480 samples; hop 160, 3-frame left pad) ....... utils.py:387-401
 *  - chunk accumulation / remainder .................. utils.py:409-452
 *  - get_features(n, start_ndx) ...................... utils.py:454-460
 *
 * Thread rule: single consumer — in production the A7c `riko-oww` worker
 * thread (never the mic reader thread: on armv7 this costs ~56 ms per
 * 80 ms chunk; docs/ANDROID.md A7).
 */
class OwwFrontEnd private constructor(
    private val env: OrtEnvironment,
    private val melSession: OrtSession,
    private val embSession: OrtSession,
    private val melInput: String,
    private val embInput: String,
    /** initial embeddings: utils.py:169 seeds them from 4 s of noise; the
     *  parity test injects the reference values instead. */
    private val initialEmbeddings: List<FloatArray>,
) {

    /** last 10 s of raw samples (utils.py:164 deque(maxlen=sr*10)) */
    private val rawRing = ShortArray(RAW_MAX)
    private var rawLen = 0

    /** melspectrogram rows, 32 mel bins each (utils.py:165 ones((76,32))) */
    private var melRows = newMelRows()

    /** embeddings history (utils.py:169-170, capped to 120 rows) */
    private var featureRows = ArrayDeque<FloatArray>().apply { addAll(initialEmbeddings) }

    private var accumulatedSamples = 0            // utils.py:167
    private var remainder = ShortArray(0)         // utils.py:168

    init {
        check(initialEmbeddings.isNotEmpty() && initialEmbeddings[0].size == EMBEDDING_DIM)
    }

    /**
     * Feed raw samples (any length; the mic hands over 512-sample frames).
     * Returns the number of fully processed samples when a chunk boundary
     * was crossed (>= 1280), else the still-pending count — the exact
     * return contract of `_streaming_features` (utils.py:452).
     */
    fun process(x: ShortArray): Int {
        var frame = x                                  // utils.py:413-415
        if (remainder.isNotEmpty()) {
            frame = remainder + x
            remainder = ShortArray(0)
        }
        var toBuffer = frame                           // utils.py:417-430
        if (accumulatedSamples + frame.size >= CHUNK_SAMPLES) {
            val rem = (accumulatedSamples + frame.size) % CHUNK_SAMPLES
            if (rem != 0) {
                toBuffer = frame.copyOfRange(0, frame.size - rem)
                remainder = frame.copyOfRange(frame.size - rem, frame.size)
            }
        }
        pushRaw(toBuffer)
        accumulatedSamples += toBuffer.size

        // utils.py:433-447
        if (accumulatedSamples >= CHUNK_SAMPLES && accumulatedSamples % CHUNK_SAMPLES == 0) {
            streamingMel(accumulatedSamples)
            val windows = accumulatedSamples / CHUNK_SAMPLES
            for (i in (windows - 1) downTo 0) {        // utils.py:437-443
                // python slices melspec_buffer[-76 + ndx : ndx] with python
                // negative-index semantics; the `x.shape[1] == 76` check
                // (utils.py:441) then keeps only exact 76-frame windows:
                //   i == 0 -> the LAST 76 frames (ndx = len)
                //   i  > 0 -> the 76 frames ending 8*i frames before the end
                val to = if (i == 0) melRows.size else melRows.size - 8 * i
                val from = to - 76
                if (from >= 0 && to - from == 76) {   // utils.py:441 shape check
                    val window = FloatArray(76 * MEL_BINS)
                    for (r in 0 until 76) {
                        System.arraycopy(melRows[from + r], 0, window, r * MEL_BINS, MEL_BINS)
                    }
                    featureRows.addLast(embedWindow(window))
                }
            }
            val processed = accumulatedSamples
            accumulatedSamples = 0
            trimFeatures()                             // utils.py:449-450
            return processed
        }
        trimFeatures()
        return accumulatedSamples
    }

    /**
     * The last [n] embeddings, newest last — mirrors `get_features`
     * (utils.py:454-460); rows row-major for the head tensor [1, n, 96].
     * [startNdx] is a negative window shift like the Python one; -1 means
     * "newest" (which is ALSO the meaning of start_ndx=-1 in the Python —
     * callers passing an offset must pass a value != -1).
     */
    fun features(n: Int = FEATURE_WINDOW, startNdx: Int = -1): FloatArray? {
        if (featureRows.size < n) return null
        val from: Int
        val to: Int
        if (startNdx != -1) {                          // utils.py:455-458
            from = if (startNdx >= 0) startNdx else featureRows.size + startNdx
            val end = startNdx + n
            to = if (end != 0) featureRows.size + end else featureRows.size
        } else {                                       // utils.py:459-460
            to = featureRows.size
            from = to - n
        }
        if (from < 0 || to > featureRows.size || to - from != n) return null
        val out = FloatArray(n * EMBEDDING_DIM)
        for (r in 0 until n) {
            System.arraycopy(featureRows[from + r], 0, out, r * EMBEDDING_DIM, EMBEDDING_DIM)
        }
        return out
    }

    /** current embedding history length (parity debug) */
    val featureCount: Int get() = featureRows.size

    /** openWakeWord `AudioFeatures.reset` (utils.py:172-178). */
    fun reset() {
        rawLen = 0
        accumulatedSamples = 0
        remainder = ShortArray(0)
        melRows = newMelRows()
        featureRows = ArrayDeque<FloatArray>().apply { addAll(initialEmbeddings) }
    }

    fun close() {
        // MEM1: idempotent — the wake pipeline's stop() closes it, and
        // owners (tests, controller) may still close it again on teardown.
        if (closed) return
        closed = true
        melSession.close()
        embSession.close()
    }

    private var closed = false

    // ── internals ─────────────────────────────────────────────────────

    private fun newMelRows() = ArrayDeque<FloatArray>().apply {
        repeat(76) { addLast(FloatArray(MEL_BINS) { 1f }) }            // utils.py:165
    }

    /** utils.py:169 — 4 s of uniform [-1000, 1000) noise through the front end */
    private fun seedEmbeddings(): List<FloatArray> {
        val before = featureRows.size
        val rnd = java.util.Random(System.nanoTime())
        val noise = FloatArray(SAMPLE_RATE * 4) { (rnd.nextInt(2000) - 1000).toFloat() }
        embedBatch(computeMel(noise))
        return featureRows.toList().drop(before)
    }

    private fun pushRaw(x: ShortArray) {
        if (x.size >= RAW_MAX) {
            System.arraycopy(x, x.size - RAW_MAX, rawRing, 0, RAW_MAX)
            rawLen = RAW_MAX
            return
        }
        if (rawLen + x.size > RAW_MAX) {               // ring full: shift left
            val drop = rawLen + x.size - RAW_MAX
            System.arraycopy(rawRing, drop, rawRing, 0, rawLen - drop)
            rawLen -= drop
        }
        System.arraycopy(x, 0, rawRing, rawLen, x.size)
        rawLen += x.size
    }

    /** last [n] raw samples as float (the models eat raw int16 magnitudes) */
    private fun tailFloats(n: Int): FloatArray {
        val take = minOf(n, rawLen)
        val out = FloatArray(take)
        for (i in 0 until take) out[i] = rawRing[rawLen - take + i].toFloat()
        return out
    }

    /** utils.py:387-401 — re-run the mel model over the last n+480 samples */
    private fun streamingMel(nSamples: Int) {
        for (row in computeMel(tailFloats(nSamples + MEL_CONTEXT_SAMPLES))) {
            melRows.addLast(row)
        }
        while (melRows.size > MEL_MAX_ROWS) melRows.removeFirst()      // utils.py:400-401
    }

    /**
     * utils.py:180-208 — model over [1, N] float samples, squeeze, then the
     * transform `x/10 + 2` (utils.py:180). Returns frames x 32.
     */
    private fun computeMel(x: FloatArray): List<FloatArray> {
        val tensor = OnnxTensor.createTensor(env, FloatBuffer.wrap(x), longArrayOf(1, x.size.toLong()))
        val out = melSession.run(mapOf(melInput to tensor))
        return try {
            val flat = FloatArray(totalFloats(out[0].value))
            var idx = 0
            flattenInto(out[0].value) { f -> flat[idx++] = f }
            val frames = flat.size / MEL_BINS
            List(frames) { t ->
                FloatArray(MEL_BINS) { b -> flat[t * MEL_BINS + b] / 10f + 2f }   // utils.py:180
            }
        } finally {
            tensor.close()
            out.close()
        }
    }

    /** one [76,32] mel window → 96-d embedding (utils.py:210-223) */
    private fun embedWindow(window76x32: FloatArray): FloatArray {
        val tensor = OnnxTensor.createTensor(
            env, FloatBuffer.wrap(window76x32), longArrayOf(1, 76, MEL_BINS.toLong(), 1),
        )
        val out = embSession.run(mapOf(embInput to tensor))
        return try {
            val flat = FloatArray(EMBEDDING_DIM)
            var idx = 0
            flattenInto(out[0].value) { f -> if (idx < EMBEDDING_DIM) flat[idx++] = f }
            check(idx == EMBEDDING_DIM) { "embedding output had $idx floats" }
            flat
        } finally {
            tensor.close()
            out.close()
        }
    }

    /** utils.py:225-236 — non-overlapping 76-frame windows, step 8 */
    private fun embedBatch(spec: List<FloatArray>) {
        var i = 0
        while (i + 76 <= spec.size) {                  // utils.py:229-232
            val window = FloatArray(76 * MEL_BINS)
            for (r in 0 until 76) {
                System.arraycopy(spec[i + r], 0, window, r * MEL_BINS, MEL_BINS)
            }
            featureRows.addLast(embedWindow(window))   // utils.py:234-235 batched in Python
            i += 8
        }
    }

    private fun trimFeatures() {                       // utils.py:449-450
        while (featureRows.size > FEATURE_MAX) featureRows.removeFirst()
    }

    private fun totalFloats(value: Any): Int {
        var n = 0
        fun rec(v: Any) {
            when (v) {
                is FloatArray -> n += v.size
                is Array<*> -> for (o in v) rec(o!!)
            }
        }
        rec(value)
        return n
    }

    private fun flattenInto(value: Any, put: (Float) -> Unit) {
        when (value) {
            is FloatArray -> for (f in value) put(f)
            is Array<*> -> for (o in value) flattenInto(o!!, put)
        }
    }

    companion object {
        const val SAMPLE_RATE = 16000

        /** one prediction chunk: 80 ms (model.py:237-241) */
        const val CHUNK_SAMPLES = 1280

        /** mel hop is 160 samples; streaming keeps 3 hops of context
         *  (utils.py:397: `[-n_samples-160*3:]`) */
        const val MEL_CONTEXT_SAMPLES = 160 * 3

        const val MEL_BINS = 32                        // utils.py:271
        const val MEL_MAX_ROWS = 10 * 97               // utils.py:166
        const val EMBEDDING_DIM = 96
        const val FEATURE_WINDOW = 16                  // head input frames
        const val FEATURE_MAX = 120                    // utils.py:170
        private const val RAW_MAX = SAMPLE_RATE * 10   // utils.py:164

        /**
         * Build from model bytes (APK assets `wakeword/melspectrogram.onnx`
         * + `wakeword/embedding_model.onnx`). [intraOpThreads] is the ONNX
         * Runtime intra-op thread count: the reference default is `ncpu=1`
         * (utils.py:79-81) and A7c measured 1 vs 2 on the Show (see
         * android/README.md). Graph optimizations are explicitly ENABLE_ALL
         * (the ORT default; spelled out so the A7c measurement is honest
         * about what ran). [initialEmbeddings] overrides the noise seed
         * (parity test only).
         */
        fun create(
            melBytes: ByteArray,
            embeddingBytes: ByteArray,
            initialEmbeddings: List<FloatArray>? = null,
            intraOpThreads: Int = 1,
        ): OwwFrontEnd {
            val env = OrtEnvironment.getEnvironment()
            val opts = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(intraOpThreads.coerceAtLeast(1))
                setInterOpNumThreads(1)
                setOptimizationLevel(OrtSession.SessionOptions.OptLevel.ALL_OPT)
            }
            val mel = env.createSession(melBytes, opts)
            val emb = try {
                env.createSession(embeddingBytes, opts)
            } catch (e: Exception) {
                mel.close(); throw e
            }
            // inputs: 'input' float32 [batch, samples]; 'input_1' float32
            // [batch, 76, 32, 1] (utils.py:87, utils.py:93)
            val melInput = mel.inputNames.first()
            val embInput = emb.inputNames.first()
            val seed = if (initialEmbeddings != null) {
                initialEmbeddings
            } else {
                val fe = OwwFrontEnd(env, mel, emb, melInput, embInput, listOf(FloatArray(EMBEDDING_DIM)))
                val rows = fe.seedEmbeddings()
                fe.featureRows.clear()
                fe.featureRows.addAll(rows)
                rows
            }
            return OwwFrontEnd(env, mel, emb, melInput, embInput, seed)
        }
    }
}
