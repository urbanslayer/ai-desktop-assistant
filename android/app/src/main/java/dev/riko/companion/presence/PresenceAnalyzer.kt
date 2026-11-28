package dev.riko.companion.presence

import java.nio.ByteBuffer

/**
 * The camera-facing half of presence: raw YUV luma in, scalar verdicts out.
 *
 * The privacy boundary of docs/ANDROID.md ("No image ever leaves the device
 * or is stored") lives here: [onLuma] box-downsamples the Y plane straight
 * into a reused float grid, so a full frame exists for microseconds on the
 * analyzer thread and NOTHING (no Bitmap, no byte copy) is retained, exposed
 * or forwarded — PresenceAnalyzerTest asserts that on the public surface.
 *
 * Throttle: at most one processed frame per [minFrameIntervalMs]
 * (default 250 ms = the ≤ 4 fps budget); extra camera callbacks return
 * false and cost one buffer scan each.
 */
class PresenceAnalyzer(
    val gridW: Int = MotionDetector.DOWN_W,
    val gridH: Int = MotionDetector.DOWN_H,
    val minFrameIntervalMs: Long = 250L,
    private val clock: () -> Long = System::currentTimeMillis,
) {
    private val grid = FloatArray(gridW * gridH)
    private val detector = MotionDetector(gridW, gridH)
    private var lastProcessedMs = -1L

    /** Processed frames (fps = processed / elapsed) — for the debug line. */
    var processedFrames = 0L
        private set

    /** Set by the shell (Settings > Presence sensitivity, 0..1). */
    var sensitivity: Float
        get() = detector.sensitivity
        set(v) { detector.sensitivity = v }

    fun reset() {
        detector.reset()
        lastProcessedMs = -1L
        processedFrames = 0
    }

    /**
     * One camera luma plane (ImageFormat.YUV_420_888 plane 0). Returns true
     * when the frame was processed (not throttled). [y] is NEVER retained.
     */
    fun onLuma(
        width: Int,
        height: Int,
        rowStride: Int,
        y: ByteBuffer,
    ): Boolean {
        val now = clock()
        if (lastProcessedMs >= 0 && now - lastProcessedMs < minFrameIntervalMs) return false
        if (width < gridW || height < gridH) return false // degenerate feed
        downsample(width, height, rowStride, y, grid)
        detector.onFrame(grid, now)
        lastProcessedMs = now
        processedFrames += 1
        return true
    }

    /** The latest verdicts (motion / shutter-closed), scalars only. */
    fun lastMotion(): Boolean = detector.lastMotion()
    fun lastCovered(): Boolean = detector.lastCovered()
    fun lastScore(): Float = detector.lastScore()
    fun lastLuma(): Float = detector.lastLuma()

    private fun downsample(
        width: Int,
        height: Int,
        rowStride: Int,
        y: ByteBuffer,
        out: FloatArray,
    ) {
        // Box means: cell = (width/gridW) x (height/gridH) source pixels.
        // Integer stepping, single pass, ~77k reads per frame at 4 fps.
        val pos = y.position()
        val cw = width / gridW
        val ch = height / gridH
        for (gy in 0 until gridH) {
            val srcY0 = gy * height / gridH
            var row = pos + srcY0 * rowStride
            for (gx in 0 until gridW) {
                val srcX0 = gx * width / gridW
                var sum = 0
                var sy = srcY0
                val syEnd = sy + ch
                while (sy < syEnd) {
                    var sx = srcX0
                    val sxEnd = sx + cw
                    while (sx < sxEnd) {
                        sum += (y.get(row + sx).toInt() and 0xFF)
                        sx += 1
                    }
                    row += rowStride
                    sy += 1
                }
                row = pos + srcY0 * rowStride
                out[gy * gridW + gx] = (sum.toFloat() / (cw * ch))
            }
        }
    }
}
