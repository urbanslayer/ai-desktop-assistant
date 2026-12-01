package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/**
 * A7g: a wake window that CONTAINED a head fire is parked until the session's
 * second-stage ASR-name verdict, then stored into the tuning ring tagged
 * `accepted` / `rejected` (hard negatives for retraining) — and only while
 * the "Save wake attempts for tuning" switch is on. Unfired windows never
 * park (the activity stores them untagged, A7e behaviour).
 */
class WakeClipTaggerTest {

    @get:Rule
    val tmp = TemporaryFolder()

    private fun clock(start: Long = 1_764_508_243_000L): Pair<() -> Long, (Long) -> Unit> {
        var t = start
        return { t } to { t = it }
    }

    private fun fireSummary(persona: String = "jahoda") = WakeSummary(
        1900L, 23, listOf(WakeSummary.Entry(persona, 0.83f, 0.52f)), persona, 0.83f,
    )

    private val pcm = ShortArray(2560) { (it % 97).toShort() }

    @Test
    fun `fire window stores tagged only after the verdict and only when the switch is on`() {
        val (now, set) = clock()
        var on = false
        val tagger = WakeClipTagger(
            WakeClipStore(tmp.root), saveEnabled = { on }, nowMs = now,
        )
        // switch OFF: nothing parked, nothing written, verdict is a no-op
        tagger.onFireWindow(fireSummary(), pcm)
        assertNull(tagger.onVerdict("jahoda", true))
        assertTrue(tmp.root.listFiles()!!.isEmpty())

        on = true
        tagger.onFireWindow(fireSummary(), pcm)
        assertTrue("before the verdict nothing may touch disk", tmp.root.listFiles()!!.isEmpty())
        val rejected = tagger.onVerdict("jahoda", false)
        assertNotNull(rejected)
        assertTrue(rejected!!.name, rejected.name.contains("_rejected.wav"))
        // timestamp prefix stays first so name-sort pruning keeps working
        assertTrue(rejected.name, rejected.name.startsWith("wake-"))

        set(1_764_508_250_000L)
        tagger.onFireWindow(fireSummary(), pcm)
        val accepted = tagger.onVerdict("jahoda", true)!!
        assertTrue(accepted.name, accepted.name.contains("_accepted.wav"))

        // a verdict with nothing parked: no-op, no stray file
        assertNull(tagger.onVerdict("jahoda", true))
        assertEquals(2, tmp.root.listFiles()!!.size)
    }

    @Test
    fun `wrong-persona verdict never consumes and expired parks drop silently`() {
        val (now, set) = clock()
        val tagger = WakeClipTagger(
            WakeClipStore(tmp.root), saveEnabled = { true }, nowMs = now,
        )
        tagger.onFireWindow(fireSummary("jahoda"), pcm)
        // the verdict must come from the persona whose head fired
        assertNull(tagger.onVerdict("nicole", true))
        assertNotNull(tagger.onVerdict("jahoda", true))

        set(1_764_508_243_000L + 61_000L)   // past the 60 s park expiry
        tagger.onFireWindow(fireSummary("jahoda"), pcm)
        set(1_764_508_243_000L + 61_000L + 61_000L)
        assertNull("expired park must drop without writing", tagger.onVerdict("jahoda", false))
        assertTrue(tmp.root.listFiles()!!.none { it.name.contains("_rejected") })
    }

    @Test
    fun `same-persona parks newest-wins, pending is bounded across personas, switch re-checked at save`() {
        // one slot per persona: sessions verdict one wake turn at a time, so a
        // second fire before the first verdict means the newer clip is truth
        val dir = File(tmp.root, "newest")
        val (now, set) = clock()
        val t2 = WakeClipTagger(WakeClipStore(dir), saveEnabled = { true }, nowMs = now)
        t2.onFireWindow(fireSummary(), pcm)
        set(1_764_508_243_000L + 5_000L)
        t2.onFireWindow(fireSummary(), pcm)
        assertNotNull(t2.onVerdict("jahoda", false))
        assertEquals("newest park wins, not two files", 1, dir.listFiles()!!.size)
        // bound: maxPending windows ACROSS personas, oldest parked first evicted
        val t3 = WakeClipTagger(
            WakeClipStore(tmp.root), saveEnabled = { true }, maxPending = 3,
        )
        for (p in listOf("jahoda", "nicole", "furina", "rikka")) {
            t3.onFireWindow(fireSummary(p), pcm)
        }
        var saved = 0
        for (p in listOf("jahoda", "nicole", "furina", "rikka")) {
            if (t3.onVerdict(p, false) != null) saved++
        }
        assertEquals("only the newest 3 parks survive", 3, saved)
        // switch flipped off between park and verdict: park consumed, no file
        var on = true
        val t4 = WakeClipTagger(WakeClipStore(File(tmp.root, "off")), saveEnabled = { on })
        t4.onFireWindow(fireSummary(), pcm)
        on = false
        assertNull(t4.onVerdict("jahoda", true))
        assertTrue(File(tmp.root, "off").listFiles()?.none() ?: true)
    }
}
