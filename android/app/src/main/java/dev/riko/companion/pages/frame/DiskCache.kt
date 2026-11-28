package dev.riko.companion.pages.frame

import java.io.File
import java.security.MessageDigest

/**
 * Ported from the owner's PhotoFrame DiskCache: keeps remote photos on disk
 * so the frame survives a dropped network and doesn't re-download the same
 * pictures every refresh. Oldest files go first once the directory exceeds
 * [maxBytes] (default 512 MB, docs/ANDROID.md A4).
 */
class DiskCache(private val dir: File, private val maxBytes: Long = 512L * 1024 * 1024) {

    init {
        dir.mkdirs()
    }

    fun keyFor(ref: PhotoRef): String = sha1("${ref.id}|${ref.modified}|${ref.size}")

    fun read(key: String): ByteArray? {
        val f = File(dir, key)
        if (!f.isFile || f.length() == 0L) return null
        f.setLastModified(System.currentTimeMillis())
        return runCatching { f.readBytes() }.getOrNull()
    }

    fun write(key: String, data: ByteArray) {
        runCatching {
            val tmp = File(dir, "$key.tmp")
            tmp.writeBytes(data)
            tmp.renameTo(File(dir, key))
            trim()
        }
    }

    /** Visible for tests: enforce the size cap now. */
    fun trim() {
        val files = dir.listFiles()?.sortedBy { it.lastModified() } ?: return
        var total = files.sumOf { it.length() }
        for (f in files) {
            if (total <= maxBytes) break
            total -= f.length()
            runCatching { f.delete() }
        }
    }

    private fun sha1(input: String): String =
        MessageDigest.getInstance("SHA-1")
            .digest(input.toByteArray())
            .joinToString("") { "%02x".format(it) }
}
