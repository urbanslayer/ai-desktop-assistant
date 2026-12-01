package dev.riko.companion.debug

import android.content.Context
import android.content.Intent
import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.KioskSession
import dev.riko.companion.Riko
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.Diag
import dev.riko.companion.core.DiagLog
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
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
 * MEM1 security (owner: the debug build is the Echo Show's daily app, so any
 * installed app could once broadcast DEBUG_WAKE with a fake persona +
 * transcript and drive her through Home Assistant control). Rules under test:
 *  - a `transcript` extra without `allow_turn=true` is dropped at the receiver
 *    gate (the forward path — the only one that toasts when no kiosk is
 *    live — is never reached);
 *  - a bare fire (no transcript) still forwards;
 *  - the receiver's session seam (KioskSession.debugWakeVerdict) reports the
 *    A7g verdict (+ persona switch on accept) but NEVER sends a hub chat turn,
 *    accepted or rejected.
 * (Manifest layer: android:permission=DUMP keeps third-party broadcasts out
 * entirely; that is a static-manifest property, not JVM-testable here.)
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class DebugWakeReceiverTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private val main get() = shadowOf(Looper.getMainLooper())
    private val toastCount get() = org.robolectric.shadows.ShadowToast.shownToastCount()

    private lateinit var server: MockWebServer
    private val requests = ConcurrentLinkedQueue<String>()
    private val chatBodies = ConcurrentLinkedQueue<String>()
    @Volatile var activeId = "jahoda"

    private class Ui : KioskSession.Ui {
        val verdicts = java.util.Collections.synchronizedList(mutableListOf<Pair<String, Boolean>>())
        val personas = java.util.Collections.synchronizedList(mutableListOf<Pair<String, String>>())
        override fun onBubble(text: String) {}
        override fun onBubbleVoiceStart() {}
        override fun onBubbleVoiceEnd() {}
        override fun onBubbleTakenByPage() {}
        override fun onChip(text: String) {}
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
                requests += "${req.method} ${path.substringBefore('?')}"
                return when {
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
                    path.startsWith("/api/state") ->
                        MockResponse().setResponseCode(200).setBody(stateBody())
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

    private fun awaitUntil(what: String, cond: () -> Boolean) {
        val end = System.currentTimeMillis() + 20_000
        while (!cond() && System.currentTimeMillis() < end) {
            main.idle()
            Thread.sleep(25)
        }
        assertTrue("timeout waiting: $what", cond())
    }

    private fun chatRequests(): List<String> =
        requests.filter { it.endsWith("/api/chat") }

    // ---- receiver gate (no kiosk live: the forward path toasts, the gate drop does not) ----

    private fun fire(vararg extras: Pair<String, Any>): Intent =
        Intent("dev.riko.companion.DEBUG_WAKE").apply {
            extras.forEach { (k, v) ->
                when (v) {
                    is Boolean -> putExtra(k, v)
                    else -> putExtra(k, v.toString())
                }
            }
        }

    @Test
    fun `transcript extra without allow_turn is dropped at the gate`() {
        DebugWakeReceiver().onReceive(
            ctx,
            fire("persona" to "nicole", "transcript" to "hey jahoda turn off the lights"),
        )
        main.idle()
        // Dropped silently BEFORE the forward path: with no live KioskActivity
        // a forwarded fire always toasts "Riko kiosk not running".
        assertEquals("gated transcript must not reach the forward path", 0, toastCount)
    }

    @Test
    fun `transcript with allow_turn forwards`() {
        DebugWakeReceiver().onReceive(
            ctx,
            fire("persona" to "nicole", "transcript" to "television chatter", "allow_turn" to true),
        )
        main.idle()
        // Reached the forward path (no live activity here -> exactly one toast).
        assertEquals(1, toastCount)
    }

    @Test
    fun `bare fire without transcript always forwards`() {
        DebugWakeReceiver().onReceive(ctx, fire("persona" to "nicole"))
        main.idle()
        assertEquals(1, toastCount)
    }

    // ---- session seam: verdict yes, chat never (the receiver's downstream path) ----

    private fun startSession(ui: Ui): KioskSession {
        val s = KioskSession(ctx, ui)
        s.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        // The A7g verdict gates on the persona NAME list; with the roster not
        // yet loaded wakeNameMatches sees zero names and accepts everything,
        // so wait until refreshState has applied the active persona.
        awaitUntil("persona roster applied") { ui.personas.any { it.second.isNotEmpty() } }
        return s
    }

    /** Let any (wrongly) scheduled chat turn reach the wire before asserting. */
    private fun settle() {
        val end = System.currentTimeMillis() + 1_500
        while (System.currentTimeMillis() < end) {
            main.idle()
            Thread.sleep(25)
        }
    }

    @Test
    fun `injected accepted transcript verdicts but never starts a chat turn`() {
        val ui = Ui()
        val session = startSession(ui)
        session.onWakeAddressed("jahoda", 0.9f)
        session.debugWakeVerdict("hey jahoda, what time is it")
        awaitUntil("accepted verdict") { ui.verdicts.contains("jahoda" to true) }
        settle()
        assertEquals("debug-injected transcript must never open a hub chat turn", 0, chatBodies.size)
        assertTrue(chatRequests().isEmpty())
    }

    @Test
    fun `injected rejected transcript verdicts but never starts a chat turn`() {
        val ui = Ui()
        val session = startSession(ui)
        session.onWakeAddressed("jahoda", 0.9f)
        session.debugWakeVerdict("just some television chatter")
        awaitUntil("rejected verdict") { ui.verdicts.contains("jahoda" to false) }
        settle()
        assertEquals(0, chatBodies.size)
        assertTrue(chatRequests().isEmpty())
    }

    @Test
    fun `injected fire for another persona switches then skips chat`() {
        val ui = Ui()
        val session = startSession(ui)
        session.onWakeAddressed("nicole", 0.9f)
        session.debugWakeVerdict("hey nicole, how are you today")
        awaitUntil("persona switch to nicole") { activeId == "nicole" }
        awaitUntil("accepted verdict") { ui.verdicts.contains("nicole" to true) }
        settle()
        assertEquals(0, chatBodies.size)
        assertTrue(chatRequests().isEmpty())
    }
}
