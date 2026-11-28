package dev.riko.companion.pages.frame

import java.io.InputStream

/**
 * Ported from the owner's PhotoFrame app (PhotoSource.kt).
 *
 * One photo, wherever it lives. [id] is whatever the owning source needs to
 * fetch it again: a document URI, an absolute WebDAV URL, an smb:// URL.
 */
data class PhotoRef(
    val id: String,
    val name: String,
    val size: Long,
    val modified: Long,
)

interface PhotoSource {
    /** Enumerate every image below the configured root. Runs off the main thread. */
    suspend fun list(): List<PhotoRef>

    /** Open the bytes for one photo. Caller closes the stream. */
    suspend fun open(ref: PhotoRef): InputStream

    fun close() {}
}

/** How deep the recursive scans (SAF tree, WebDAV, SMB) walk below the root. */
const val FRAME_MAX_DEPTH = 8

private val IMAGE_EXTENSIONS = setOf(
    "jpg", "jpeg", "png", "webp", "gif", "bmp", "heic", "heif",
)

fun looksLikeImage(name: String): Boolean =
    name.substringAfterLast('.', "").lowercase() in IMAGE_EXTENSIONS
