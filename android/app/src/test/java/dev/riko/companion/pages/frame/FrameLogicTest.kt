package dev.riko.companion.pages.frame


import dev.riko.companion.core.FrameSettings
import dev.riko.companion.core.KeyValueStore
import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A4 pure-logic tests for the ported photo frame (no Android): scaling
 * (ported verbatim from PhotoFrame's ScaleChooserTest), decode sampling math
 * (A4 memory rule), EXIF tag mapping, shuffle-without-repeats, night window
 * incl. past-midnight wrap, disk-cache eviction at the size cap, SMB URL
 * building, and FrameSettings clamping/normalisation.
 */
class FrameLogicTest {

    // ── ScaleChooser (ported from PhotoFrame's ScaleChooserTest) ──

    @Test
    fun `fit off never fits regardless of mismatched-only`() {
        assertFalse(ScaleChooser.shouldFit(false, false, 4000, 3000, 800, 1280))
        assertFalse(ScaleChooser.shouldFit(false, true, 3000, 4000, 800, 1280))
        assertFalse(ScaleChooser.shouldFit(false, true, 0, 0, 0, 0))
    }

    @Test
    fun `fit on without mismatched-only always fits`() {
        assertTrue(ScaleChooser.shouldFit(true, false, 4000, 3000, 800, 1280))
        assertTrue(ScaleChooser.shouldFit(true, false, 3000, 4000, 800, 1280))
        assertTrue(ScaleChooser.shouldFit(true, false, 1000, 1000, 800, 1280))
    }

    @Test
    fun `portrait screen - landscape photo is shrunk`() {
        assertTrue(ScaleChooser.shouldFit(true, true, 4000, 3000, 800, 1280))
    }

    @Test
    fun `portrait screen - portrait photo fills screen`() {
        assertFalse(ScaleChooser.shouldFit(true, true, 3000, 4000, 800, 1280))
    }

    @Test
    fun `portrait screen - square photo is shrunk`() {
        assertTrue(ScaleChooser.shouldFit(true, true, 1000, 1000, 800, 1280))
    }

    @Test
    fun `landscape screen - portrait photo is shrunk`() {
        assertTrue(ScaleChooser.shouldFit(true, true, 3000, 4000, 1280, 800))
    }

    @Test
    fun `landscape screen - landscape photo fills screen`() {
        assertFalse(ScaleChooser.shouldFit(true, true, 4000, 3000, 1280, 800))
    }

    @Test
    fun `zero dimensions fall back to fitting`() {
        assertTrue(ScaleChooser.shouldFit(true, true, 0, 0, 800, 1280))
        assertTrue(ScaleChooser.shouldFit(true, true, 3000, 4000, 0, 0))
        assertTrue(ScaleChooser.shouldFit(true, true, -1, 4000, 800, 1280))
    }

    // ── decode sampling math (A4 memory rule: never decode full size) ──

    @Test
    fun `4000x3000 into the 960x480 Show samples by 4`() {
        // 4000/4=1000 >= 960 and 3000/4=750 >= 480, /8 would undershoot.
        // 1000x750 RGB_565 = 1.5 MB, vs 48 MB for an unsampled ARGB_8888.
        assertEquals(4, BitmapDecoder.sampleSize(4000, 3000, 960, 480))
    }

    @Test
    fun `portrait 3000x4000 into 960x480 samples by 2`() {
        // 3000/2=1500 >= 960, 4000/2=2000 >= 480; /4 → 750 < 960.
        assertEquals(2, BitmapDecoder.sampleSize(3000, 4000, 960, 480))
    }

    @Test
    fun `small photo is not upsampled`() {
        assertEquals(1, BitmapDecoder.sampleSize(640, 480, 960, 480))
        assertEquals(1, BitmapDecoder.sampleSize(960, 480, 960, 480))
    }

    @Test
    fun `zero target does not sample`() {
        assertEquals(1, BitmapDecoder.sampleSize(4000, 3000, 0, 0))
    }

    @Test
    fun `huge panorama still samples by powers of two`() {
        // 16000x3000: width alone would allow /8, but BOTH dimensions must
        // stay >= the target: height caps it at /4 (3000/4=750 >= 480).
        assertEquals(4, BitmapDecoder.sampleSize(16000, 3000, 960, 480))
    }

    // ── EXIF orientation tag → degrees ──────────────────────────

    @Test
    fun `exif orientation maps to clockwise degrees`() {
        // androidx ExifInterface constants (inlined at compile time):
        // 1 = normal, 3 = 180, 6 = 90 CW, 8 = 270 CW.
        assertEquals(0, BitmapDecoder.orientationDegreesFromTag(1))
        assertEquals(180, BitmapDecoder.orientationDegreesFromTag(3))
        assertEquals(90, BitmapDecoder.orientationDegreesFromTag(6))
        assertEquals(270, BitmapDecoder.orientationDegreesFromTag(8))
        // unknown / missing / undefined values → no rotation, never a crash
        assertEquals(0, BitmapDecoder.orientationDegreesFromTag(0))
        assertEquals(0, BitmapDecoder.orientationDegreesFromTag(-5))
        assertEquals(0, BitmapDecoder.orientationDegreesFromTag(99))
    }

    // ── playlist: shuffle without repeats until exhausted ───────

    @Test
    fun `shuffle shows every photo once before repeating`() {
        val refs = (1..13).map { PhotoRef("id$it", "p$it.jpg", 1L, 1L) }
        val playlist = FramePlaylist(refs, shuffle = true)
        repeat(3) {
            val cycle = List(refs.size) { playlist.next()!! }
            assertEquals(
                "a full cycle must contain every photo exactly once",
                refs.toSet(),
                cycle.toSet(),
            )
            assertEquals(refs.size, cycle.distinct().size)
        }
    }

    @Test
    fun `no shuffle walks name order case-insensitively`() {
        val refs = listOf(
            PhotoRef("3", "beta.jpg", 1L, 1L),
            PhotoRef("1", "Alpha.jpg", 1L, 1L),
            PhotoRef("2", "gamma.jpg", 1L, 1L),
        )
        val playlist = FramePlaylist(refs, shuffle = false)
        assertEquals(
            listOf("Alpha.jpg", "beta.jpg", "gamma.jpg"),
            List(3) { playlist.next()!!.name },
        )
    }

    @Test
    fun `empty playlist yields null and no crash`() {
        val playlist = FramePlaylist(emptyList(), shuffle = true)
        assertTrue(playlist.isEmpty())
        assertNull(playlist.next())
    }

    // ── night window, incl. wrap past midnight ──────────────────

    @Test
    fun `night window inside range`() {
        assertTrue(NightWindow.inWindow(true, 23, 7, 23))
        assertTrue(NightWindow.inWindow(true, 23, 7, 0))
        assertTrue(NightWindow.inWindow(true, 23, 7, 6))
        assertFalse(NightWindow.inWindow(true, 23, 7, 7))
        assertFalse(NightWindow.inWindow(true, 23, 7, 12))
        assertFalse(NightWindow.inWindow(true, 23, 7, 22))
    }

    @Test
    fun `night window inside day range`() {
        assertTrue(NightWindow.inWindow(true, 9, 17, 9))
        assertTrue(NightWindow.inWindow(true, 9, 17, 16))
        assertFalse(NightWindow.inWindow(true, 9, 17, 17))
        assertFalse(NightWindow.inWindow(true, 9, 17, 3))
    }

    @Test
    fun `night disabled never blanks and equal hours blank never`() {
        assertFalse(NightWindow.inWindow(false, 23, 7, 2))
        assertFalse(NightWindow.inWindow(true, 7, 7, 7))
    }

    // ── disk cache eviction at the size cap ─────────────────────

    @Test
    fun `disk cache evicts oldest first past the cap`() {
        val dir = File(System.getProperty("java.io.tmpdir"), "rikocache-${System.nanoTime()}")
        try {
            val cache = DiskCache(dir, maxBytes = 100)
            val a = PhotoRef("a", "a.jpg", 40L, 1000L)
            Thread.sleep(20)
            val b = PhotoRef("b", "b.jpg", 40L, 2000L)
            Thread.sleep(20)
            cache.write(cache.keyFor(a), ByteArray(40))
            cache.write(cache.keyFor(b), ByteArray(40))
            assertNotNullBytes(cache.read(cache.keyFor(a)))
            assertNotNullBytes(cache.read(cache.keyFor(b)))

            // A third 40-byte file pushes over 100 → oldest file goes first.
            Thread.sleep(20)
            val c = PhotoRef("c", "c.jpg", 40L, 3000L)
            cache.write(cache.keyFor(c), ByteArray(40))
            val total = dir.listFiles()!!.filter { !it.name.endsWith(".tmp") }.sumOf { it.length() }
            assertTrue("cache must stay at/below cap, was $total", total <= 100)
            assertNotNullBytes(cache.read(cache.keyFor(c)))
        } finally {
            dir.deleteRecursively()
        }
    }

    @Test
    fun `disk cache key changes when the photo changes`() {
        val dir = File(System.getProperty("java.io.tmpdir"), "rikocache-${System.nanoTime()}")
        try {
            val cache = DiskCache(dir)
            val v1 = PhotoRef("x", "x.jpg", 10L, 1000L)
            val v2 = PhotoRef("x", "x.jpg", 11L, 1000L) // same id, new size
            assertNotEquals(cache.keyFor(v1), cache.keyFor(v2))
        } finally {
            dir.deleteRecursively()
        }
    }

    // ── SMB url building + image extension filter ───────────────

    @Test
    fun `smb root url normalises slashes and always ends in one`() {
        assertEquals("smb://nas/Photos/", SmbConnection.rootUrl("nas", "Photos", ""))
        assertEquals("smb://nas/Photos/a/b/", SmbConnection.rootUrl("nas/", "Photos", "/a/b"))
        assertEquals("smb://10.0.0.5/", SmbConnection.rootUrl("10.0.0.5", "", "ignored"))
    }

    @Test
    fun `image extension filter matches PhotoFrame`() {
        assertTrue(looksLikeImage("IMG_1.JPG"))
        assertTrue(looksLikeImage("pic.jpeg"))
        assertTrue(looksLikeImage("pic.webp"))
        assertTrue(looksLikeImage("pic.heic"))
        assertFalse(looksLikeImage("notes.txt"))
        assertFalse(looksLikeImage("archive"))
        assertFalse(looksLikeImage("movie.mp4"))
    }

    @Test
    fun `max depth is the ported cap`() {
        assertEquals(8, FRAME_MAX_DEPTH)
    }

    // ── FrameSettings: clamping + normalisation (same semantics as Prefs) ──

    @Test
    fun `settings clamp interval refresh and hours`() {
        val f = FrameSettings(KeyValueStore.MapStore())
        assertEquals(FrameSettings.DEFAULT_INTERVAL_SECONDS, f.intervalSeconds)
        f.intervalSeconds = 1
        assertEquals(FrameSettings.MIN_INTERVAL_SECONDS, f.intervalSeconds)
        f.intervalSeconds = 999_999
        assertEquals(86_400, f.intervalSeconds)
        f.refreshMinutes = 0
        assertEquals(1, f.refreshMinutes)
        f.nightStartHour = 99
        assertEquals(23, f.nightStartHour)
        f.nightEndHour = -4
        assertEquals(0, f.nightEndHour)
    }

    @Test
    fun `settings reject unknown source types back to none`() {
        val f = FrameSettings(KeyValueStore.MapStore())
        assertEquals(FrameSettings.SOURCE_NONE, f.sourceType)
        f.sourceType = FrameSettings.SOURCE_SMB
        assertEquals(FrameSettings.SOURCE_SMB, f.sourceType)
        f.sourceType = "ftp"
        assertEquals(FrameSettings.SOURCE_NONE, f.sourceType)
    }

    @Test
    fun `smb host normalises typed forms`() {
        val f = FrameSettings(KeyValueStore.MapStore())
        f.smbHost = "smb://NAS\\"
        assertEquals("NAS", f.smbHost)
        f.smbPath = "/family/2024/"
        assertEquals("family/2024", f.smbPath)
    }

    @Test
    fun `nc url trims trailing slash`() {
        val f = FrameSettings(KeyValueStore.MapStore())
        f.ncUrl = " https://cloud.example.com/s/TOKEN/ "
        assertEquals("https://cloud.example.com/s/TOKEN", f.ncUrl)
    }

    private fun assertNotNullBytes(b: ByteArray?) {
        assertTrue("expected cached bytes", b != null && b.isNotEmpty())
    }
}
