package dev.riko.companion.listen

import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.KeyValueStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * A7e: one summary line per gated wake window (armed + scored chunks + per
 * head MAX vs the threshold in force, whatever the value) + the opt-in
 * local WAV ring store. The owner's real "hey Jahoda" missed at 15:50 left
 * no score at all in the A7d log — these tests pin the evidence the next
 * miss must produce.
 */
class WakeWindowTest {

    @get:Rule
    val tmp = TemporaryFolder()

    private val thresholds = mapOf("jahoda" to 0.52f, "nicole" to 0.30f)
    private fun clock(start: Long = 1_000_000L): Pair<() -> Long, (Long) -> Unit> {
        var t = start
        return { t } to { t = it }
    }

    private fun window(
        heads: List<String> = listOf("jahoda", "nicole"),
        now: () -> Long = { 0L },
    ) = WakeWindow(heads, { thresholds[it] ?: 0.5f }, nowMs = now)

    // ── summary line (fake heads: score maps directly, no ONNX) ──

    @Test
    fun `closed window logs armed scored chunks and per-head max vs threshold`() {
        val (now, set) = clock()
        val w = window(now = now)
        var closed: WakeSummary? = null
        w.onClose = { s, _ -> closed = s }

        w.arm()
        set(1_001_900L)                                   // 1.9 s window
        w.chunk(mapOf("jahoda" to 0.10f, "nicole" to 0.01f))
        w.chunk(mapOf("jahoda" to 0.21f, "nicole" to 0.03f))
        w.chunk(mapOf("jahoda" to 0.05f, "nicole" to 0.02f))
        val s = w.close()!!

        assertEquals(1900L, s.durationMs)
        assertEquals(3, s.scoredChunks)
        val line = s.line()
        // the exact A7e evidence format: max wins, threshold in force shown
        assertTrue(line, line.contains("window armed=yes 1.9s scored=3"))
        assertTrue(line, line.contains("jahoda=0.21/0.52"))
        assertTrue(line, line.contains("nicole=0.03/0.30"))
        assertEquals(s, closed)
        assertFalse("window is closed after close()", w.open)
    }

    @Test
    fun `a head that never scored still shows zero max against its threshold`() {
        val w = window()
        w.arm()
        w.chunk(mapOf("jahoda" to 0.0f))
        val line = w.close()!!.line()
        assertTrue(line, line.contains("jahoda=0.00/0.52 nicole=0.00/0.30"))
    }

    @Test
    fun `window with zero scored chunks is still logged (front end silent)`() {
        val (now, set) = clock()
        val w = window(now = now)
        w.arm()
        set(1_000_500L)
        val s = w.close()!!
        assertEquals(0, s.scoredChunks)
        assertTrue(s.line(), s.line().contains("window armed=yes 0.5s scored=0 max: none"))
    }

    @Test
    fun `close without arm and cancel after arm emit nothing`() {
        val w = window()
        assertNull(w.close())
        var fired = 0
        w.onClose = { _, _ -> fired++ }
        w.arm()
        w.chunk(mapOf("jahoda" to 0.9f))
        w.cancel()
        assertNull("cancel must not produce a summary", w.close())
        assertEquals(0, fired)
    }

    @Test
    fun `chunks outside an open window are ignored and each arm resets counters`() {
        val w = window()
        w.chunk(mapOf("jahoda" to 0.9f))                  // gate closed: ignored
        w.arm()
        w.chunk(mapOf("jahoda" to 0.1f))
        val first = w.close()!!
        assertEquals(1, first.scoredChunks)
        assertEquals(0.1f, first.entries.first { it.personaId == "jahoda" }.maxScore, 0f)
        w.arm()                                           // fresh episode
        assertEquals(0, w.close()!!.scoredChunks)
    }

