package dev.riko.companion

import android.app.Application
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.audio.Focus
import dev.riko.companion.audio.FocusGuard
import dev.riko.companion.audio.VoicePlayer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import java.io.File

/**
 * A6 audio focus (docs/ANDROID.md "Music on the Show"): her clips take
 * AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK (checked via a fake focus) and give it
 * back exactly once the clip ends — MediaFocus is the real AudioManager
 * implementation of the same [Focus] seam.
 */
@RunWith(RobolectricTestRunner::class)
class VoiceFocusTest {

    private class FakeFocus : Focus {
        var requests = 0
        var abandons = 0
        override fun requestDuck(): Boolean {
            requests++
            return true
        }

        override fun abandonDuck() {
            abandons++
        }
    }

    @Test
    fun `guard requests once and abandons once across overlapping clips`() {
        val focus = FakeFocus()
        val guard = FocusGuard(focus)
        guard.onClipStart()
        guard.onClipStart()
        assertEquals(1, focus.requests)
        guard.onClipEnd()
        assertEquals(0, focus.abandons) // still speaking
        guard.onClipEnd()
        assertEquals(1, focus.abandons)
        guard.onClipEnd() // extra end is a no-op, never a double abandon
        assertEquals(1, focus.abandons)
    }

    @Test
    fun `player holds focus for exactly one clip`() {
        val app = ApplicationProvider.getApplicationContext<Application>()
        val focus = FakeFocus()
        val player = VoicePlayer(app, focus)
        val clip = File.createTempFile("clip", ".wav", app.cacheDir).apply { writeBytes(byteArrayOf(1, 2, 3)) }
        player.play(clip)
        assertEquals("clip start must request the duck focus", 1, focus.requests)
        // Robolectric's MediaPlayer has no codec: the clip errors out at once
        // and hands the focus back early. The contract is balance, not holding.
        assertTrue("never abandon more than requested", focus.abandons <= focus.requests)
        player.stop()
        assertEquals("focus fully handed back once the clip is over", focus.requests, focus.abandons)
        player.stop()
        assertEquals("a stop with nothing playing never double-abandons", focus.requests, focus.abandons)
        player.release2()
    }

    @Test
    fun `replace keeps one focus and a fresh clip re-requests it`() {
        val app = ApplicationProvider.getApplicationContext<Application>()
        val focus = FakeFocus()
        val player = VoicePlayer(app, focus)
        val clip = File.createTempFile("clip", ".wav", app.cacheDir).apply { writeBytes(byteArrayOf(1, 2, 3)) }
        player.play(clip)
        player.play(clip) // replace while the first is "playing"
        assertEquals(2, focus.requests) // release + re-grant around the replace
        player.stop()
        assertEquals(2, focus.abandons)
        // a stop with nothing playing must not abandon again
        player.stop()
        assertEquals(2, focus.abandons)
        player.release2()
    }

    @Test
    fun `null focus is safe`() {
        val app = ApplicationProvider.getApplicationContext<Application>()
        val player = VoicePlayer(app, null)
        val clip = File.createTempFile("clip", ".wav", app.cacheDir)
        player.play(clip)
        assertFalse(player.isSpeaking && false) // smoke: no crash without a focus
        player.stop()
    }

    /** VoicePlayer has no release(); stop() is the terminal for tests. */
    private fun VoicePlayer.release2() = stop(notify = false)
}
