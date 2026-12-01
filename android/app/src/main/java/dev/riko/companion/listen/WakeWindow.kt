package dev.riko.companion.listen

/**
 * A7e: one summary per VAD-gated wake window (gate open → gate closed),
 * logged regardless of score. A7d's per-chunk line only recorded head
 * scores ≥ 0.3, so the owner's real "hey Jahoda" that never crossed the
 * threshold left no evidence whether the head scored 0.29 or 0.01 — this
 * window records the MAX every head reached in the window plus the
 * threshold in force, one cheap line per episode (no per-chunk lines).
 *
 * The window also keeps the raw PCM from the arm (catch-up audio included)
 * up to [pcmCapSamples] samples so [WakeClipStore] can persist it when the
 * owner opts in (Settings > Voice > "Save wake attempts for tuning").
 * Frames dropped by worker-queue overflow never reach [frame], so a clip on
 * an overloaded Show can be sparse — the summary line stays correct.
 *
 * Threading: like [OwwScorer], exactly one consumer — the `riko-oww` worker
 * thread (arm via [primeFrontEnd]→[arm], frames/chunks via [OwwScorer.feed],
 * close via [WakeScorer.endWindow]). No locks by design.
 */
class WakeWindow(
    val headPersonaIds: List<String>,
    /** effective cutoff in force for one head (per-head + sensitivity) */
    private val thresholdOf: (String) -> Float,
    /** keep the first ~2.5 s of the window (the phrase sits at its start) */
    private val pcmCapSamples: Int = (OwwFrontEnd.SAMPLE_RATE * 2.5).toInt(),
    private val nowMs: () -> Long = System::currentTimeMillis,
) {
    var open = false
        private set

    private var startedAt = 0L
    private var scoredChunks = 0
    private val maxScores = HashMap<String, Float>()
    private val pcm = ArrayList<ShortArray>()
    private var pcmSamples = 0
    // A7g: the head fire INSIDE this window (persona + winning score), if any
    private var firePersona: String? = null
    private var fireScore = 0f

    /** fired on the worker thread when a window closes (diag line + clip) */
    var onClose: ((WakeSummary, ShortArray) -> Unit)? = null

    /** gate armed: start a fresh window; [catchUp] is the gate ring audio */
    fun arm(catchUp: List<ShortArray> = emptyList()) {
        open = true
        startedAt = nowMs()
        scoredChunks = 0
        maxScores.clear()
        pcm.clear()
        pcmSamples = 0
        firePersona = null
        fireScore = 0f
        catchUp.forEach { append(it) }
    }

    /** one mic frame fed to the front end while the gate is open */
    fun frame(frame: ShortArray) {
        if (open) append(frame)
    }

    /** raw per-head scores of one scored mel chunk (OwwScorer.onChunk path) */
    fun chunk(scores: Map<String, Float>) {
        if (!open) return
        scoredChunks += 1
        for ((personaId, score) in scores) {
            val cur = maxScores[personaId] ?: 0f
            if (score > cur) maxScores[personaId] = score
        }
    }

    /** echo hold / mode change: throw the window away, no line, no clip */
    fun cancel() {
        open = false
        pcm.clear()
        pcmSamples = 0
        firePersona = null
        fireScore = 0f
    }

    /**
     * A7g: [OwwScorer] reports the head fire that happened inside this open
     * window (worker thread — same owner as the window). The tag rides the
     * summary so the clip store can park the audio until the session's
     * ASR-name verdict decides `accepted` / `rejected`.
     */
    fun noteFire(personaId: String, score: Float) {
        if (!open) return
        firePersona = personaId
        fireScore = score
    }

    /**
     * Gate closed: emit the summary through [onClose] (never silent, whatever
     * the heads scored). Null when no window was open (e.g. a duplicate end).
     */
    fun close(): WakeSummary? {
        if (!open) return null
        open = false
        val summary = WakeSummary(
            durationMs = (nowMs() - startedAt).coerceAtLeast(0L),
            scoredChunks = scoredChunks,
            entries = headPersonaIds.map {
                WakeSummary.Entry(it, maxScores[it] ?: 0f, thresholdOf(it))
            },
            firePersona = firePersona,
            fireScore = fireScore,
        )
        val out = ShortArray(pcmSamples)
        var off = 0
        for (f in pcm) { System.arraycopy(f, 0, out, off, f.size); off += f.size }
        onClose?.invoke(summary, out)
        return summary
    }

    private fun append(frame: ShortArray) {
        if (pcmSamples >= pcmCapSamples) return   // keep the FIRST ~2.5 s: the phrase is at the start
        val take = minOf(frame.size, pcmCapSamples - pcmSamples)
        pcm.add(if (take == frame.size) frame.copyOf() else frame.copyOfRange(0, take))
        pcmSamples += take
    }
}

/** One closed wake window: duration, scored mel chunks, per-head max vs threshold. */
data class WakeSummary(
    val durationMs: Long,
    val scoredChunks: Int,
    val entries: List<Entry>,
    /** A7g: persona whose head fired inside this window (null = no fire) */
    val firePersona: String? = null,
    /** A7g: the winning score of that fire */
    val fireScore: Float = 0f,
) {
    data class Entry(val personaId: String, val maxScore: Float, val threshold: Float)

    /**
     * The diag line (A7e), e.g.
     * `window armed=yes 1.9s scored=23 max: jahoda=0.21/0.52 nicole=0.03/0.30`
     * — `armed` is kept explicit so the line reads next to the A7d
     * "segment ignored (not armed)" line as the armed/no-evidence pair;
     * `scored=0` windows are still logged (the gate opened but the front
     * end scored nothing — itself a diagnosis).
     */
    fun line(): String = buildString {
        append("window armed=yes %.1fs scored=%d max: ".format(durationMs / 1000.0, scoredChunks))
        if (scoredChunks == 0) append("none") else
            append(entries.joinToString(" ") { "${it.personaId}=%.2f/%.2f".format(it.maxScore, it.threshold) })
    }
}