    @Test
    fun `pcm keeps the first capped seconds from the catch-up audio on`() {
        val w = WakeWindow(listOf("jahoda"), { 0.5f }, pcmCapSamples = 1000)
        var pcm: ShortArray? = null
        w.onClose = { _, p -> pcm = p }
        w.arm(catchUp = listOf(ShortArray(512) { 7 }, ShortArray(512) { 8 }))
        w.frame(ShortArray(512) { 9 })                    // over the cap: entirely dropped
        w.close()
        val p = pcm!!
        assertEquals(1000, p.size)                        // capped at the first 1000
        assertEquals(7.toShort(), p[0])
        assertEquals(8.toShort(), p[512])                 // catch-up sits at the start
        assertEquals(8.toShort(), p[999])                 // cap trims INSIDE the 2nd frame
    }

    // ── pipeline seam: arm on gate open, close exactly once after the last frame ──

    private class RecordingScorer : WakeScorer {
        val feeds = java.util.concurrent.atomic.AtomicInteger()
        val latch = CountDownLatch(1)
        var feedsAtEnd = -1
        var ends = 0
        var primes = 0
        override fun feed(frame: ShortArray): List<WakeFire> { feeds.incrementAndGet(); return emptyList() }
        override fun reset() {}
        override fun primeFrontEnd() { primes++ }
        override fun endWindow() { feedsAtEnd = feeds.get(); ends++; latch.countDown() }
        override fun close() {}
    }

    @Test
    fun `pipeline opens the window at arm and closes it once after the final frame`() {
        val scorer = RecordingScorer()
        val gate = VadWakeGate()
        val w = window()
        val pipeline = WakePipeline(scorer, gate, queueCapacityFrames = 64, window = w)
        try {
            val f = ShortArray(Vad.FRAME_SAMPLES)
            repeat(5) { pipeline.onFrame(f, 0.9f) }       // arm + keep open
            repeat(gate.hangFrames + 2) { pipeline.onFrame(f, 0.0f) }
            assertTrue("endWindow must fire on gate close", scorer.latch.await(3, TimeUnit.SECONDS))
            Thread.sleep(100)                             // nothing may arrive after the end
            assertEquals(1, scorer.ends)
            // a fresh gate's ring holds only the arm frame, so the catch-up
            // replay is 1 feed; then 4 live + hangFrames hang feeds, all
            // scored BEFORE the EndJob (single worker, FIFO queue)
            val expected = 1 + 4 + gate.hangFrames
            assertEquals(expected.toLong(), scorer.feedsAtEnd.toLong())
            assertEquals(expected.toLong(), scorer.feeds.get().toLong())
            assertEquals(1, scorer.primes)
            assertFalse(w.open)
        } finally {
            pipeline.stop()
        }
    }

    // ── WakeClipStore: WAV format + ring cap + opt-in default ──

    @Test
    fun `clip store writes a valid 16 kHz mono PCM16 WAV with the scores in the name`() {
        val store = WakeClipStore(tmp.root)
        val pcm = ShortArray(1600) { (it * 3 - 30000).toShort() }
        val summary = WakeSummary(
            durationMs = 1900, scoredChunks = 23,
            entries = listOf(
                WakeSummary.Entry("jahoda", 0.213f, 0.52f),
                WakeSummary.Entry("nicole p", 0.031f, 0.3f),   // id needs sanitising
            ),
        )
        val f = store.save(pcm, summary, 1_764_508_243_421L)!!
        assertTrue(f.name, f.name.startsWith("wake-20251130-131043.421Z_jahoda=0.213t0.52_nicole_p=0.031t0.3"))
        assertTrue(f.name, f.name.endsWith(".wav"))
        val bytes = f.readBytes()
        assertEquals(44 + pcm.size * 2, bytes.size)
        assertEquals("RIFF", String(bytes, 0, 4, Charsets.US_ASCII))
        assertEquals("WAVE", String(bytes, 8, 4, Charsets.US_ASCII))
        assertEquals("fmt ", String(bytes, 12, 4, Charsets.US_ASCII))
        assertEquals("data", String(bytes, 36, 4, Charsets.US_ASCII))
        fun i32(off: Int) = (bytes[off].toInt() and 0xFF) or
            ((bytes[off + 1].toInt() and 0xFF) shl 8) or
            ((bytes[off + 2].toInt() and 0xFF) shl 16) or
            ((bytes[off + 3].toInt() and 0xFF) shl 24)
        assertEquals(36 + pcm.size * 2, i32(4))           // RIFF chunk size
        assertEquals(16, i32(16))                         // fmt size
        assertEquals(16000, i32(24))                      // sample rate
        assertEquals(32000, i32(28))                      // byte rate (mono PCM16)
        assertEquals(pcm.size * 2, i32(40))               // data size
        // samples round-trip little-endian
        val s0 = ((bytes[44].toInt() and 0xFF) or ((bytes[45].toInt() and 0xFF) shl 8)).toShort()
        assertEquals(pcm[0], s0)
        val sN = ((bytes[44 + 2].toInt() and 0xFF) or ((bytes[45 + 2].toInt() and 0xFF) shl 8)).toShort()
        assertEquals(pcm[1], sN)
    }

