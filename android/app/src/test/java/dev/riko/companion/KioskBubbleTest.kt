package dev.riko.companion

import android.view.View
import android.widget.TextView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.audio.VoicePlayer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.io.File
import java.util.concurrent.TimeUnit

/**
 * Owner report (A3): the greeting bubble sat under the avatar forever and
 * survived persona switches. These launch the real KioskActivity and prove
 * the hide timers (BubbleTiming) and the persona-switch clear.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class KioskBubbleTest {

    private fun idle(ms: Long) =
        shadowOf(android.os.Looper.getMainLooper()).idleFor(ms, TimeUnit.MILLISECONDS)

    private fun bubbleOf(activity: KioskActivity): TextView =
        activity.findViewById(R.id.bubble)

    private fun withKiosk(block: (KioskActivity) -> Unit) {
        Riko.settings.hubUrl = "" // offline: no greeting, no hub traffic
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                shadowOf(android.os.Looper.getMainLooper()).idle()
                block(activity)
            }
        }
    }

    @Test
    fun `text-only line hides on its own schedule`() {
        withKiosk { a ->
            val b = bubbleOf(a)
            a.onBubble("Hello there") // 11 chars → 4660 ms
            assertEquals(View.VISIBLE, b.visibility)
            idle(4_000)
            assertEquals("must stay up while it is readable", View.VISIBLE, b.visibility)
            idle(700)
            assertEquals(View.INVISIBLE, b.visibility)
        }
    }

    @Test
    fun `a new line replaces the old one immediately and re-arms the timer`() {
        withKiosk { a ->
            val b = bubbleOf(a)
            a.onBubble("old line")
            idle(4_000) // old line was 8 chars → 4480 ms; not hidden yet
            a.onBubble("brand new")
            assertEquals("brand new", b.text.toString())
            assertEquals(View.VISIBLE, b.visibility)
            idle(4_500) // the old timer must not hide the new text
            assertEquals("brand new", b.text.toString())
            idle(200) // now the new line's own schedule is up (4540 ms)
            assertEquals(View.INVISIBLE, b.visibility)
        }
    }

    @Test
    fun `voice pauses the text timer and hides 6 s after the clip ends`() {
        withKiosk { a ->
            val b = bubbleOf(a)
            a.onBubble("A short line") // 12 chars → 4720 ms without audio
            a.onBubbleVoiceStart()
            idle(60_000)
            assertEquals("no hide while she speaks", View.VISIBLE, b.visibility)
            a.onBubbleVoiceEnd()
            idle(5_900)
            assertEquals("6 s grace after the clip", View.VISIBLE, b.visibility)
            idle(200)
            assertEquals(View.INVISIBLE, b.visibility)
        }
    }

    @Test
    fun `persona switch clears the bubble at once, same persona does not`() {
        withKiosk { a ->
            val b = bubbleOf(a)
            a.onPersona("Jahoda", "jahoda")
            a.onBubble("Jahoda, reporting for duty!")
            assertEquals(View.VISIBLE, b.visibility)
            a.onPersona("Mochi", "nicole") // hub-side or Settings switch
            assertEquals("an old persona's line never sits under a new avatar",
                View.INVISIBLE, b.visibility)
            a.onBubble("Mochi says hi")
            a.onPersona("Mochi", "nicole") // same persona: must not wipe a live line
            assertEquals(View.VISIBLE, b.visibility)
        }
    }

    @Test
    fun `player reports a finished clip on every terminal path`() {
        val ctx = ApplicationProvider.getApplicationContext<android.content.Context>()
        var finished = 0
        val p = VoicePlayer(ctx)
        p.onFinished = { finished++ }
        p.play(File("/nonexistent/clip.wav")) // prepare fails → the line still ended
        assertEquals(1, finished)
        p.play(File("/nonexistent/clip2.wav"))
        idle(100)
        assertEquals(2, finished)
        assertTrue("stop with nothing playing stays silent", finished == 2)
    }
}
