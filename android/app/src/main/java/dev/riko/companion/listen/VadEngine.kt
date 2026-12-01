package dev.riko.companion.listen

import ai.onnxruntime.OnnxJavaType
import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import ai.onnxruntime.TensorInfo
import java.nio.FloatBuffer
import java.nio.LongBuffer
import kotlin.math.ceil
import kotlin.math.max
import kotlin.math.min

/**
 * VAD constants + segmentation state machine, ported from `riko/vad.py`
 * (SileroVad). 512-sample windows at 16 kHz; open on `threshold`, close
 * after `silenceMs` of sub-threshold frames once `minSpeechMs` of speech is
 * inside, hard cap at `maxSeconds`. The state machine is scorer-agnostic (a
 * fake probability sequence drives it in tests); `SileroVad` is the ONNX
 * implementation the app runs on the device.
 */
object Vad {
    const val SAMPLE_RATE = 16000
    const val FRAME_SAMPLES = 512

    /** v5/v6 context window: the model eats [128 context + 512]. */
    const val CONTEXT = 128
    const val FRAME_MS = 1000.0 * FRAME_SAMPLES / SAMPLE_RATE

    fun frameCount(ms: Double): Int = max(0, ceil(ms / FRAME_MS).toInt())
}

/** Maps one 512-sample window to a speech probability. One thread only. */
interface FrameScorer {
    fun prob(frame: ShortArray): Float
    fun reset() {}

    /** MEM1: release native (ONNX Runtime) resources. Safe to call twice. */
    fun close() {}
}

/** One closed segment: audio (null = blip too short to count as speech). */
class SegmentEnd(
    val audio: ShortArray?,
    val seconds: Double,
    val voicedSeconds: Double,
    val meanProb: Double,
)

/**
 * The open -> silence-run -> close machine (vad.py's rule set), driven by
 * push(frame, prob) from the mic reader thread only.
 */
class Segmenter(
    private val threshold: Double,
    minSpeechMs: Double,
    silenceMs: Double,
    private val preRollMs: Double,
    maxSeconds: Double,
    private val minVoicedMs: Double,
    maxSilenceMs: Double = 30_000.0,
) {
    private val tailKeepMs = 500.0

    val needSpeech = Vad.frameCount(minSpeechMs)
    val silence = Vad.frameCount(silenceMs)
    private val maxFrames = Vad.frameCount(maxSeconds * 1000.0)
    private val maxSilence = Vad.frameCount(maxSilenceMs)
    val preRoll = Vad.frameCount(preRollMs)

    /** End of an utterance; audio == null when too little speech was inside. */
    private var active = false
    private val ring = ArrayDeque<Short>()
    private var frames = ArrayDeque<Short>()
    private var sinceSpeech = 0
    private var voiced = 0
    private var probSum = 0.0
    private var framesIn = 0

    private fun pushRing(frame: ShortArray) {
        ring.addAll(frame.toList())
        val cap = (preRoll + 1) * Vad.FRAME_SAMPLES
        while (ring.size > cap) ring.removeFirst()
    }

    /** Keep the pre-roll ring fresh without scoring (muted / tail states). */
    fun keepWarm(frame: ShortArray) = pushRing(frame)

    /** Prime the ring after a hold resume (echo-tail replay). */
    fun prime(frames: List<ShortArray>) {
        ring.clear()
        for (f in frames) pushRing(f)
    }

    /** Clear open-segment state and the ring (hold start, mode change). */
    fun reset() {
        active = false
        sinceSpeech = 0
        frames = ArrayDeque()
        ring.clear()
    }

    /** A5 presence seam: true from the moment VAD believes speech started. */
    fun speaking(): Boolean = active

    /**
     * A7g: end the OPEN segment now (wake capture cap reached while the
     * speaker never pauses). Null when nothing is open. Unlike the
     * silence-driven close it drops no overhang — the cut is the end.
     */
    fun forceClose(): SegmentEnd? {
        if (!active) return null
        return close()
    }

    fun push(frame: ShortArray, prob: Double): SegmentEnd? {
        require(frame.size == Vad.FRAME_SAMPLES)
        pushRing(frame)
        if (!active) {
            if (prob >= threshold) {
                active = true
                // pre-roll: the ring already includes the opening frame;
                // take the preRoll frames BEFORE it
                val pre = ring.toList()
                val last = pre.size - Vad.FRAME_SAMPLES
                val keep = min(preRoll * Vad.FRAME_SAMPLES, last.coerceAtLeast(0))
                frames = ArrayDeque()
                if (last - keep >= 0) frames.addAll(pre.subList(last - keep, last))
                frames.addAll(frame.toList())
                sinceSpeech = 0
                voiced = 0
                probSum = 0.0
                framesIn = 0
            }
            return null
        }
        frames.addAll(frame.toList())
        framesIn += 1
        probSum += prob
        if (prob >= threshold) {
            voiced += 1
            sinceSpeech = 0
        } else {
            sinceSpeech += 1
        }
        if (voiced >= needSpeech) {
            if (sinceSpeech >= silence) {
                // end it: drop the silence overhang past 500 ms (vad.py)
                val drop = sinceSpeech - Vad.frameCount(tailKeepMs)
                if (drop > 0) repeat(drop * Vad.FRAME_SAMPLES) { frames.removeLast() }
                return close()
            }
        } else if (maxSilence > 0 && sinceSpeech >= maxSilence) {
            // never enough speech inside (a door slam): silently abort, no
            // emit — the noise filter never even gets to speak
            active = false
            sinceSpeech = 0
            frames = ArrayDeque()
            return null
        }
        if (maxFrames > 0 && frames.size / Vad.FRAME_SAMPLES >= maxFrames && voiced >= needSpeech) return close()
        return null
    }

    /**
     * vad.py _MAX_SILENCE_AFTER_START: a burst that never reaches
     * min_speech dies here instead of gluing every later sound together.
     */
    private fun close(): SegmentEnd {
        val voicedSeconds = voiced * Vad.FRAME_MS / 1000.0
        val audio = if (voicedSeconds * 1000.0 >= minVoicedMs) {
            ShortArray(frames.size) { frames[it] }
        } else {
            null
        }
        val seconds = frames.size.toDouble() / Vad.FRAME_SAMPLES * Vad.FRAME_MS / 1000.0
        val meanProb = if (framesIn > 0) probSum / framesIn else 0.0
        active = false
        sinceSpeech = 0
        frames = ArrayDeque()
        return SegmentEnd(audio, seconds, voicedSeconds, meanProb)
    }
}