    @Test
    fun `unscored window names the clip nochunks`() {
        val name = WakeClipStore.nameFor(1_764_508_243_421L, WakeSummary(500, 0, emptyList()))
        assertTrue(name, name.contains("_nochunks.wav"))
    }

    @Test
    fun `ring keeps the newest 20 clips and deletes the oldest first`() {
        val store = WakeClipStore(tmp.root, maxClips = 20)
        val pcm = ShortArray(800)
        val summary = WakeSummary(1000, 1, listOf(WakeSummary.Entry("jahoda", 0.1f, 0.5f)))
        val base = 1_764_508_243_000L
        repeat(25) { store.save(pcm, summary, base + it * 1_000L) }   // 25 s apart: distinct names
        val files = tmp.root.listFiles { f: File -> f.name.startsWith("wake-") }!!.toList()
        assertEquals(20, files.size)
        val names = files.map { it.name }.sorted()
        // oldest 5 pruned: the kept names are exactly saves #5..#24 (1 s apart)
        val kept = (5..24).map { java.time.format.DateTimeFormatter
            .ofPattern("yyyyMMdd-HHmmss.SSS'Z'").withZone(java.time.ZoneOffset.UTC)
            .format(java.time.Instant.ofEpochMilli(base + it * 1_000L)) }
        assertEquals(kept, names.map { it.substringAfter("wake-").take(20) })
        assertTrue(names[0].contains("jahoda"))
        // every file is a full WAV (same PCM length every time)
        assertTrue(files.all { it.length() == 44L + pcm.size * 2L })
    }

    @Test
    fun `clip recording is OFF by default and round-trips when set`() {
        val s = AppSettings(KeyValueStore.MapStore())
        assertFalse("must not store audio without the owner opting in", s.wakeSaveClips)
        s.wakeSaveClips = true
        assertTrue(s.wakeSaveClips)
        s.wakeSaveClips = false
        assertFalse(s.wakeSaveClips)
    }

    // ── A7g: the fire rides the summary → accepted/rejected clip tags ──

    @Test
    fun `a fire inside the window rides the summary for the clip tag`() {
        val w = window()
        w.arm()
        w.chunk(mapOf("jahoda" to 0.10f, "nicole" to 0.01f))
        assertNull("unfired window: nothing to tag", w.close()!!.firePersona)

        w.arm()
        w.noteFire("jahoda", 0.83f)
        val s = w.close()!!
        assertEquals("jahoda", s.firePersona)
        assertEquals(0.83f, s.fireScore, 0f)

        // cancel and re-arm forget the fire: the next window is a new event
        w.arm()
        w.noteFire("jahoda", 0.83f)
        w.cancel()
        w.arm()
        assertNull(w.close()!!.firePersona)
    }

    @Test
    fun `tagged clip names keep the timestamp prefix first`() {
        val s = WakeSummary(
            500L, 1, listOf(WakeSummary.Entry("jahoda", 0.40f, 0.52f)), "jahoda", 0.40f,
        )
        val name = WakeClipStore.nameFor(1_764_508_243_421L, s, "rejected")
        assertTrue(name, name.contains("_jahoda=0.4t0.52_rejected.wav"))
        assertTrue(name, name.startsWith("wake-20251130-131043.421Z_"))
        // no tag (unfired windows, A7e behaviour): exactly the old name
        assertEquals(
            "wake-20251130-131043.421Z_jahoda=0.4t0.52.wav",
            WakeClipStore.nameFor(1_764_508_243_421L, s, null),
        )
    }
}
