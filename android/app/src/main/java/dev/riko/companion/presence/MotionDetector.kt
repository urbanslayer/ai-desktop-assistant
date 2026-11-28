package dev.riko.companion.presence

import kotlin.math.abs
import kotlin.math.max
import kotlin.math.sqrt

/**
 * Frame-difference presence detector on small luminance grids
 * (docs/ANDROID.md "Presence": ~80x60, ≤ 4 fps, Y plane only — the Show's
 * 1 MP front camera, no GMS face detector).
 *
 * It sees only a downscaled [FloatArray] of Y means and returns scalar
 * verdicts — no image is kept, stored or forwarded (asserted in
 * PresenceAnalyzerTest), which is the contract's privacy rule.
 *
 * How it copes with the Show's realities:
 *  - per-cell noise estimate (EMA of the diff) + a median offset subtracted
 *    from every cell: MT8163 sensor noise at night raises the floor
 *    automatically, and a global light change (lamp, sunset) shifts every
 *    cell equally, so it lands in the median and leaves no motion;
 *  - the background is a slow EMA, so slow light drift can't outrun it;
 *  - motion must hold for [confirmFrames] consecutive frames — a single
 *    noisy frame never flips the verdict;
 *  - a physically closed shutter (or a flat dark lens) reads as dark-or-flat
 *    for [coverOnMs] → [Result.covered]: the shell falls back to touch/voice
 *    and shows a chip instead of silently counting black frames as absence.
 *
 * [sensitivity] is the Settings knob (0..1): more sensitivity = lower cell
 * floor and lower cell-count fraction.
 */