class SileroVad private constructor(
    private val env: OrtEnvironment,
    private val session: OrtSession,
    private val inputName: String,
    private val inputShape: LongArray,
    private val float32: Boolean,
    private val stateIns: List<Triple<String, LongArray, String>>, // name, shape, outName
    private val srName: String?,
    private val contextLen: Int,
) : FrameScorer {

    private val stateCounts = stateIns.map { (_, shape, _) -> shape.fold(1L) { a, b -> a * b }.toInt() }
    private var fStates = stateCounts.map { FloatArray(it) }
    private var lStates = stateCounts.map { LongArray(it) }
    private var context = FloatArray(contextLen)

    override fun prob(frame: ShortArray): Float {
        require(frame.size == Vad.FRAME_SAMPLES)
        val window = FloatArray(contextLen + frame.size)
        context.copyInto(window)
        for (k in frame.indices) window[contextLen + k] = frame[k] / 32768.0f
        val tensor = if (float32) {
            OnnxTensor.createTensor(env, FloatBuffer.wrap(window), inputShape)
        } else {
            OnnxTensor.createTensor(
                env,
                LongBuffer.wrap(LongArray(window.size) { window[it].toLong() }),
                inputShape,
            )
        }
        val stateTensors = ArrayList<OnnxTensor>(stateIns.size)
        val inputs = HashMap<String, OnnxTensor>()
        inputs[inputName] = tensor
        try {
            stateIns.forEachIndexed { i, (name, shape, _) ->
                val t = if (float32) {
                    OnnxTensor.createTensor(env, FloatBuffer.wrap(fStates[i]), shape)
                } else {
                    OnnxTensor.createTensor(env, LongBuffer.wrap(lStates[i]), shape)
                }
                stateTensors += t
                inputs[name] = t
            }
            srName?.let {
                inputs[it] = OnnxTensor.createTensor(env, LongBuffer.wrap(longArrayOf(16000)), longArrayOf(1))
            }
            val results = session.run(inputs)
            try {
                val outs = ArrayList<Pair<String, Any>>(results.count())
                for (e in results) outs += e.key to e.value
                val output = (outs[0].second as OnnxTensor).value
                val p = when (output) {
                    is Array<*> -> when (val row = output[0]) {
                        is FloatArray -> row[0].toDouble()
                        else -> ((row as Array<*>)[0] as Number).toDouble()
                    }
                    is FloatArray -> output[0].toDouble()
                    else -> 0.0
                }
                stateIns.forEachIndexed { i, (_, _, outName) ->
                    val raw = (outs.first { it.first == outName }.second as OnnxTensor).value
                    if (float32) flattenFloat(raw, fStates[i], 0) else flattenLong(raw, lStates[i], 0)
                }
                return p.toFloat()
            } finally {
                results.close()
            }
        } finally {
            tensor.close()
            stateTensors.forEach { runCatching { it.close() } }
        }
    }

    override fun reset() {
        fStates = stateCounts.map { FloatArray(it) }
        lStates = stateCounts.map { LongArray(it) }
        context = FloatArray(contextLen)
    }

    /**
     * MEM1: release the Silero session. The OrtEnvironment is the shared
     * process singleton (the wake heads use the SAME one) — only the session
     * is ours to close. Safe to call twice.
     */
    override fun close() {
        runCatching { session.close() }
    }

    companion object {
        private fun flattenFloat(src: Any?, dst: FloatArray, at: Int): Int = when (src) {
            is FloatArray -> {
                src.copyInto(dst, at)
                at + src.size
            }
            is Array<*> -> {
                var pos = at
                for (el in src) pos = flattenFloat(el, dst, pos)
                pos
            }
            is Number -> {
                dst[at] = src.toFloat()
                at + 1
            }
            else -> at
        }

        private fun flattenLong(src: Any?, dst: LongArray, at: Int): Int = when (src) {
            is LongArray -> {
                src.copyInto(dst, at)
                at + src.size
            }
            is IntArray -> {
                src.forEachIndexed { i, v -> dst[at + i] = v.toLong() }
                at + src.size
            }
            is Array<*> -> {
                var pos = at
                for (el in src) pos = flattenLong(el, dst, pos)
                pos
            }
            is Number -> {
                dst[at] = src.toLong()
                at + 1
            }
            else -> at
        }

        /** Load the bundled model. Call off the main thread (it is ~2 MB). */
        fun create(model: ByteArray): SileroVad {
            val env = OrtEnvironment.getEnvironment()
            val opts = OrtSession.SessionOptions()
            opts.setIntraOpNumThreads(1) // one small core: the kiosk budget
            val session = env.createSession(model, opts)
            val inputNames = session.inputNames.toList()
            require(inputNames.isNotEmpty()) { "model has no inputs" }
            val inputName = inputNames[0]
            val info = session.getInputInfo()[inputName]?.info as? TensorInfo
                ?: error("unexpected VAD input type")
            val float32 = info.type === OnnxJavaType.FLOAT
            val inputShape = info.shape.copyOf()
            // v5/v6 take [batch, context + 512] (usually [-1, 576]): the
            // context is whatever the model's window leaves over from 512.
            var contextLen = Vad.CONTEXT
            when {
                inputShape.size == 3 -> {
                    if (inputShape[0] <= 0) inputShape[0] = 1L
                    if (inputShape[2] <= 0) inputShape[2] = (Vad.CONTEXT + Vad.FRAME_SAMPLES).toLong()
                    if (inputShape[2] > Vad.FRAME_SAMPLES) contextLen = (inputShape[2] - Vad.FRAME_SAMPLES).toInt()
                }
                inputShape.size == 2 && inputShape[1] > Vad.FRAME_SAMPLES -> {
                    contextLen = (inputShape[1] - Vad.FRAME_SAMPLES).toInt()
                    if (inputShape[0] <= 0) inputShape[0] = 1L
                }
                inputShape.size == 2 && inputShape[1] <= 0 -> {
                    inputShape[1] = (Vad.CONTEXT + Vad.FRAME_SAMPLES).toLong()
                    contextLen = Vad.CONTEXT
                    if (inputShape[0] <= 0) inputShape[0] = 1L
                }
            }
            // State inputs: v5 ships one `state` [2,1,128]; v6 ships an
            // `h`/`c` pair [1,1,128]. Pair each with its output (hn/cn/
            // stateN — same stem with an `n` suffix).
            val outNames = session.outputNames.toList()
            val infoMap = session.getInputInfo()
            val stateIns = inputNames.filter { it != inputName }.mapNotNull { name ->
                val ti = infoMap[name]?.info as? TensorInfo ?: return@mapNotNull null
                if (ti.type === OnnxJavaType.INT64 && ti.shape.size <= 1) return@mapNotNull null // sample_rate
                val shape = ti.shape.copyOf().also { s ->
                    for (k in s.indices) if (s[k] <= 0) s[k] = 1L
                }
                val stem = name.lowercase().removeSuffix("_state").removeSuffix("state")
                val out = outNames.firstOrNull { it.lowercase() == name + "n" }
                    ?: outNames.firstOrNull { it.lowercase().removeSuffix("n") == name.lowercase() }
                    ?: outNames.firstOrNull { stem.isNotBlank() && it.lowercase().contains(stem) && it != outNames[0] }
                    ?: return@mapNotNull null
                Triple(name, shape, out)
            }
            require(stateIns.isNotEmpty()) { "no recurrent state inputs found" }
            val srName = inputNames.firstOrNull { "sr" in it.lowercase() && it != inputName }
            return SileroVad(
                env, session, inputName, inputShape, float32,
                stateIns, srName, contextLen,
            )
        }
    }
}
