package dev.riko.companion

import android.content.Context
import android.media.MediaPlayer
import android.os.Looper
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.audio.WavEncoder
import dev.riko.companion.avatar.AvatarPane
import dev.riko.companion.avatar.ViewerServer
import dev.riko.companion.core.AppSettings
import dev.riko.companion.hub.HubClient
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowMediaPlayer
import org.robolectric.shadows.util.DataSource
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

/**
 * A3 lip-sync wiring (docs/ANDROID.md "Avatar pane"): while the pane is LIVE
 * her clips go THROUGH the page (viewer.play: /next carries the clip + the
 * say event, the page plays it, POSTs /done); the app's own MediaPlayer is
 * used exactly when the pane is off / not LIVE. Real ViewerServer socket,
 * real WAV bytes — the page client is scripted here instead of a WebView.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class KioskVoiceRoutingTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private val main get() = shadowOf(Looper.getMainLooper())

    private class FakeUi(private val pane: AvatarPane?) : KioskSession.Ui {
        val calls = mutableListOf<String>()
        val endLatch = CountDownLatch(1)

        @Volatile var busy: Boolean? = null
        override fun onBubble(text: String) { calls += "bubble:$text" }
        override fun onBubbleVoiceStart() { calls += "voiceStart" }
        override fun onBubbleVoiceEnd() {
            calls += "voiceEnd"; endLatch.countDown()
        }

        override fun onChip(text: String) {}
        override fun onPersona(name: String, personaId: String) {}
        override fun onConnection(state: String) {}
        override fun onBusy(busy: Boolean) { this.busy = busy }
        override fun onBubbleTakenByPage() { calls += "handoff" } // UX1
        override fun avatarPane(): AvatarPane? = pane
    }

    /** Scripted page: polls /next?r=1 (keeps the voice gate fresh), fetches
     *  the clip when one arrives, then reports /done with the given reason. */
    private inner class FakePage(val server: ViewerServer) {
        val stop = AtomicBoolean(false)
        val gotAudio = CountDownLatch(1)
        @Volatile var sayText = ""
        @Volatile var sayEmotion = ""
        @Volatile var sayShowText: Boolean? = null   // UX1: speech-bubble switch
        @Volatile var saySeconds: Double? = null     // UX1: text-only = 0
        @Volatile var audioBytes: ByteArray? = null
        @Volatile var donePosted = false
        @Volatile var error: Throwable? = null
        var reason = "ended"

        fun start(): Thread = thread(name = "FakePage") {
          try {
            while (!stop.get()) {
              try {
                try {
                    // hand-parsed: keep the fake page free of org.json
                    val answer = get("/next?r=1&t=${server.token}").decodeToString()
                    // Robolectric's org.json escapes '/' as \/ in JSON
                    // output (AOSP's does not) — unescape before fetching.
                    val clip = Regex("\"audio\":\"([^\"]+)\"").find(answer)
                        ?.groupValues?.get(1)?.replace("\\/", "/")
                    // a real page acts on say events whenever they arrive —
                    // they ride the clip response or land a poll earlier
                    // (pushEvent and playClip are two lock acquisitions).
                    Regex("\"type\":\"say\"[^}]*").find(answer)?.value?.let { ev ->
                        sayText = Regex("\"text\":\"([^\"]*)\"").find(ev)?.groupValues?.get(1) ?: ""
                        sayEmotion = Regex("\"emotion\":\"([^\"]*)\"").find(ev)?.groupValues?.get(1) ?: ""
                        sayShowText = Regex("\"show_text\":(true|false)").find(ev)?.groupValues?.get(1)?.toBoolean()
                        saySeconds = Regex("\"seconds\":([0-9.]+)").find(ev)?.groupValues?.get(1)?.toDouble()
                    }
                    if (clip != null) {
                        audioBytes = get("/$clip&t=${server.token}")
                        postRaw("/done?t=${server.token}",
                            "{\"reason\":\"$reason\",\"clip\":\"$clip\"}")
                        donePosted = true
                        gotAudio.countDown()
                    }
                } catch (e: Exception) {
                    if (!stop.get()) throw e
                }
                Thread.sleep(100)
              } catch (inner: Throwable) { error = inner }
            }
          } catch (t: Throwable) {
            error = t
          }
        }

        // Raw-socket HTTP/1.0: Robolectric shadows HttpURLConnection, but
        // java.net.Socket stays real — the seam is a real socket server.
        private fun http(method: String, path: String, body: String? = null): ByteArray {
            java.net.Socket("127.0.0.1", server.port).use { s ->
                val out = s.getOutputStream()
                val head = StringBuilder("$method $path HTTP/1.0\r\n")
                if (body != null) {
                    head.append("Content-Type: application/json\r\n")
                        .append("Content-Length: ${body.toByteArray().size}\r\n")
                }
                head.append("Connection: close\r\n\r\n")
                out.write(head.toString().toByteArray())
                if (body != null) out.write(body.toByteArray())
                out.flush()
                val input = s.getInputStream()
                val status = readLine(input)
                val code = status.split(" ").getOrNull(1)?.toIntOrNull() ?: -1
                check(code == 200) { "$method $path -> $code" }
                while (readLine(input).isNotEmpty()) { /* headers */ }
                return input.readBytes()
            }
        }

        private fun readLine(input: java.io.InputStream): String {
            val sb = StringBuilder()
            while (true) {
                val b = input.read()
                check(b >= 0) { "closed mid-line on $methodSeen" }
                if (b == '\n'.code) break
                if (b != '\r'.code) sb.append(b.toChar())
            }
            return sb.toString()
        }

        @Volatile private var methodSeen = "?"

        private fun get(path: String): ByteArray {
            methodSeen = "GET $path"
            return http("GET", path)
        }

        private fun postRaw(path: String, body: String) {
            methodSeen = "POST $path"
            http("POST", path, body)
        }
    }

    private var session: KioskSession? = null
    private var pane: AvatarPane? = null
    private var server: ViewerServer? = null
    private var page: FakePage? = null

    @After
    fun tearDown() {
        page?.stop?.set(true)
        session?.stop()
        session = null
        pane?.release()
        pane = null
        server?.stop()
        server = null
        page = null
    }

    /** Pump the main looper until the latch fires (or time runs out). */
    private fun pumpFor(latch: CountDownLatch, ms: Long): Boolean {
        val deadline = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < deadline) {
            main.idleFor(50, TimeUnit.MILLISECONDS)
            if (latch.count == 0L) return true
        }
        return latch.count == 0L
    }

    private fun testPane(startServer: Boolean): AvatarPane {
        val views = AvatarPane.Views(
            FrameLayout(ctx), FrameLayout(ctx), TextView(ctx), ImageView(ctx), FrameLayout(ctx),
        )
        val p = AvatarPane(ctx, views, object : AvatarPane.Bridge {
            override fun hubConfigured() = true
            override fun hub(): HubClient = HubClient("") { "" }
            override fun onBodyChanged(actions: List<String>, expressions: List<String>) {}
            override fun onSayFromPage(text: String) {}
        })
        p.setPersona("jahoda", "1", "Jahoda")
        if (startServer) {
            val s = ViewerServer(p).also { it.start() }
            server = s
            p.attachForTest(AvatarPane.State.LIVE, s)
        } else {
            p.attachForTest(AvatarPane.State.PORTRAIT)
        }
        pane = p
        return p
    }

    private fun startSession(ui: KioskSession.Ui): KioskSession {
        val s = KioskSession(ctx, ui)
        s.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        session = s
        return s
    }

    @Test
    fun `live pane gets the clip and the MediaPlayer stays silent`() {
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        val p = testPane(startServer = true)
        val s = server!!
        val fake = FakePage(s).also { page = it }
        val created = AtomicInteger()
        ShadowMediaPlayer.setCreateListener { _, _ -> created.incrementAndGet() }
        val ui = FakeUi(p)
        val session = startSession(ui)
        val wav = WavEncoder.encode(ByteArray(32_000) { (it % 7).toByte() })
        val url = "http://hub/api/reply/audio?v=1"
        Riko.player.store(url, wav) // cached: playAudio needs no hub traffic

        fake.start()
        assertTrue("voice gate did not open err=${fake.error}", waitGate(s))
        session.playAudio(HubClient("") { "" }, url, text = "Hello senpai", emotion = "happy")

        assertTrue("page never fetched the clip err=${fake.error}",
            fake.gotAudio.await(15, TimeUnit.SECONDS))
        assertTrue("voice end not reported", pumpFor(ui.endLatch, 15_000))
        // the clip reached the page, byte for byte:
        assertNotNull(fake.audioBytes)
        assertEquals("clip bytes through the page", wav.toList(), fake.audioBytes!!.toList())
        // the say event rode along with the clip (viewer.play contract):
        assertEquals("Hello senpai", fake.sayText)
        assertEquals("happy", fake.sayEmotion)
        // the terminal /done ('ended') is what un-keyed the bubble/mic hold:
        assertTrue(fake.donePosted)
        assertEquals(false, ui.busy)
        assertTrue(ui.calls.contains("voiceStart"))
        assertTrue(ui.calls.contains("voiceEnd"))
        // and no MediaPlayer was created for a clip the page played:
        assertEquals("page played it, not MediaPlayer", 0, created.get())
    }

    @Test
    fun `pane not live means MediaPlayer and the page gets no clip`() {
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        // exactly what KioskActivity.avatarPane() yields when state != LIVE:
        val ui = FakeUi(null)
        val session = startSession(ui)
        val wav = WavEncoder.encode(ByteArray(32_000) { (it % 5).toByte() })
        val url = "http://hub/api/reply/audio?v=2"
        Riko.player.store(url, wav)
        val created = AtomicInteger()
        ShadowMediaPlayer.setCreateListener { _, _ -> created.incrementAndGet() }
        // Shadow MediaPlayer needs a registered MediaInfo for this exact file:
        val cached = Riko.player.cached(url)!!
        val info = ShadowMediaPlayer.MediaInfo(200, 0)
        info.scheduleEventAtOffset(200) { _, s -> s.invokeCompletionListener() }
        ShadowMediaPlayer.addMediaInfo(DataSource.toDataSource(cached.absolutePath), info)

        session.playAudio(HubClient("") { "" }, url, text = "offline line")
        assertTrue(pumpFor(ui.endLatch, 15_000)) // MediaPlayer end -> voiceEnd
        assertEquals("MediaPlayer must speak when the pane is off/not live",
            1, created.get())
    }

    @Test
    fun `activity exposes the pane only while it is LIVE`() {
        Riko.settings.hubUrl = "" // first launch: pane shows the name panel
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { a ->
                main.idleFor(100, TimeUnit.MILLISECONDS)
                val p = a.avatarView
                assertNotNull("the kiosk always builds its pane", p)
                assertEquals(AvatarPane.State.NAME, p!!.state)
                assertNull(a.avatarPane())
                p.attachForTest(AvatarPane.State.LOADING)
                assertNotNull("a starting pane still gets clips (gate wait)", a.avatarPane())
                p.attachForTest(AvatarPane.State.LIVE)
                assertEquals(p, a.avatarPane())
                p.attachForTest(AvatarPane.State.PORTRAIT)
                assertNull("portrait fallback must use MediaPlayer", a.avatarPane())
                p.attachForTest(AvatarPane.State.LIVE)
                p.onSideChanged(AppSettings.AVATAR_OFF)
                assertNull("side=off must use MediaPlayer", a.avatarPane())
            }
        }
    }

    // ── UX1: one bubble only — page routing, switch OFF, handoff ────────

    @Test
    fun `text-only line with a live page goes to the page bubble`() {
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        Riko.settings.speechBubble = true
        val p = testPane(startServer = true)
        val s = server!!
        val fake = FakePage(s).also { page = it }
        val ui = FakeUi(p)
        val session = startSession(ui)
        fake.start()
        assertTrue("voice gate did not open err=${fake.error}", waitGate(s))

        session.playAudio(HubClient("") { "" }, null, text = "Plain words only")

        val deadline = System.currentTimeMillis() + 10_000
        while (System.currentTimeMillis() < deadline && fake.sayText.isEmpty()) {
            main.idleFor(50, TimeUnit.MILLISECONDS)
            Thread.sleep(50)
        }
        assertEquals("the page's own bubble gets the text-only line",
            "Plain words only", fake.sayText)
        assertEquals("seconds=0: the page applies the text-only hide rule",
            0.0, fake.saySeconds)
        assertEquals("the strip must not bubble this line",
            emptyList<String>(), ui.calls.filter { it.startsWith("bubble:") })
    }

    @Test
    fun `speech bubble off sends the clip with show_text false`() {
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        Riko.settings.speechBubble = false
        val p = testPane(startServer = true)
        val s = server!!
        val fake = FakePage(s).also { page = it }
        val ui = FakeUi(p)
        val session = startSession(ui)
        val wav = WavEncoder.encode(ByteArray(32_000) { (it % 7).toByte() })
        val url = "http://hub/api/reply/audio?v=2"
        Riko.player.store(url, wav)

        fake.start()
        assertTrue("voice gate did not open err=${fake.error}", waitGate(s))
        session.playAudio(HubClient("") { "" }, url, text = "Voice only", emotion = "happy")
        assertTrue("page never fetched the clip err=${fake.error}",
            fake.gotAudio.await(15, TimeUnit.SECONDS))
        assertTrue("voice end not reported", pumpFor(ui.endLatch, 15_000))

        assertEquals("voice still rides along with the line", "Voice only", fake.sayText)
        assertEquals("switch OFF: the page shows no bubble for it",
            false, fake.sayShowText)
        assertTrue("the strip retires too (one bubble policy)",
            ui.calls.contains("handoff"))
    }

    @Test
    fun `speech bubble on sends the clip with show_text true`() {
        Riko.settings.hubUrl = ""
        Riko.settings.avatarSide = AppSettings.AVATAR_LEFT
        Riko.settings.speechBubble = true
        val p = testPane(startServer = true)
        val s = server!!
        val fake = FakePage(s).also { page = it }
        val ui = FakeUi(p)
        val session = startSession(ui)
        val wav = WavEncoder.encode(ByteArray(32_000) { (it % 7).toByte() })
        val url = "http://hub/api/reply/audio?v=3"
        Riko.player.store(url, wav)

        fake.start()
        assertTrue("voice gate did not open err=${fake.error}", waitGate(s))
        session.playAudio(HubClient("") { "" }, url, text = "One bubble please")
        assertTrue("page never fetched the clip err=${fake.error}",
            fake.gotAudio.await(15, TimeUnit.SECONDS))
        assertTrue("voice end not reported", pumpFor(ui.endLatch, 15_000))
        assertEquals("the page bubble owns the line", true, fake.sayShowText)
        assertTrue(ui.calls.contains("handoff"))
    }

    private fun waitGate(s: ViewerServer): Boolean {
        val deadline = System.currentTimeMillis() + 10_000
        while (System.currentTimeMillis() < deadline) {
            if (s.pageVoiceReady()) return true
            Thread.sleep(100)
        }
        return false
    }
}
