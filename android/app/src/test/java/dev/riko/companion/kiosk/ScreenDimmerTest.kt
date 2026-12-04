package dev.riko.companion.kiosk

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * DIM1 contract (docs/ANDROID.md "Round DIM1") on the pure state machine
 * with a fake clock: dims exactly at the threshold and never before; music
 * has no effect (there is no music API at all — documented by reflection);
 * every wake reason undims AND restarts the timer; Off disables and undims;
 * a settings change while dimmed applies live; the night blank wins and the
 * dimmer state re-applies when the blank ends.
 */
class ScreenDimmerTest {

    private var now = 1_000_000L
    private val d = ScreenDimmer { now }

    private fun advance(ms: Long) { now += ms }

    /** Pump ticks second by second over [ms] and return the last change seen. */
    private fun pump(ms: Long): ScreenDimmer.Change? {
        var last: ScreenDimmer.Change? = null
        var left = ms
        while (left >= 1_000L) {
            advance(1_000L)
            d.tick()?.let { last = it }
            left -= 1_000L
        }
        return last
    }

    private fun dim() {
        assertNotNull("dims after the full idle window", pump(d.afterMs))
        assertTrue(d.dimmed)
    }

    @Test
    fun `dims exactly at the threshold and never before`() {
        val after = d.afterMs
        var elapsed = 0L
        while (elapsed < after - 1) {
            val step = minOf(500L, after - 1 - elapsed)
            advance(step)
            elapsed += step
            assertNull("must not dim before the threshold (idle ${elapsed}ms)", d.tick())
            assertFalse(d.dimmed)
            assertNull(d.brightness())
        }
        // the first tick at/after the threshold dims, with the idle time reported
        advance(1L)
        val ch = d.tick()
        assertTrue("dims exactly at the threshold", ch is ScreenDimmer.Change.DimOn)
        assertEquals(after, (ch as ScreenDimmer.Change.DimOn).idleMs)
        assertEquals(0.03f, d.brightness()!!, 0f)
        // a second tick while already dimmed changes nothing
        advance(60_000L)
        assertNull(d.tick())
    }

    @Test
    fun `music playing has no effect - there is no music api on the dimmer`() {
        // Contract: playing music (in-app Sendspin, MediaWatch, Spotify) never
        // resets or pauses the timer. The dimmer has NO music/playing input at
        // all, so no playback callback can touch it. Documented mechanically:
        val names = (
            d.javaClass.declaredMethods.map { it.name } +
                d.javaClass.declaredFields.map { it.name }
            ).joinToString(" ") { it.lowercase() }
        for (banned in listOf("music", "play", "audio", "media", "player", "sendspin")) {
            assertFalse("no $banned input exists on ScreenDimmer: $names", names.contains(banned))
        }
        // And the timer runs to the end on its own: nothing resets it here.
        dim()
    }

    @Test
    fun `each wake reason undims and restarts the timer`() {
        for (reason in ScreenDimmer.WakeReason.values()) {
            dim()
            val ch = d.activity(reason)
            assertTrue("$reason undims: $ch", ch is ScreenDimmer.Change.Undim)
            assertEquals(reason.label, (ch as ScreenDimmer.Change.Undim).reason)
            assertNull(d.brightness())
            // the timer counts from the wake, not from the old activity
            assertNull(pump(d.afterMs - 1_000L))
            assertFalse(d.dimmed)
            advance(1_000L)
            assertNotNull("$reason did not restart the timer", d.tick())
            assertEquals(0.03f, d.brightness()!!, 0f)
            // leave the state clean for the next reason
            d.activity(reason)
        }
    }

    @Test
    fun `returning to the front undims and counts from the return`() {
        dim()
        val ch = d.resume()
        assertTrue(ch is ScreenDimmer.Change.Undim)
        assertEquals("resume", (ch as ScreenDimmer.Change.Undim).reason)
        assertNull(d.brightness())
        assertNull(pump(d.afterMs - 1_000L))
        advance(1_000L)
        assertNotNull(d.tick())
    }

    @Test
    fun `Off disables and undims`() {
        dim()
        val ch = d.configure(0L, 3)
        assertTrue("Off undims at once: $ch", ch is ScreenDimmer.Change.Undim)
        assertEquals("setting", (ch as ScreenDimmer.Change.Undim).reason)
        assertNull(d.brightness())
        assertFalse(d.dimmed)
        advance(10 * 60_000L)
        assertNull("Off never dims again", d.tick())
        assertNull(d.brightness())
        // turning it back on re-arms the timer from the last activity
        d.configure(5 * 60_000L, 3)
        assertNotNull(pump(5 * 60_000L))
    }

    @Test
    fun `changing the brightness while dimmed applies live`() {
        dim()
        val ch = d.configure(d.afterMs, 10)
        assertEquals(ScreenDimmer.Change.Reapply, ch)
        assertEquals(0.10f, d.brightness()!!, 0f)
        assertTrue(d.dimmed)
        // clamped to the contract range 1..30 %
        d.configure(d.afterMs, 0)
        assertEquals(0.01f, d.brightness()!!, 0f)
        d.configure(d.afterMs, 99)
        assertEquals(0.30f, d.brightness()!!, 0f)
    }

    @Test
    fun `changing afterMs while dimmed keeps the dim state`() {
        dim()
        assertNull(d.configure(15 * 60_000L, 3))
        assertTrue(d.dimmed)
        assertEquals(0.03f, d.brightness()!!, 0f)
    }

    @Test
    fun `night blank wins and the dimmer state re-applies after the blank ends`() {
        dim()
        assertNull(d.setNightBlank(true)) // no undim: the blank just covers it
        assertEquals(0f, d.brightness()!!, 0f)
        assertTrue("dim state survives the blank", d.dimmed)
        // more idle time during the blank changes the visible output not at all
        advance(60_000L)
        assertNull(d.tick())
        assertEquals(0f, d.brightness()!!, 0f)
        // ending the blank over a still-dimmed screen re-applies the dim level
        val ch = d.setNightBlank(false)
        assertEquals(ScreenDimmer.Change.Reapply, ch)
        assertEquals(0.03f, d.brightness()!!, 0f)
        // blank while undimmed: on = 0, off = back to system, no re-apply change
        d.activity(ScreenDimmer.WakeReason.TOUCH)
        d.setNightBlank(true)
        assertEquals(0f, d.brightness()!!, 0f)
        assertNull(d.setNightBlank(false))
        assertNull(d.brightness())
        // a blanked screen that crosses the threshold still records dim on,
        // but the visible brightness stays 0 until the blank ends
        d.setNightBlank(true)
        assertNotNull(pump(d.afterMs))
        assertEquals(0f, d.brightness()!!, 0f)
        d.setNightBlank(false)
        assertEquals(0.03f, d.brightness()!!, 0f)
    }

    @Test
    fun `blank on while undimmed never blocks the timer`() {
        d.setNightBlank(true)
        assertNotNull("the timer runs during a blank too", pump(d.afterMs))
        assertEquals("blank still wins", 0f, d.brightness()!!, 0f)
        d.setNightBlank(false)
        assertEquals("dim state applies the moment the blank ends", 0.03f, d.brightness()!!, 0f)
    }
}
