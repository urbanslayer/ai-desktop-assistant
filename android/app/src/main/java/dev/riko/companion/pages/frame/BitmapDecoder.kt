package dev.riko.companion.pages.frame

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import androidx.exifinterface.media.ExifInterface
import java.io.ByteArrayInputStream

/**
 * Ported from the owner's PhotoFrame BitmapDecoder with the A4 memory rule
 * (docs/ANDROID.md "Photo frame page"): decode SAMPLED to the target size and
 * in RGB_565 — on the 1 GB Show the avatar already runs at ~340-400 MB PSS,
 * so a full-size ARGB_8888 4000x3000 decode (48 MB) is a luxury we can't
 * afford while the frame page is visible.
 *
 * Decodes straight from a byte array rather than a stream, because we need
 * two passes (bounds, then pixels) plus a third for EXIF, and remote streams
 * are not rewindable. Photos are a few MB; the Show has room for ONE of them.
 */
object BitmapDecoder {

    /**
     * Decode [bytes] down to roughly [reqWidth]x[reqHeight] (the view size).
     * Returns null for anything BitmapFactory rejects (corrupt file).
     */
    fun decode(bytes: ByteArray, reqWidth: Int, reqHeight: Int): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
        if (bounds.outWidth <= 0 || bounds.outHeight <= 0) return null

        val opts = BitmapFactory.Options().apply {
            inSampleSize = sampleSize(bounds.outWidth, bounds.outHeight, reqWidth, reqHeight)
            // Photos are opaque; RGB_565 halves the bitmap bytes vs ARGB_8888
            // with no visible loss on this panel (docs/ANDROID.md A4 memory rule).
            inPreferredConfig = Bitmap.Config.RGB_565
        }
        val decoded = BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts) ?: return null

        val degrees = orientationDegrees(bytes)
        if (degrees == 0) return decoded

        return runCatching {
            val m = Matrix().apply { postRotate(degrees.toFloat()) }
            Bitmap.createBitmap(decoded, 0, 0, decoded.width, decoded.height, m, true)
                .also { if (it !== decoded) decoded.recycle() }
        }.getOrDefault(decoded)
    }

    /**
     * Largest power-of-two sampling that keeps the decode at least as big as
     * the target (Android's documented subsampling rule). Exposed for tests:
     * 4000x3000 into a 960x480 view samples by 4 (1000x750, 1.4 MB RGB_565).
     */
    fun sampleSize(width: Int, height: Int, reqWidth: Int, reqHeight: Int): Int {
        if (reqWidth <= 0 || reqHeight <= 0) return 1
        var sample = 1
        while (width / (sample * 2) >= reqWidth && height / (sample * 2) >= reqHeight) {
            sample *= 2
        }
        return sample
    }

    /** EXIF orientation tag → clockwise degrees. Unknown/broken EXIF = 0. */
    fun orientationDegreesFromTag(tag: Int): Int = when (tag) {
        ExifInterface.ORIENTATION_ROTATE_90 -> 90
        ExifInterface.ORIENTATION_ROTATE_180 -> 180
        ExifInterface.ORIENTATION_ROTATE_270 -> 270
        else -> 0
    }

    private fun orientationDegrees(bytes: ByteArray): Int = runCatching {
        val exif = ExifInterface(ByteArrayInputStream(bytes))
        orientationDegreesFromTag(
            exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL),
        )
    }.getOrDefault(0)
}
