package dev.riko.companion.pages.frame

import android.content.Context
import android.net.Uri
import android.provider.DocumentsContract
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.InputStream

/**
 * Ported from the owner's PhotoFrame LocalSource: reads a folder picked with
 * ACTION_OPEN_DOCUMENT_TREE. Using SAF instead of raw file paths avoids
 * scoped-storage permissions entirely and survives reboots via a persisted
 * URI grant. Recurses up to [FRAME_MAX_DEPTH] levels below the root.
 */
class LocalSource(
    private val context: Context,
    private val treeUri: Uri,
) : PhotoSource {

    override suspend fun list(): List<PhotoRef> = withContext(Dispatchers.IO) {
        val out = mutableListOf<PhotoRef>()
        walk(DocumentsContract.getTreeDocumentId(treeUri), out, 0)
        out
    }

    private fun walk(documentId: String, out: MutableList<PhotoRef>, depth: Int) {
        if (depth > FRAME_MAX_DEPTH) return
        val children = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, documentId)
        val projection = arrayOf(
            DocumentsContract.Document.COLUMN_DOCUMENT_ID,
            DocumentsContract.Document.COLUMN_DISPLAY_NAME,
            DocumentsContract.Document.COLUMN_MIME_TYPE,
            DocumentsContract.Document.COLUMN_SIZE,
            DocumentsContract.Document.COLUMN_LAST_MODIFIED,
        )
        context.contentResolver.query(children, projection, null, null, null)?.use { c ->
            while (c.moveToNext()) {
                val id = c.getString(0)
                val name = c.getString(1) ?: continue
                val mime = c.getString(2) ?: ""
                val size = if (c.isNull(3)) 0L else c.getLong(3)
                val modified = if (c.isNull(4)) 0L else c.getLong(4)

                if (mime == DocumentsContract.Document.MIME_TYPE_DIR) {
                    walk(id, out, depth + 1)
                } else if (mime.startsWith("image/") || looksLikeImage(name)) {
                    val docUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, id)
                    out += PhotoRef(docUri.toString(), name, size, modified)
                }
            }
        }
    }

    override suspend fun open(ref: PhotoRef): InputStream = withContext(Dispatchers.IO) {
        context.contentResolver.openInputStream(Uri.parse(ref.id))
            ?: throw java.io.IOException("Can't open ${ref.name}")
    }
}
