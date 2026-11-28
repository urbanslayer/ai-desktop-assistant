package dev.riko.companion.avatar

import java.io.File

/**
 * The active persona's VRM, cached on disk by persona id + avatar_version —
 * the same key riko/viewer.py uses ("fetched from the hub once per id+version
 * and cached on disk after that"). The hub's `ETag` is stored next to the
 * file as a second freshness guard: a version that changed back (re-upload
 * kept the number) still re-validates.
 *
 * The fetcher is injected (and streams straight to the destination file —
 * a 60 MB rig is never fully buffered on a 1 GB device), so the whole cache
 * logic is unit-testable without a hub; [dev.riko.companion.hub.HubClient.fetchPersonaAvatar]
 * is the real one.
 */
class AvatarStore(
    private val dir: File,
    private val fetch: (personaId: String, etag: String?, dest: File) -> Fetch,
) {
    sealed class Fetch {
        object NotModified : Fetch()
        data class Changed(val etag: String) : Fetch()
    }

    private val KEY_OK = Regex("[A-Za-z0-9._-]+")

    private fun ok(f: File) = f.isFile && f.length() > MIN_VRM_BYTES

    fun fileFor(personaId: String, version: String): File {
        val id = personaId.takeIf { KEY_OK.matches(it) } ?: "unknown"
        val v = version.takeIf { KEY_OK.matches(it) } ?: "0"
        return File(dir, "avatar-$id-$v.vrm")
    }

    private fun etagFile(personaId: String) =
        File(dir, "etag-${personaId.replace(Regex("[^A-Za-z0-9._-]"), "_")}.txt")

    private fun savedEtag(personaId: String): String? =
        runCatching { etagFile(personaId).readText().trim() }.getOrNull()?.ifEmpty { null }

    /**
     * The cached avatar for (personaId, version), downloading once if the
     * key is new. A corrupt/truncated file re-downloads. Throws when the hub
     * can't deliver (the pane then shows the fallback + the reason).
     */
    fun ensure(personaId: String, version: String): File {
        dir.mkdirs()
        val file = fileFor(personaId, version)
        if (ok(file)) return file
        val tmp = File(dir, file.name + ".part")
        runCatching { tmp.delete() }
        var result = fetch(personaId, savedEtag(personaId), tmp)
        if (result is Fetch.NotModified && !ok(file)) {
            // ETag says "unchanged" but our cache file is gone (cleaned
            // around us): drop the ETag and take the full bytes again.
            result = fetch(personaId, null, tmp)
        }
        when (result) {
            is Fetch.Changed -> {
                if (!tmp.isFile || tmp.length() <= MIN_VRM_BYTES) {
                    runCatching { tmp.delete() }
                    throw IllegalStateException("avatar file too small or missing after download")
                }
                if (!tmp.renameTo(file)) {
                    runCatching { tmp.delete() }
                    throw IllegalStateException("cannot store ${file.name}")
                }
                if (result.etag.isNotEmpty()) {
                    runCatching { etagFile(personaId).writeText(result.etag) }
                }
            }
            Fetch.NotModified -> {
                runCatching { tmp.delete() }
                if (!ok(file)) {
                    throw IllegalStateException("hub says unchanged but the cache is empty")
                }
            }
        }
        return file
    }

    /** Drop a corrupt cached file so the next [ensure] re-downloads it. */
    fun evict(personaId: String, version: String) {
        runCatching { fileFor(personaId, version).delete() }
    }

    companion object {
        /** A real VRM/GLB is far bigger; smaller means truncated/garbage. */
        const val MIN_VRM_BYTES = 1024
    }
}
