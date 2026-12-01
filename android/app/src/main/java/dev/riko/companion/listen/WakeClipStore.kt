package dev.riko.companion.listen

import java.io.File
import java.io.OutputStream
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

/**
 * A7e opt-in store of recent wake attempts for threshold calibration: the
 * raw PCM of the last [maxClips] closed [WakeWindow]s as 16 kHz mono WAVs
 * under `files/diag/wake/`, ring-replaced (oldest deleted first). The owner
 * switches it on in Settings > Voice when he wants to help tune the heads;
 * the app NEVER uploads anything — the files sit on the device until he
 * consents to us pulling them (`adb pull` with `run-as`).
 *
 * The score summary travels IN the filename, e.g.
 * `wake-20261130-155043.421Z_jahoda=0.213t0.52_nicole=0.031t0.3.wav`
 * (timestamp first, so a plain name sort is chronological and pruning the
 * oldest needs no metadata file). Pure JVM + [java.io] — unit-testable.
 */
class WakeClipStore(
    private val dir: File,
    private val maxClips: Int = 20,
    private val sampleRate: Int = OwwFrontEnd.SAMPLE_RATE,
) {
    /**
     * Write one clip WAV; returns the file, or null on any IO failure
     * (diagnostics must never take the pipeline down). Always prunes back to
     * [maxClips] files so the store cannot grow unbounded (≈20 × 80 KB).
     * A7g: [tag] (`accepted` / `rejected`) is appended to the filename so
     * fire clips can serve as training positives / hard negatives; the tag
     * sits AFTER the timestamp prefix, so name-sort pruning stays correct.
     */
    fun save(pcm: ShortArray, summary: WakeSummary, timestampMs: Long, tag: String? = null): File? = runCatching {
        dir.mkdirs()
        val f = File(dir, nameFor(timestampMs, summary, tag))
        f.outputStream().use { out ->
            writeWavHeader(out, pcm.size, sampleRate)
            for (s in pcm) {                       // PCM16 little-endian
                out.write(s.toInt() and 0xFF)
                out.write((s.toInt() shr 8) and 0xFF)
            }
        }
        prune()
        f
    }.getOrNull()

    private fun prune() {
        val files = dir.listFiles { f: File -> f.isFile && f.name.startsWith(PREFIX) && f.name.endsWith(".wav") }
            ?: return
        if (files.size <= maxClips) return
        files.sortBy { it.name }                  // timestamp prefix == chronological
        files.take(files.size - maxClips).forEach { it.delete() }
    }

    companion object {
        const val PREFIX = "wake-"

        private val NAME_TIME: DateTimeFormatter =
            DateTimeFormatter.ofPattern("yyyyMMdd-HHmmss.SSS'Z'").withZone(ZoneOffset.UTC)

        /** persona ids come from the hub — keep the name filesystem-safe */
        private fun sanitize(id: String): String =
            id.replace(Regex("[^A-Za-z0-9._-]"), "_").take(24)

        internal fun nameFor(timestampMs: Long, summary: WakeSummary, tag: String? = null): String {
            val scores = if (summary.scoredChunks == 0) "nochunks" else
                summary.entries.joinToString("_") {
                    // Float.toString is locale-independent (no String.format)
                    "${sanitize(it.personaId)}=${it.maxScore}t${it.threshold}"
                }
            val safe = "$PREFIX${NAME_TIME.format(Instant.ofEpochMilli(timestampMs))}_$scores" +
                (tag?.takeIf { it.isNotBlank() }?.let { "_${sanitize(it)}" } ?: "")
            return (if (safe.length > 200) safe.take(200) else safe) + ".wav"
        }

        internal fun writeWavHeader(out: OutputStream, samples: Int, sampleRate: Int) {
            val byteRate = sampleRate * 2                    // mono PCM16
            val dataLen = samples * 2
            fun i32(v: Int) = out.write(byteArrayOf(
                v.toByte(), (v shr 8).toByte(), (v shr 16).toByte(), (v shr 24).toByte(),
            ))
            fun i16(v: Int) = out.write(byteArrayOf(v.toByte(), (v shr 8).toByte()))
            out.write("RIFF".toByteArray()); i32(36 + dataLen)
            out.write("WAVE".toByteArray())
            out.write("fmt ".toByteArray()); i32(16); i16(1); i16(1)
            i32(sampleRate); i32(byteRate); i16(2); i16(16)
            out.write("data".toByteArray()); i32(dataLen)
        }
    }
}