class MotionDetector(
    val width: Int = DOWN_W,
    val height: Int = DOWN_H,
    var sensitivity: Float = 0.5f,
) {
    companion object {
        const val DOWN_W = 80
        const val DOWN_H = 60

        /** Background EMA: ~16 frames (4 s at 4 fps) to absorb a change. */
        private const val BG_ALPHA = 0.06f

        /**
         * Per-cell noise EMA. It learns the QUIET diff only (bounded by
         * nz+4 per frame): night sensor hiss raises the floor, but a real
         * person walking past must never train himself into the noise —
         * the EMA would take ~minutes, meanwhile every changed cell still
         * counts.
         */
        private const val NOISE_ALPHA = 0.08f
        private const val NOISE_LEARN_CAP = 4f

        /**
         * Cell counts as changed only past noise*NOISE_K above the median
         * plus the sensitivity floor (20..4 gray levels).
         */
        private const val NOISE_K = 4f

        /**
         * Fraction of the grid that must be "changed" for a frame to be a
         * hit. At the default knob this is ~46 cells — the leading edge of
         * a torso-sized mover at 1–2 m on the Show's 80x60 luma grid.
         * (0 → 0.010, 0.5 → 0.0065, 1 → 0.003 cells/area.)
         */
        private const val FRAC_BASE = 0.010f
        private const val FRAC_SPAN = 0.007f

        /**
         * Consecutive over-threshold frames before motion is real — a single
         * noisy frame (or a lamp flicker) never flips the verdict.
         */
        private const val CONFIRM_FRAMES = 3

        /**
         * Background alpha while motion is on: ghosts of a departed mover
         * flush in ~1 s so "motion" dies when the moving stops instead of
         * re-diffing his afterimage for minutes.
         */
        private const val MOTION_FLUSH_ALPHA = 0.15f

        /** Changed cells before motion is confirmed absorb almost never
         *  (0.005): the diff must be allowed to accumulate to confirm. */
        private const val CONFIRM_SLOW_ALPHA = 0.005f

        /** Dark/flat persistence for the shutter-closed verdict. */
        private const val COVER_ON_MS = 4_000L
        private const val COVER_OFF_MS = 750L

        /** Mean Y under which a frame counts as "dark" (shutter closed). */
        private const val DARK_MEAN = 10f

        /** Std-dev under which a frame counts as "flat" (no structure). */
        private const val FLAT_STD = 2.0f
    }

    class Result(
        val motion: Boolean,
        /** Fraction of cells changed this frame (0..1), for logs/debug. */
        val score: Float,
        /** Shutter reads closed: dark or structureless for a sustained run. */
        val covered: Boolean,
        val meanLuma: Float,
        val noise: Float,
    )

    private val n = width * height
    private val bg = FloatArray(n)
    private val noise = FloatArray(n)
    private val diffs = FloatArray(n)
    private val changed = BooleanArray(n)
    private var primed = false

    private var hitStreak = 0
    private var motion = false
    private var lastScore = 0f
    private var lastLuma = 0f

    /** Latest verdicts (scalars — nothing image-shaped ever leaves). */
    fun lastMotion(): Boolean = motion
    fun lastCovered(): Boolean = covered
    fun lastScore(): Float = lastScore
    fun lastLuma(): Float = lastLuma

    private var covered = false
    private var darkRunStartMs = -1L
    private var clearRunStartMs = -1L

    fun reset() {
        primed = false
        hitStreak = 0
        motion = false
        covered = false
        darkRunStartMs = -1L
        clearRunStartMs = -1L
    }

    /**
     * Feed one luminance grid (row-major, `gray.size == width*height`,
     * values 0..255). [nowMs] is the injected clock (test seams).
     */
    fun onFrame(gray: FloatArray, nowMs: Long): Result {
        require(gray.size == n) { "expected $n cells, got ${gray.size}" }
        if (!primed) {
            System.arraycopy(gray, 0, bg, 0, n)
            primed = true
            lastLuma = meanOf(gray)
            return Result(false, 0f, covered, lastLuma, 0f)
        }

        var sum = 0.0
        var sumSq = 0.0
        var changedCount = 0
        val s = sensitivity.coerceIn(0f, 1f)
        val floor = 20f - 16f * s
        val frac = FRAC_BASE - FRAC_SPAN * s

        for (i in 0 until n) {
            val g = gray[i]
            val d = abs(g - bg[i])
            diffs[i] = d
            sum += g
            sumSq += g * g
            val quiet = minOf(d, noise[i] + NOISE_LEARN_CAP)
            noise[i] += NOISE_ALPHA * (quiet - noise[i])
        }
        val mean = (sum / n).toFloat()
        val variance = (sumSq / n - sum / n * (sum / n)).toFloat()
        val std = sqrt(max(0f, variance))

        val median = medianOf(diffs)
        for (i in 0 until n) {
            val ch = diffs[i] > median + noise[i] * NOISE_K + floor
            changed[i] = ch
            if (ch) changedCount += 1
        }
        val score = changedCount.toFloat() / n

        // Dark/flat run → shutter closed (physical slider on the Show).
        val darkOrFlat = mean < DARK_MEAN || std < FLAT_STD
        if (darkOrFlat) {
            clearRunStartMs = -1L
            if (darkRunStartMs < 0) darkRunStartMs = nowMs
            if (!covered && nowMs - darkRunStartMs >= COVER_ON_MS) {
                covered = true
                motion = false
                hitStreak = 0
            }
        } else {
            darkRunStartMs = -1L
            if (covered) {
                if (clearRunStartMs < 0) clearRunStartMs = nowMs
                if (nowMs - clearRunStartMs >= COVER_OFF_MS) {
                    covered = false
                    // Re-prime the background on the first clear frame: the
                    // un-blanking itself must not read as motion.
                    System.arraycopy(gray, 0, bg, 0, n)
                }
            }
        }

        if (covered) {
            // No motion verdicts while the lens is covered; the background
            // fast-tracks the current (black) grid so reopening re-primes.
            for (i in 0 until n) bg[i] += 0.5f * (gray[i] - bg[i])
            lastScore = 0f
            lastLuma = mean
            return Result(false, 0f, covered, mean, meanOf(noise))
        }

        if (score > frac) hitStreak += 1 else hitStreak = 0
        motion = hitStreak >= CONFIRM_FRAMES
        lastScore = score
        lastLuma = mean

        // Background update. Before confirmation changed cells absorb almost
        // never (the diff must accumulate to confirm); once motion is on they
        // flush fast, so the verdict dies with the movement instead of
        // re-diffing a departed mover's afterimage.
        for (i in 0 until n) {
            val alpha = when {
                motion && changed[i] -> MOTION_FLUSH_ALPHA
                changed[i] -> CONFIRM_SLOW_ALPHA
                else -> BG_ALPHA
            }
            bg[i] += alpha * (gray[i] - bg[i])
        }
        return Result(motion, score, covered, mean, meanOf(noise))
    }

    private fun meanOf(a: FloatArray): Float {
        var s = 0.0
        for (v in a) s += v
        return (s / a.size).toFloat()
    }

    /** Median of a copy of [a] (n = 4800: trivial at 4 fps). */
    private fun medianOf(a: FloatArray): Float {
        val sorted = a.copyOf()
        sorted.sort()
        return sorted[sorted.size / 2]
    }
}
