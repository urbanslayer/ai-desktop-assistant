package dev.riko.companion

import android.content.Context
import android.view.View
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.avatar.AvatarPane
import dev.riko.companion.core.AppSettings
import dev.riko.companion.hub.HubClient
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * UX1 (owner report: her reply appeared TWICE — once in the strip bubble,
 * once in the avatar page's bubble): ONE reply bubble at a time. While the
 * pane is LIVE the page's bubble is the only text and the native strip
 * stands down; the strip remains the fallback for pane off / loading /
 * portrait; Settings > Avatar > "Speech bubble" OFF silences the reply text
 * in BOTH (voice only). Chips and the wake prompt are not reply text.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class BubbleRoutingTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private fun bubbleOf(a: KioskActivity): TextView = a.findViewById(R.id.bubble)

    private fun chipOf(a: KioskActivity): TextView = a.findViewById(R.id.chip)

    private fun pane(state: AvatarPane.State): AvatarPane {
        val views = AvatarPane.Views(
            FrameLayout(ctx), FrameLayout(ctx), TextView(ctx), ImageView(ctx), FrameLayout(ctx),
        )
        val p = AvatarPane(ctx, views, object : AvatarPane.Bridge {
            override fun hubConfigured() = false
            override fun hub(): HubClient = HubClient("") { "" }
            override fun onBodyChanged(actions: List<String>, expressions: List<String>) {}
            override fun onSayFromPage(text: String) {}
        })
        p.attachForTest(state)
        return p
    }

    private fun withKiosk(speechBubble: Boolean = true, block: (KioskActivity) -> Unit) {
        Riko.settings.hubUrl = "" // offline: no hub traffic
        Riko.settings.speechBubble = speechBubble
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                shadowOf(android.os.Looper.getMainLooper()).idle()
                // the strip starts laid-out-visible; the kiosk hides it via
                // the same handoff the page takeover uses
                activity.onBubbleTakenByPage()
                block(activity)
            }
        }
    }

    @Test
    fun `live pane owns the reply text — the strip bubble stands down`() {
        withKiosk { a ->
            a.avatarView = pane(AvatarPane.State.LIVE)
            a.onBubble("Hello senpai")
            assertEquals("the page bubbles this line, not the strip",
                View.INVISIBLE, bubbleOf(a).visibility)
        }
    }

    @Test
    fun `pane off, loading and portrait keep the native strip fallback`() {
        withKiosk { a ->
            a.avatarView = null // pane off
            a.onBubble("one")
            assertEquals(View.VISIBLE, bubbleOf(a).visibility)
            a.avatarView = pane(AvatarPane.State.LOADING)
            a.onBubble("two")
            assertEquals("still loading: the strip is the only text",
                View.VISIBLE, bubbleOf(a).visibility)
            a.avatarView = pane(AvatarPane.State.PORTRAIT)
            a.onBubble("three")
            assertEquals("name fallback: page never went live",
                View.VISIBLE, bubbleOf(a).visibility)
        }
    }

    @Test
    fun `speech bubble off silences reply text in both bubbles`() {
        withKiosk(speechBubble = false) { a ->
            a.avatarView = null
            a.onBubble("voice only")
            assertEquals("strip stays hidden with the switch off",
                View.INVISIBLE, bubbleOf(a).visibility)
            a.avatarView = pane(AvatarPane.State.LIVE)
            a.onBubble("voice only")
            assertEquals(View.INVISIBLE, bubbleOf(a).visibility)
        }
    }

    @Test
    fun `chips and the wake prompt survive the switch and the page takeover`() {
        withKiosk(speechBubble = false) { a ->
            a.avatarView = pane(AvatarPane.State.LIVE)
            a.onChip("Listening…")
            assertEquals("Listening…", chipOf(a).text.toString())
            a.onChip("Heard nothing")
            assertEquals("Heard nothing", chipOf(a).text.toString())
            a.onYesPrompt()
            assertEquals("\"yes?\" is a prompt, not reply text",
                View.VISIBLE, bubbleOf(a).visibility)
        }
    }

    @Test
    fun `page takeover retires a strip bubble shown while loading`() {
        withKiosk { a ->
            val p = pane(AvatarPane.State.LOADING)
            a.avatarView = p
            a.onBubble("shown while she loads")
            assertEquals(View.VISIBLE, bubbleOf(a).visibility)
            // the pane reaches LIVE and the session hands the line to the page
            p.attachForTest(AvatarPane.State.LIVE)
            a.onBubbleTakenByPage()
            assertEquals("only the page's bubble remains",
                View.INVISIBLE, bubbleOf(a).visibility)
        }
    }

    @Test
    fun `persona switch still clears the strip bubble`() {
        withKiosk { a ->
            a.onBubble("old persona line")
            assertEquals(View.VISIBLE, bubbleOf(a).visibility)
            a.onPersona("Jahoda", "jahoda")
            assertEquals(View.INVISIBLE, bubbleOf(a).visibility)
        }
    }
}
