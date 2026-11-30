package dev.riko.companion.core

import java.io.File
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

/**
 * A7d persistent diagnostics: a rolling, app-private event log of the listen
 * pipeline (docs/ANDROID.md "A7d"). The owner's Show rotates logcat within a
 * minute (the page's /next poll is chatty), so when a turn "did nothing" the
 * device-side evidence was already gone before anyone could read it (owner
 * report 30 Nov). This log is small, slow-rolling, and survives rotation AND
 * app restarts; the owner/reviewer reads it without root:
 *
 *   adb shell run-as dev.riko.companion cat files/diag/riko-events.log
 *
 * Content rules (hard, unit-tested):
 *  - state transitions and outcomes ONLY: timestamps, categories, numbers.
 *  - never transcript text, never audio, never secrets — [sanitize] strips
 *    URLs and key/token/Bearer material defensively, so a caller that
 *    pastes a full hub URL into a message can never leak the key to disk.
 *  - rotation: the active file rolls at [maxBytes] into `.1`, `.1` into `.2`,
 *    `.2` is dropped (so ~3x maxBytes of history total).
 */
class DiagLog(
    private val dir: File,
    private val maxBytes: Long = 512L * 1024,
    private val keep: Int = 2,
    private val now: () -> Long = System::currentTimeMillis,
) {
    private val lock = Any()

    /** Test seam: pure-JVM tests flip this to false to keep the file rule local. */
    @Volatile
    var enabled = true

    private val fileName = "riko-events.log"

    val file: File get() = File(dir, fileName)

    init {
        runCatching { dir.mkdirs() }
    }

    /** One line: `2026-11-30T13:18:48.123Z [category] message`. */
    fun event(category: String, message: String) {
        if (!enabled) return
        val line = "%s [%s] %s\n".format(formatTime(now()), category, sanitize(message))
        synchronized(lock) {
            runCatching {
                rotateIfNeeded(line.length.toLong())
                file.appendText(line)
            } // diagnostics must never take the app down
        }
    }

    /** Rotate so the append cannot exceed [maxBytes]; keep [keep] old files. */
    private fun rotateIfNeeded(incoming: Long) {
        val f = file
        if (!f.isFile || f.length() + incoming <= maxBytes) return
        for (i in keep downTo 1) {
            val from = if (i == 1) f else File(dir, "$fileName.${i - 1}")
            val to = File(dir, "$fileName.$i")
            if (i == keep) to.delete()
            from.renameTo(to)
        }
    }

    companion object {
        private val URL = Regex("https?://\\S+", RegexOption.IGNORE_CASE)
        private val SECRET = Regex(
            "(?i)\\b(authorization|proxy-authorization|api[_-]?key|access[_-]?key|hub[_-]?key|" +
                "asr[_-]?key|key|token|secret|password|passwd|pass|bearer)\\b(\\s*[=:]\\s*)(\\S+)",
        )
        private val BEARER = Regex("(?i)\\bbearer\\s+[A-Za-z0-9._~+/=-]+")

        private val TIME: DateTimeFormatter =
            DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'").withZone(ZoneOffset.UTC)

        private fun formatTime(ms: Long): String = TIME.format(Instant.ofEpochMilli(ms))

        /**
         * Strip anything that smells like a URL or a credential value before
         * a line reaches the disk. Transcript text never reaches DiagLog at
         * all (callers log lengths, not text), so there is nothing to keep
         * here except structure.
         */
        fun sanitize(line: String): String =
            SECRET.replace(BEARER.replace(URL.replace(line, "url"), "bearer [redacted]")) { m ->
                m.groupValues[1] + m.groupValues[2] + "[redacted]"
            }
    }
}

/**
 * Process-wide handle: [dev.riko.companion.Riko.init] installs the real log
 * (files/diag/riko-events.log); every call site goes through [event], which
 * is a no-op before init and in plain-JVM tests that install nothing.
 */
object Diag {
    @Volatile
    var log: DiagLog? = null

    fun event(category: String, message: String) {
        log?.event(category, message)
    }
}
