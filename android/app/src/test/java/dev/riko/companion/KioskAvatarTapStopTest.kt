package dev.riko.companion

import android.content.Context
import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import android.widget.TextView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.audio.WavEncoder
import dev.riko.companion.core.AppSettings
import dev.riko.companion.hub.HubClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowMediaPlayer
import org.robolectric.shadows.util.DataSource
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * TL1 (owner: "she repeats and I have NO way to stop her"): a tap on the
 * avatar pane while a clip plays cuts the playback and the bubble and is
 * consumed — it never starts a turn. With nothing playing the tap keeps its
 * old route (docs/ANDROID.md "Round TL1"). These launch the real
 * KioskActivity against a scripted hub; the clip plays through the app's own
 * MediaPlayer (the pane is not LIVE here), so ShadowMediaPlayer proves the
 * cut. The page-clip path's stop seam (`/done "stopped"`) is covered by
 * KioskVoiceRoutingTest's server and ViewerServerTest.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class KioskAvatarTapStopTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private val main get() = shadowOf(Looper.getMainLooper())

    private class FakeHub : Dispatcher() {
        val chats = AtomicInteger()
        override fun dispatch(request: RecordedRequest): MockResponse {
            val path = request.path ?: "/"
            val body = when {
                path.startsWith("/api/health") -> """{"ok":true}"""
                path.contains("/register") -> """{"heartbeat_seconds":30}"""
                path.contains("/heartbeat") -> "{}"
                path.startsWith("/api/chat") -> {
                    chats.incrementAndGet()
                    """{"reply":"ok","speech":"ok","persona":"riko","state_version":1}"""
                }
                path.startsWith("/api/state") ->
                    """{"version":1,"active":{"id":"","name":""},"personas":[]}"""
                path.startsWith("/api/personas") -> "[]"
                path == "/api/clients" -> """{"clients":[]}"""
                path.contains("/requests") -> { Thread.sleep(40); """{"requests":[]}""" }
                path.startsWith("/api/events") -> {
                    Thread.sleep(40); """{"events":[],"last":0}"""
                }
                else -> "{}"
            }
            return MockResponse()
                .setHeader("Content-Type", "application/json").setBody(body)
        }
    }

    private lateinit var server: MockWebServer
    private lateinit var hub: FakeHub

    @Before
    fun setUp() {
        KioskSession.clearTimerTurnMemory()
        ProcessOnce.greeted = false
        server = MockWebServer().also { s -> hub = FakeHub(); s.dispatcher = hub }
        server.start()
        Riko.settings.hubUrl = server.url("/").toString()
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        Riko.settings.speechBubble = true
        Riko.player.stop(notify = false)
    }

    @After
    fun tearDown() {
        Riko.player.stop(notify = false)
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        server.shutdown()
    }

    private fun bubbleOf(a: KioskActivity): TextView = a.findViewById(R.id.bubble)

    private fun pump(ms: Long) = main.idleFor(ms, TimeUnit.MILLISECONDS)

    private fun awaitUntil(ms: Long = 10_000, cond: () -> Boolean): Boolean {
        val deadline = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < deadline) {
            pump(30); Thread.sleep(20)
            if (cond()) return true
        }
        return cond()
    }

    /** Stage a cached clip for the MediaPlayer fallback and arm its shadow. */
    private fun stagedClip(tag: String): Pair<String, java.io.File> {
        val url = "http://hub/api/messages/$tag/audio"
        val wav = WavEncoder.encode(ByteArray(64_000) { (it % 5).toByte() })
        Riko.player.store(url, wav)
        val file = Riko.player.cached(url)!!
        val info = ShadowMediaPlayer.MediaInfo(5_000, 0)
        info.scheduleEventAtOffset(5_000) { _, s -> s.invokeCompletionListener() }
        ShadowMediaPlayer.addMediaInfo(DataSource.toDataSource(file.absolutePath), info)
        return url to file
    }

    private fun tapView(a: KioskActivity, v: View) {
        val loc = IntArray(2)
        v.getLocationInWindow(loc)
        val x = (loc[0] + v.width / 2).toFloat()
        val y = (loc[1] + v.height / 2).toFloat()
        val down = SystemClock.uptimeMillis()
        a.dispatchTouchEvent(
            MotionEvent.obtain(down, down, MotionEvent.ACTION_DOWN, x, y, 0),
        )
        a.dispatchTouchEvent(
            MotionEvent.obtain(down, down + 60, MotionEvent.ACTION_UP, x, y, 0),
        )
    }

    @Test
    fun `tapping the avatar while she speaks stops the clip and the bubble and starts no turn`() {
        val (url, _) = stagedClip("tl1a")
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { a ->
                pump(300)
                a.onBubble("The flight boards in twenty minutes")
                assertEquals(View.VISIBLE, bubbleOf(a).visibility)

                a.session.playAudio(HubClient("") { "" }, url, text = "board")
                assertTrue("she never started speaking", awaitUntil { a.session.isSpeaking() })

                tapView(a, a.findViewById(R.id.avatarPane))

                assertTrue("the clip must be cut", awaitUntil(ms = 2_000) { !a.session.isSpeaking() })
                assertEquals("the bubble goes with it, at once",
                    View.INVISIBLE, bubbleOf(a).visibility)
                pump(500)
                assertEquals("the tap must not open a chat turn", 0, hub.chats.get())
                pump(300)
                assertFalse("stopped stays stopped", a.session.isSpeaking())
            }
        }
    }

    @Test
    fun `tapping the avatar while idle keeps the old behaviour and starts no turn`() {
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { a ->
                pump(300)
                assertFalse(a.session.isSpeaking())
                a.onBubble("Just sitting here")
                assertEquals(View.VISIBLE, bubbleOf(a).visibility)

                tapView(a, a.findViewById(R.id.avatarPane))
                pump(200)

                assertEquals("nothing to stop: the bubble line stays on its own timer",
                    View.VISIBLE, bubbleOf(a).visibility)
                assertEquals("an idle tap starts no turn", 0, hub.chats.get())
                assertFalse(a.session.isSpeaking())
            }
        }
    }

    @Test
    fun `a tap away from the avatar does not cut the clip`() {
        val (url, _) = stagedClip("tl1b")
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { a ->
                pump(300)
                a.session.playAudio(HubClient("") { "" }, url, text = "board")
                assertTrue(awaitUntil { a.session.isSpeaking() })

                // far corner of the content column (right edge of the screen)
                val down = SystemClock.uptimeMillis()
                a.dispatchTouchEvent(
                    MotionEvent.obtain(down, down, MotionEvent.ACTION_DOWN, 940f, 240f, 0),
                )
                pump(100)
                assertTrue("a tap OFF her column must not stop her", a.session.isSpeaking())
                a.session.stopSpeaking() // tidy
            }
        }
    }
}
