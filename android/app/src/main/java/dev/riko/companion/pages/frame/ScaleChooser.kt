package dev.riko.companion.pages.frame

/**
 * Decides whether an image should be letterboxed (FIT_CENTER) or cropped to
 * fill the view (CENTER_CROP).
 *
 * Ported from the owner's PhotoFrame app (ScaleChooser.kt, same semantics).
 *
 * With [fit] on, every photo is shrunk to fit, which also adds bars top and
 * bottom to photos shaped like the screen. With [mismatchedOnly] on, photos
 * whose orientation matches the screen keep filling it and only photos whose
 * orientation differs get shrunk. Square photos always fit. Non-positive
 * dimensions (e.g. a view that has not been laid out yet) fall back to fitting.
 *
 * Pure Kotlin, no Android imports, so it runs as a plain JVM unit test.
 * Image dimensions must already be in display orientation (EXIF applied).
 */
object ScaleChooser {
    fun shouldFit(
        fit: Boolean,
        mismatchedOnly: Boolean,
        imageW: Int,
        imageH: Int,
        viewW: Int,
        viewH: Int,
    ): Boolean {
        if (!fit) return false
        if (!mismatchedOnly) return true
        if (imageW <= 0 || imageH <= 0 || viewW <= 0 || viewH <= 0) return true
        if (imageW == imageH) return true
        val screenPortrait = viewH >= viewW
        val photoPortrait = imageH > imageW
        return photoPortrait != screenPortrait
    }
}
