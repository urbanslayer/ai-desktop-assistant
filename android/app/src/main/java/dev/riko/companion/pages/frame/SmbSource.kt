package dev.riko.companion.pages.frame

import jcifs.CIFSContext
import jcifs.smb.SmbFile
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.InputStream

/**
 * Ported from the owner's PhotoFrame SmbSource: jcifs-ng speaks SMB2/SMB3.
 * Anonymous access works by leaving user and password empty. Everything here
 * stays off the main thread. Recurses up to [FRAME_MAX_DEPTH] levels deep.
 */
class SmbSource(
    private val host: String,
    private val share: String,
    private val path: String,
    private val user: String,
    private val password: String,
    private val domain: String,
) : PhotoSource {

    private val cifs: CIFSContext by lazy {
        SmbConnection.context(user, password, domain)
    }

    override suspend fun list(): List<PhotoRef> = withContext(Dispatchers.IO) {
        val out = mutableListOf<PhotoRef>()
        walk(SmbFile(SmbConnection.rootUrl(host, share, path), cifs), out, 0)
        out
    }

    private fun walk(dir: SmbFile, out: MutableList<PhotoRef>, depth: Int) {
        if (depth > FRAME_MAX_DEPTH) return
        val children = runCatching { dir.listFiles() }.getOrNull() ?: return
        for (child in children) {
            runCatching {
                if (child.isDirectory) {
                    walk(child, out, depth + 1)
                } else if (looksLikeImage(child.name)) {
                    out += PhotoRef(
                        id = child.url.toString(),
                        name = child.name,
                        size = child.length(),
                        modified = child.lastModified(),
                    )
                }
            }
        }
    }

    override suspend fun open(ref: PhotoRef): InputStream = withContext(Dispatchers.IO) {
        SmbFile(ref.id, cifs).inputStream
    }

    override fun close() {
        runCatching { cifs.close() }
    }
}
