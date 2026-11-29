package dev.riko.companion.listen

import android.util.Log
import java.io.File
import java.util.Properties

/**
 * A7 cache for per-persona wake-word heads (docs/ANDROID.md):
 *
 *  - heads live in the FILES DIR (never the APK — the openWakeWord
 *    pretrained heads are CC BY-NC-SA and may not ship);
 *  - advertised by the persona JSON as `wakeword: {phrase, version}`;
 *    absent advertisement or hub 404 → no head → text name gate;
 *  - stored per version with the hub ETag; version change re-fetches,
 *    a corrupt file is deleted with ONE log line and the persona falls
 *    back to the text gate;
 *  - a `manual/` dir answers for debug builds only (BuildConfig.DEBUG is
 *    checked by the loader — the store just exposes the files).
 *
 * Plain JVM (File + Properties) so the cache rules are unit-testable.
 */
class WakeWordStore(private val dir: File) {

    data class Head(
        val personaId: String,
        val file: File,
        val version: String,
        val etag: String?,
        val manual: Boolean,
    )

    data class Advertised(val personaId: String, val phrase: String, val version: String)

    /** The hub fetch outcome (mirrors HubClient.WakewordFetch without the dep). */
    class HubFetch(val status: Int, val etag: String?, val bytes: ByteArray?)

    private val props = File(dir, "store.properties")

    /** The cached head for a persona (manual override wins for debug). */
    fun cached(personaId: String): Head? =
        manualFile(personaId)?.let { Head(personaId, it, "manual", null, true) }
            ?: cachedStored(personaId)

    /** Debug-only sideloaded heads (the loader gates on BuildConfig.DEBUG). */
    fun manualHeads(): List<Head> {
        val manual = File(dir, "manual")
        return manual.listFiles { f: File -> f.isFile && f.name.endsWith(".onnx") }
            ?.map { Head(it.name.removeSuffix(".onnx"), it, "manual", null, true) }
            ?.sortedBy { it.personaId }
            ?: emptyList()
    }

    fun manualFile(personaId: String): File? {
        val f = File(File(dir, "manual"), "$personaId.onnx")
        return if (f.isFile && f.length() > 0) f else null
    }

    /**
     * Reconcile the cache with the persona advertisement. [fetch] wraps
     * HubClient.fetchWakewordHead (200 body / 304 / 404). Personas with no
     * advertisement lose their cached head. Returns the heads now cached,
     * keyed by persona id (manual debug heads always win).
     */
    fun sync(
        advertised: List<Advertised>,
        fetch: (personaId: String, etag: String?) -> HubFetch,
    ): Map<String, Head> {
        val keep = advertised.mapTo(HashSet()) { it.personaId }
        for (existing in dir.listFiles { f: File -> f.isFile && f.name.endsWith(".onnx") } ?: emptyArray()) {
            val id = existing.name.removeSuffix(".onnx")
            if (id !in keep) {
                Log.i(TAG, "wakeword cache: $id lost its advertisement — dropped")
                drop(id)
            }
        }
        val out = HashMap<String, Head>()
        for (a in advertised) {
            val current = cachedStored(a.personaId)
            if (current != null && current.version == a.version) {
                out[a.personaId] = current
                continue                                  // version match: no fetch
            }
            try {
                val r = fetch(a.personaId, current?.etag)
                when (r.status) {
                    200 -> if (r.bytes != null && r.bytes.isNotEmpty()) {
                        put(a.personaId, r.bytes, a.version, r.etag)
                        Log.i(TAG, "wakeword cache: ${a.personaId} -> ${a.version} (${r.bytes.size} B)")
                    } else {
                        Log.w(TAG, "wakeword ${a.personaId}: empty body kept as-is")
                    }
                    304 -> Log.d(TAG, "wakeword cache: ${a.personaId} etag fresh")
                    404 -> {
                        Log.i(TAG, "wakeword ${a.personaId}: hub says none — cache dropped")
                        drop(a.personaId)
                    }
                }
            } catch (e: Exception) {
                Log.w(TAG, "wakeword fetch ${a.personaId} failed: ${e.message}")
            }
            cachedStored(a.personaId)?.let { out[a.personaId] = it }
        }
        for (h in manualHeads()) out[h.personaId] = h
        return out
    }

    /** Corrupt/unreadable head after a load failure: one line, then text gate. */
    fun invalidate(personaId: String, why: String) {
        Log.w(TAG, "wakeword head $personaId dropped (corrupt?): $why")
        drop(personaId)
    }

    /** Everything cached right now, keyed by persona id (settings display). */
    fun heads(): Map<String, Head> =
        (dir.listFiles { f: File -> f.isFile && f.name.endsWith(".onnx") } ?: emptyArray())
            .mapNotNull { cachedStored(it.name.removeSuffix(".onnx")) }
            .associateBy { it.personaId }

    private fun drop(personaId: String) {
        File(dir, "$personaId.onnx").delete()
        meta().let {
            it.remove("$personaId.version")
            it.remove("$personaId.etag")
            save(it)
        }
    }

    private fun put(personaId: String, bytes: ByteArray, version: String, etag: String?) {
        dir.mkdirs()
        val tmp = File(dir, "$personaId.onnx.tmp")
        tmp.writeBytes(bytes)
        val dst = File(dir, "$personaId.onnx")
        if (!tmp.renameTo(dst)) {                          // FS quirks: fallback copy
            tmp.copyTo(dst, overwrite = true)
            tmp.delete()
        }
        meta().let {
            it.setProperty("$personaId.version", version)
            if (etag != null) it.setProperty("$personaId.etag", etag) else it.remove("$personaId.etag")
            save(it)
        }
    }

    private fun cachedStored(personaId: String): Head? {
        val file = File(dir, "$personaId.onnx")
        val p = meta()
        val version = p.getProperty("$personaId.version") ?: return null
        if (version.isEmpty() || !file.isFile || file.length() <= 0) return null
        return Head(personaId, file, version, p.getProperty("$personaId.etag"), manual = false)
    }

    private fun meta(): Properties = Properties().also { p ->
        if (props.isFile) props.inputStream().use { p.load(it) }
    }

    private fun save(p: Properties) {
        dir.mkdirs()
        props.outputStream().use { p.store(it, "riko wake-word head cache") }
    }

    companion object {
        private const val TAG = "Riko"
    }
}
