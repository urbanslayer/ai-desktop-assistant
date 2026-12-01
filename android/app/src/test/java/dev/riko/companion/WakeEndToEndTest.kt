package dev.riko.companion

import android.content.Context
import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.avatar.AvatarPane
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.Diag
import dev.riko.companion.core.DiagLog
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.io.File
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit

/**
 * A7d/A7g session leg of the wake chain (owner: "she wouldn't respond on the
 * wake word setting", PTT gave no sign of life, then PC video fired her
 * twice): a "wake" clip whose transcript NAMES the fired persona must reach
 * ASR and chat without the name required again in the sent text; a "wake"
 * fire whose transcript does not name her is video speech — dropped silently
 * with a reject line and a `rejected` verdict for the clip store (A7g); the
 * post-"yes?" "wake_follow" clip stays name-free (the wake that opened it
 * was verified). Plus the A7d feedback chips and the diag log lines.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class WakeEndToEndTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private val main get() = shadowOf(Looper.getMainLooper())

    private lateinit var server: MockWebServer
    private val chatBodies = ConcurrentLinkedQueue<String>()
    private val asrHits = java.util.concurrent.atomic.AtomicInteger()
    private val stateHits = java.util.concurrent.atomic.AtomicInteger()
    @Volatile var asrText = "what time is it"
    private lateinit var logDir: File

    private class Ui : KioskSession.Ui {
        val chips = mutableListOf<String>()
        val busy = mutableListOf<Boolean>()
        val yes = mutableListOf<Unit>()
        val personas = mutableListOf<Pair<String, String>>()
        val verdicts = java.util.Collections.synchronizedList(mutableListOf<Pair<String, Boolean>>())
        var pane: AvatarPane? = null

        override fun onBubble(text: String) {}
        override fun onBubbleVoiceStart() {}
        override fun onBubbleVoiceEnd() {}
        override fun onBubbleTakenByPage() {}
        override fun onChip(text: String) { chips += text }
        override fun onPersona(name: String, personaId: String) { personas += name to personaId }
        override fun onConnection(state: String) {}
        override fun onBusy(busy: Boolean) { this.busy += busy }
        override fun onYesPrompt() { yes += Unit }
        override fun onWakeVerdict(personaId: String, accepted: Boolean) {
            verdicts += personaId to accepted
        }
        override fun avatarPane(): AvatarPane? = pane
    }

    private inner class ScriptedPane : AvatarPane(
        ctx,
        AvatarPane.Views(
            android.widget.FrameLayout(ctx), android.widget.FrameLayout(ctx),
            android.widget.TextView(ctx), android.widget.ImageView(ctx),
            android.widget.FrameLayout(ctx),
        ),
        object : AvatarPane.Bridge {
            override fun hubConfigured() = false
            override fun hub() = dev.riko.companion.hub.HubClient("") { "" }
            override fun onBodyChanged(actions: List<String>, expressions: List<String>) {}
            override fun onSayFromPage(text: String) {}
        },
    ) {
        val statuses = mutableListOf<String>()
        override fun pushStatus(stateName: String) { statuses += stateName }
    }

    @Before
    fun setUp() {
        // the REAL rolling diag log, into the test workspace
        logDir = File.createTempFile("diag", "").let { it.delete(); it.mkdirs(); it }
        Diag.log = DiagLog(logDir)
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                val path = req.path ?: ""
                return when {
                    path.endsWith("/audio/transcriptions") -> {
                        asrHits.incrementAndGet()
                        MockResponse().setResponseCode(200).setBody(
                            """{"text":"$asrText","language":"en","segments":[]}""",
                        )
                    }
                    path.startsWith("/api/chat") && path != "/api/chat/prewarm" -> {
                        chatBodies += req.body.readUtf8()
                        MockResponse().setResponseCode(200).setBody(
                            org.json.JSONObject()
                                .put("reply", "It is late, senpai.")
                                .put("speech", "It is late, senpai.")
                                .put("persona", "jahoda")
                                .put("switched", false)
                                .put("emotion", "calm")
                                .put("audio_url", JSONObject.NULL)
                                .put("state_version", 7)
                                .toString(),
                        )
                    }
                    path.startsWith("/api/health") ->
                        MockResponse().setResponseCode(200).setBody("""{"ok":true}""")
                    path.contains("/api/clients") ->
                        MockResponse().setResponseCode(200).setBody(
                            """{"client_id":"android-a7d","name":"A7dTest","kind":"android",""" +
                                """"tools":[],"heartbeat_seconds":30}""",
                        )
                    path.startsWith("/api/personas") ->
                        MockResponse().setResponseCode(200).setBody("""[{"id":"jahoda","name":"Jahoda",""" +
                            """"keywords":[],"greeting":"","voice_version":0,"avatar_version":0}]""")
                    path.startsWith("/api/state") -> {
                        stateHits.incrementAndGet()
                        MockResponse().setResponseCode(200).setBody(
                            org.json.JSONObject()
                                .put("version", 1)
                                .put("personas", org.json.JSONArray().put(
                                    org.json.JSONObject().put("id", "jahoda").put("name", "Jahoda"),
                                ))
                                .put("active", org.json.JSONObject()
                                    .put("id", "jahoda").put("name", "Jahoda")
                                    .put("keywords", org.json.JSONArray())
                                    .put("greeting", "").put("voice_version", 0)
                                    .put("avatar_version", 0))
                                .put("llm_model", JSONObject.NULL)
                                .toString(),
                        )
                    }
                    path.startsWith("/api/events") ->
                        MockResponse().setResponseCode(200).setBody("""{"events":[],"cursor":1}""")
                            .setBodyDelay(500, TimeUnit.MILLISECONDS)
                    else -> MockResponse().setResponseCode(404).setBody("{}")
                }
            }
        }
        server.start()
        val base = server.url("/").toString().trimEnd('/')
        Riko.settings.hubUrl = base
        Riko.settings.deviceName = "A7dTest"
        Riko.settings.asrUrl = "$base/v1"
        Riko.settings.listenMode = AppSettings.MODE_WAKE_WORD
        Riko.settings.wakeSensitivity = 0f
        Riko.settings.vocabulary = ""
    }

    @After
    fun tearDown() {
        Diag.log = null
        runCatching { server.shutdown() }
    }

    private fun startSession(ui: KioskSession.Ui): KioskSession {
        val s = KioskSession(ctx, ui)
        s.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        return s
    }

    /** 1.2 s of loud-ish PCM16 so nothing filters it as silence. */
    private fun pcm(): ByteArray {
        val n = 16_000 * 12 / 10
        val bb = java.nio.ByteBuffer.allocate(n * 2).order(java.nio.ByteOrder.LITTLE_ENDIAN)
        var i = 0
        while (i < n) {
            bb.putShort((Math.sin(i * 0.05) * 12000).toInt().toShort())
            i++
        }
        return bb.array()
    }

    private fun awaitUntil(what: String, cond: () -> Boolean) {
        val end = System.currentTimeMillis() + 20_000
        while (!cond() && System.currentTimeMillis() < end) {
            main.idle()
            Thread.sleep(25)
        }
        assertTrue("timeout waiting: $what", cond())
    }

    private fun awaitUntil2(what: () -> String, cond: () -> Boolean) {
        val end = System.currentTimeMillis() + 20_000
        while (!cond() && System.currentTimeMillis() < end) {
            main.idle()
            Thread.sleep(25)
        }
        assertTrue("timeout waiting: ${what()}", cond())
    }

    private fun awaitLog(logFile: File, needle: String) {
        val end = System.currentTimeMillis() + 20_000
        while (!logFile.exists() || !logFile.readText().contains(needle)) {
            if (System.currentTimeMillis() > end) {
                assertTrue("no '$needle' in diag log:\n${if (logFile.exists()) logFile.readText() else "<missing>"}", false)
            }
            main.idle()
            Thread.sleep(25)
        }
    }

    @Test
    fun `name-verified wake clip reaches asr and chat without the name in the text`() {
        val ui = Ui()
        asrText = "hey jahoda what time is it"   // real wake: names her (A7g)
        val pane = ScriptedPane().also { ui.pane = it }
        val session = startSession(ui)
        try {
            // persona names must be loaded: the second-stage check and
            // stripVocative both need them (connectOnce -> refreshState)
            awaitUntil("state refresh (hits=${stateHits.get()})") { stateHits.get() > 0 }
            Thread.sleep(300)
            session.onWakeAddressed("jahoda", 0.83f)   // the head fired (mode wake_word)
            session.wakeActive = true
            session.submitClip(pcm(), source = "wake", voicedSeconds = 1.2, meanProb = 0.9)
            awaitUntil("chat POST (chips=${ui.chips})") { chatBodies.isNotEmpty() }
            main.idle()
            val sent = org.json.JSONObject(chatBodies.first()).getString("text")
            assertEquals("what time is it", sent)          // the stripped request
            assertTrue(
                "name must NOT be required after a wake word: '$sent'",
                !sent.lowercase().contains("jahoda"),
            )
            assertEquals(1, asrHits.get())
            assertTrue("thinking chip expected: ${ui.chips}", ui.chips.contains("thinking…"))
            // A7d feedback: the PAGE sees the thinking state while the turn
            // runs and idle once it is over.
            assertTrue("thinking page state expected: ${pane.statuses}",
                pane.statuses.contains("thinking"))
            assertTrue(
                "busy must end (greeting/prewarm may interleave extra trues): ${ui.busy}",
                ui.busy.isNotEmpty() && ui.busy.last() == false,
            )
            // A7d diag log: the whole chain is reconstructable from disk
            val logFile = File(logDir, "riko-events.log")
            awaitLog(logFile, "[chat] end")
            val text = logFile.readText()
            assertTrue("asr line missing:\n$text", Regex("""\[asr] start bytes=\d+ source=wake""").containsMatchIn(text))
            assertTrue("asr end missing:\n$text", Regex("""\[asr] end ok ms=\d+ chars=\d+""").containsMatchIn(text))
            assertTrue("chat line missing:\n$text", Regex("""\[chat] start chars=\d+""").containsMatchIn(text))
            assertTrue("chat end missing:\n$text", Regex("""\[chat] end ok ms=\d+""").containsMatchIn(text))
            assertTrue("wake-accept line must carry the name proof:\n$text",
                Regex("""\[wake] turn accepted chars=\d+ name verified""").containsMatchIn(text))
            assertEquals("verdict must reach the clip store: ${ui.verdicts}",
                listOf("jahoda" to true), ui.verdicts)
            assertTrue("no transcript text may hit the log:\\n$text",
                !text.contains("what time is it") && !text.contains("senpai"))
        } finally {
            session.stop()
        }
    }

    @Test
    fun `unheard wake follow-up answers with a chip instead of silence`() {
        val ui = Ui()
        asrText = "Hey Jahoda"      // only the phrase came back: unheard request
        val session = startSession(ui)
        try {
            // persona names must be loaded: stripVocative needs them to see
            // that "Hey Jahoda" is ONLY the phrase (connectOnce -> refreshState)
            awaitUntil("state refresh (hits=${stateHits.get()})") { stateHits.get() > 0 }
            Thread.sleep(300)   // refreshState parses after the response lands
            session.wakeActive = true
            session.submitClip(pcm(), source = "wake_follow", voicedSeconds = 1.2, meanProb = 0.9)
            awaitUntil2({ "chips=${ui.chips} chats=${chatBodies} busy=${ui.busy}" }) {
                ui.chips.any { it.contains("didn't catch") }
            }
            assertTrue("no chat for an unheard follow-up", chatBodies.isEmpty())
        } finally {
            session.stop()
        }
    }

    @Test
    fun `hub failure reaches a chip and frees busy`() {
        val ui = Ui()
        val session = startSession(ui)
        try {
            server.shutdown()        // hard network error mid-test
            session.wakeActive = true
            session.submitClip(pcm(), source = "wake", voicedSeconds = 1.2, meanProb = 0.9)
            awaitUntil("error chip (chips=${ui.chips})") {
                ui.chips.isNotEmpty() && ui.busy.lastOrNull() == false
            }
            main.idle()
            assertTrue("chip expected on failure: ${ui.chips}", ui.chips.isNotEmpty())
            assertEquals(listOf(true, false), ui.busy)
            val logFile = File(logDir, "riko-events.log")
            awaitUntil("failed asr line in the diag log") {
                logFile.readText().contains("[asr] end fail")
            }
            val text = logFile.readText()
            assertTrue("failed asr must log:\n$text",
                Regex("""\[asr] end fail ms=\d+""").containsMatchIn(text))
        } finally {
            session.stop()
        }
    }

    // ── A7g: ASR-verified wake — video speech behind a fire dies silently ──

    @Test
    fun `video speech behind a wake fire is dropped silently and verdicted rejected`() {
        val ui = Ui()
        // synthetic video talk: fires the head, names nobody
        asrText = "so anyway the whole episode was about property taxes"
        val session = startSession(ui)
        try {
            awaitUntil("state refresh (hits=${stateHits.get()})") { stateHits.get() > 0 }
            Thread.sleep(300)
            session.onWakeAddressed("jahoda", 0.74f)   // the head fired on room audio
            session.wakeActive = true
            session.submitClip(pcm(), source = "wake", voicedSeconds = 1.4, meanProb = 0.9)
            val logFile = File(logDir, "riko-events.log")
            awaitUntil("reject line in the diag log") {
                logFile.exists() && logFile.readText()
                    .contains("[wake] rejected: name not in transcript")
            }
            Thread.sleep(250)
            main.idle()
            assertTrue("video speech must not start a chat: $chatBodies", chatBodies.isEmpty())
            assertTrue("no yes? for a rejected fire: ${ui.yes.size}", ui.yes.isEmpty())
            assertTrue("no unheard chip either: ${ui.chips}",
                ui.chips.none { it.contains("didn't catch") })
            assertTrue("ears must be released: ${ui.busy}",
                ui.busy.isNotEmpty() && ui.busy.last() == false)
            val text = logFile.readText()
            assertTrue("reject line must carry chars + fire score:\n$text",
                Regex("""\[wake] rejected: name not in transcript \(chars=\d+, score=0\.74\)""")
                    .containsMatchIn(text))
            assertEquals("rejected verdict for the clip store: ${ui.verdicts}",
                listOf("jahoda" to false), ui.verdicts)
            assertTrue("the video transcript may not hit the log:\n$text",
                !text.contains("property taxes"))
        } finally {
            session.stop()
        }
    }

    @Test
    fun `phrase-only wake passes the name check and opens the yes window`() {
        val ui = Ui()
        asrText = "Hey Jahoda."   // phrase only — the classic bare wake
        val session = startSession(ui)
        try {
            awaitUntil("state refresh (hits=${stateHits.get()})") { stateHits.get() > 0 }
            Thread.sleep(300)
            session.onWakeAddressed("jahoda", 0.83f)
            session.wakeActive = true
            session.submitClip(pcm(), source = "wake", voicedSeconds = 0.9, meanProb = 0.9)
            awaitUntil2({ "yes=${ui.yes.size} chips=${ui.chips}" }) { ui.yes.isNotEmpty() }
            assertTrue("a bare wake must not chat", chatBodies.isEmpty())
            assertEquals("accepted verdict before the yes?: ${ui.verdicts}",
                listOf("jahoda" to true), ui.verdicts)
        } finally {
            session.stop()
        }
    }
}
