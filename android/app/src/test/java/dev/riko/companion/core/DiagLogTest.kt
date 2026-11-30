package dev.riko.companion.core

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/**
 * A7d: the rolling event log — rotation bounds (size + file count), and the
 * hard rule that secrets/URLs can never reach the disk (the file is world
 * readable through `run-as`, and the reviewer pastes it around).
 */
class DiagLogTest {

    @get:Rule
    val tmp = TemporaryFolder()

    private var t = 1_700_000_000_000L
    private fun log(maxBytes: Long = 512L * 1024, keep: Int = 2) =
        DiagLog(tmp.root, maxBytes = maxBytes, keep = keep, now = { t })

    @Test
    fun `lines are timestamped and categorized`() {
        val d = log()
        d.event("app", "start mode=wake_word")
        val text = d.file.readText()
        assertTrue("timestamp missing: $text",
            Regex("""\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z \[app] """).containsMatchIn(text))
        assertTrue(text.contains("start mode=wake_word"))
    }

    @Test
    fun `rotation keeps two history files and bounds every size`() {
        val max = 600L
        val d = log(maxBytes = max, keep = 2)
        // one line ≈ 60 B: 60 lines ≈ 6 KB — 10x the cap, several rotations
        repeat(60) { i ->
            t += 1_000
            d.event("vad", "segment end id=$i dur=1.28s voiced=0.90s outcome=wake")
        }
        val files = tmp.root.listFiles { f: File -> f.name.startsWith("riko-events.log") }!!.toList()
        assertEquals("active + 2 rotated files", 3, files.size)
        files.forEach { f ->
            assertTrue("${f.name} is ${f.length()} B > $max", f.length() <= max)
        }
        // the active file holds the NEWEST events, .2 strictly older survivors
        val active = d.file.readLines().filter { it.isNotBlank() }
        val older = File(tmp.root, "riko-events.log.2").readLines().filter { it.isNotBlank() }
        fun idOf(line: String) = Regex("id=(\\d+)").find(line)!!.groupValues[1].toInt()
        assertTrue(active.last().contains("id=59"))
        assertTrue("rotated history must hold older events",
            older.maxOf(::idOf) < active.minOf(::idOf))
        assertTrue("history files must not be empty", older.isNotEmpty())
        assertTrue(active.size < 60)
    }

    @Test
    fun `the oldest generation is dropped, not the newest`() {
        val d = log(maxBytes = 400L, keep = 2)
        // three full generations of one id each: gen 0 must be gone
        for (gen in 0..2) {
            repeat(12) { d.event("turn", "chat end gen=$gen pad=${"-".repeat(40)}") }
        }
        val all = tmp.root.listFiles { f: File -> f.name.startsWith("riko-events.log") }!!
            .map { it.readText() }.joinToString("\n")
        assertFalse("oldest generation must be dropped", all.contains("gen=0"))
        assertTrue("newest generation must be present", all.contains("gen=2"))
    }

    @Test
    fun `no secrets or key-carrying urls ever reach the disk`() {
        val d = log()
        d.event("asr", "req url=http://192.0.2.7:8001/v1/audio/transcriptions?key=sup3rsecret asr_key=another1 Bearer totp-secret")
        d.event("chat", "end status=200 ms=35012 hub_key=leakme Authorization: leakme2")
        val text = d.file.readText()
        listOf("sup3rsecret", "another1", "totp-secret", "leakme", "leakme2", "192.0.2.7").forEach {
            assertFalse("secret leaked to diag log: $it\n$text", text.contains(it))
        }
        assertTrue("redaction marker missing", text.contains("[redacted]"))
        assertTrue("url marker missing", text.contains("url"))
        // structure of the line survives (category + verb kept)
        assertTrue(text.contains("[asr] req"))
        assertTrue(text.contains("[chat] end status=200 ms=35012"))
    }

    @Test
    fun `sanitize keeps plain diagnostic words intact`() {
        val s = DiagLog.sanitize("wake fire persona=jahoda score=0.87 thr=0.42")
        assertEquals("wake fire persona=jahoda score=0.87 thr=0.42", s)
    }
}
