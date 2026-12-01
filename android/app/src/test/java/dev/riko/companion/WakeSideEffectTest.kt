package dev.riko.companion

import android.content.Context
import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.Diag
import dev.riko.companion.core.DiagLog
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
import java.io.File
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * MEM1 (owner incident 2026-12-01 12:55Z: a TV fire for `nicole` while Jahoda
 * was active switched persona BEFORE the A7g transcript check — avatar reload
 * + controller rebuild + prewarm, and the low-memory killer took the top app).
 * Rules under test: a wake fire has ZERO side effects until the ASR transcript
 * verifies the fired persona's name; a REJECTED fire ends as a log line (no
 * switch, no chip, no bubble, follow-up window intact); a VERIFIED fire to
 * another persona switches AFTER the check and before the chat request.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class WakeSideEffectTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private val main get() = shadowOf(Looper.getMainLooper())

    private lateinit var server: MockWebServer
    private val requests = ConcurrentLinkedQueue<String>()
    private val chatBodies = ConcurrentLinkedQueue<String>()
    private val activeHits = AtomicInteger()
    private val stateHits = AtomicInteger()
    @Volatile var asrText = "just some television chatter"
    @Volatile var activeId = "jahoda"

    private class Ui : KioskSession.Ui {
        val chips = mutableListOf<String>()
        val personas = mutableListOf<Pair<String, String>>()
        val verdicts = java.util.Collections.synchronizedList(mutableListOf<Pair<String, Boolean>>())
        override fun onBubble(text: String) {}
        override fun onBubbleVoiceStart() {}
        override fun onBubbleVoiceEnd() {}
        override fun onBubbleTakenByPage() {}
        override fun onChip(text: String) { chips += text }
        override fun onPersona(name: String, personaId: String) { personas += name to personaId }
        override fun onConnection(state: String) {}
        override fun onBusy(busy: Boolean) {}
        override fun onWakeVerdict(personaId: String, accepted: Boolean) {
            verdicts += personaId to accepted
        }
    }

    private fun stateBody() = org.json.JSONObject()
        .put("version", if (activeId == "jahoda") 1 else 2)
        .put(
            "personas",
            org.json.JSONArray()
                .put(org.json.JSONObject().put("id", "jahoda").put("name", "Jahoda"))
                .put(org.json.JSONObject().put("id", "nicole").put("name", "Nicole")),
        )
        .put(
            "active", org.json.JSONObject()
                .put("id", activeId).put("name", if (activeId == "jahoda") "Jahoda" else "Nicole")
                .put("keywords", org.json.JSONArray())
                .put("greeting", "").put("voice_version", 0).put("avatar_version", 0),
        )
        .put("llm_model", org.json.JSONObject.NULL)
        .toString()

    @Before
    fun setUp() {
        val logDir = File.createTempFile("diag", "").let { it.delete(); it.mkdirs(); it }
        Diag.log = DiagLog(logDir)
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                val path = req.path ?: ""
                val sig = "${req.method} ${path.substringBefore('?')}"
                requests += sig
                return when {
                    path.endsWith("/audio/transcriptions") ->
                        MockResponse().setResponseCode(200).setBody(
                            """{"text":"$asrText","language":"en","segments":[]}""",
                        )
                    path.startsWith("/api/chat") && path != "/api/chat/prewarm" -> {
                        chatBodies += req.body.readUtf8()
                        MockResponse().setResponseCode(200).setBody(
                            org.json.JSONObject()
                                .put("reply", "Sure, senpai.").put("speech", "Sure, senpai.")
                                .put("persona", activeId).put("switched", false)
                                .put("emotion", "calm")
                                .put("audio_url", org.json.JSONObject.NULL)
                                .put("state_version", 7).toString(),
                        )
                    }
                    path.startsWith("/api/health") ->
                        MockResponse().setResponseCode(200).setBody("""{"ok":true}""")
                    path.startsWith("/api/clients") ->
                        MockResponse().setResponseCode(200).setBody(
                            """{"client_id":"android-mem1","name":"Mem1","kind":"android",""" +
                                """"tools":[],"heartbeat_seconds":30}""",
                        )
                    path.startsWith("/api/active") -> {
                        activeHits.incrementAndGet()
                        val body = org.json.JSONObject(req.body.readUtf8())
                        activeId = body.optString("persona", activeId)
                        MockResponse().setResponseCode(200).setBody(stateBody())
                    }
                    path.startsWith("/api/personas") ->
                        MockResponse().setResponseCode(200).setBody(
                            """[{"id":"jahoda","name":"Jahoda","keywords":[],"greeting":"",""" +
                                """"voice_version":0,"avatar_version":0},{"id":"nicole","name":"Nicole",""" +
                                """"keywords":[],"greeting":"","voice_version":0,"avatar_version":0}]""",
                        )
                    path.startsWith("/api/state") -> {
                        stateHits.incrementAndGet()
                        MockResponse().setResponseCode(200).setBody(stateBody())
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
        Riko.settings.deviceName = "Mem1Test"
        Riko.settings.asrUrl = "$base/v1"
        Riko.settings.listenMode = AppSettings.MODE_WAKE_WORD
        Riko.settings.nameGateAnyPersona = true
        Riko.settings.vocabulary = ""
        activeId = "jahoda"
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

    @Test
    fun `fire of another persona has no side effect before the transcript verdict`() {
        val ui = Ui()
        val session = startSession(ui)
        try {
            awaitUntil("state refresh") { stateHits.get() > 0 }
            awaitUntil("persona push") { ui.personas.isNotEmpty() }
            main.idle()
            Thread.sleep(150) // flush any remaining startup posts
            // Baseline = what the normal startup refresh pushed. The rule is
            // that the FIRE adds nothing on top of this.
            val personaBaseline = ui.personas.toList()
            val chipBaseline = ui.chips.toList()
            // The incident replay: the nicole head fires (TV speech) while
            // Jahoda is active. Nothing may happen until ASR verdicts.
            session.onWakeAddressed("nicole", 0.54f)
            main.idle()
            Thread.sleep(400)
            main.idle()
            assertEquals("a fire must not call POST /api/active", 0, activeHits.get())
            assertEquals("a fire must not change the persona UI", personaBaseline, ui.personas)
            assertEquals("a fire must not show chips", chipBaseline, ui.chips)
            assertTrue(
                "a fire must not write hub state",
                requests.none { it.startsWith("POST /api/active") },
            )
        } finally {
            session.stop()
        }
    }

    @Test
    fun `rejected wake fire ends as a verdict only - no switch chip or chat`() {
        val ui = Ui()
        asrText = "and then the season finale aired on monday"   // TV chatter, no name
        val session = startSession(ui)
        try {
            awaitUntil("state refresh") { stateHits.get() > 0 }
            awaitUntil("persona push") { ui.personas.isNotEmpty() }
            main.idle()
            Thread.sleep(150)
            val personaBaseline = ui.personas.toList()
            val chipBaseline = ui.chips.toList()
            session.onWakeAddressed("nicole", 0.54f)
            session.submitClip(pcm(), "wake", 2.0, 0.6)
            awaitUntil("rejected verdict") {
                ui.verdicts.any { it == "nicole" to false }
            }
            Thread.sleep(400)
            main.idle()
            assertEquals("rejected fire must not switch persona", 0, activeHits.get())
            assertEquals("rejected fire must not reach chat", emptyList<Any>(), chatBodies.toList())
            assertEquals(
                "rejected fire must not change the persona UI",
                personaBaseline, ui.personas,
            )
            assertEquals("rejected fire must not show chips", chipBaseline, ui.chips)
        } finally {
            session.stop()
        }
    }

    @Test
    fun `verified fire to another persona switches after the name check`() {
        val ui = Ui()
        asrText = "hey nicole what time is it"   // the fired head's name is there
        val session = startSession(ui)
        try {
            awaitUntil("state refresh") { stateHits.get() > 0 }
            Thread.sleep(300)
            session.onWakeAddressed("nicole", 0.60f)
            session.submitClip(pcm(), "wake", 2.0, 0.6)
            awaitUntil("chat sent") { chatBodies.isNotEmpty() }
            awaitUntil("persona reflected") { ui.personas.lastOrNull()?.second == "nicole" }
            assertEquals("verified fire must switch exactly once", 1, activeHits.get())
            // ordering: the switch is the side effect of ACCEPTANCE, after
            // ASR answered and before the chat request went out
            val list = requests.toList()
            val asr = list.indexOfFirst { it.contains("transcriptions") }
            val act = list.indexOf("POST /api/active")
            val chat = list.indexOfFirst { it == "POST /api/chat" }
            assertTrue("asr first, got $list", asr in 0 until act)
            assertTrue("switch before chat, got $list", act in 0 until chat)
            assertTrue("accepted verdict", ui.verdicts.contains("nicole" to true))
            assertTrue(
                "the stripped request reaches the hub",
                chatBodies.peek()!!.contains("what time is it"),
            )
        } finally {
            session.stop()
        }
    }

    @Test
    fun `verified fire for the active persona never switches`() {
        val ui = Ui()
        asrText = "hey jahoda what time is it"
        val session = startSession(ui)
        try {
            awaitUntil("state refresh") { stateHits.get() > 0 }
            Thread.sleep(300)
            session.onWakeAddressed("jahoda", 0.81f)
            session.submitClip(pcm(), "wake", 2.0, 0.6)
            awaitUntil("chat sent") { chatBodies.isNotEmpty() }
            awaitUntil("accepted verdict") { ui.verdicts.any { it == "jahoda" to true } }
            Thread.sleep(300)
            assertEquals("no switch for the active persona", 0, activeHits.get())
            assertTrue(ui.verdicts.contains("jahoda" to true))
        } finally {
            session.stop()
        }
    }

    @Test
    fun `rejected fire leaves an open follow-up window open`() {
        val ui = Ui()
        asrText = "hey jahoda what time is it"
        val session = startSession(ui)
        try {
            awaitUntil("state refresh") { stateHits.get() > 0 }
            Thread.sleep(300)
            // one accepted turn: the follow-up window is now open
            session.onWakeAddressed("jahoda", 0.81f)
            session.submitClip(pcm(), "wake", 2.0, 0.6)
            awaitUntil("chat sent") { chatBodies.isNotEmpty() }
            assertTrue("accepted turn opens the follow-up window", session.followUpOpen())
            // the TV fires the OTHER head; the verdict rejects it — the
            // window (a promise to the owner) must survive (A7f rule: only
            // a real persona SWITCH closes it)
            asrText = "more television chatter here"
            session.onWakeAddressed("nicole", 0.54f)
            session.submitClip(pcm(), "wake", 2.0, 0.6)
            awaitUntil("rejected verdict") { ui.verdicts.contains("nicole" to false) }
            Thread.sleep(300)
            assertEquals("rejected fire must not touch the hub active persona", 0, activeHits.get())
            assertTrue("rejected fire must keep the follow-up window", session.followUpOpen())
        } finally {
            session.stop()
        }
    }
}
