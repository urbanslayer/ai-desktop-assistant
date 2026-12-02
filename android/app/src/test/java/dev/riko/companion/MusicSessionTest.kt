package dev.riko.companion

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.music.LocalDuck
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
import org.robolectric.annotation.Config
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit

/**
 * MA2 through the real KioskSession against a fake hub: the registration
 * carries `music_player` (the MA player name, never the persona) and no
 * `tidal_play_local`, and a persona switch restores a Music Assistant duck
 * left open by the previous persona's clip.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class MusicSessionTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private lateinit var server: MockWebServer
    private val registrations = ConcurrentLinkedQueue<String>()
    @Volatile private var activeId = "jahoda"

    private class Ui : KioskSession.Ui {
        val personas = ConcurrentLinkedQueue<String>()
        override fun onBubble(text: String) {}
        override fun onChip(text: String) {}
        override fun onPersona(name: String, personaId: String) { personas += personaId }
        override fun onConnection(state: String) {}
        override fun onBusy(busy: Boolean) {}
    }

    private fun stateBody() = org.json.JSONObject()
        .put("version", if (activeId == "jahoda") 1 else 2)
        .put("personas", org.json.JSONArray()
            .put(org.json.JSONObject().put("id", "jahoda").put("name", "Jahoda"))
            .put(org.json.JSONObject().put("id", "nicole").put("name", "Nicole")))
        .put("active", org.json.JSONObject()
            .put("id", activeId).put("name", activeId.replaceFirstChar { it.uppercase() })
            .put("keywords", org.json.JSONArray())
            .put("greeting", "").put("voice_version", 0).put("avatar_version", 0))
        .put("llm_model", org.json.JSONObject.NULL)
        .toString()

    @Before
    fun setUp() {
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                val path = req.path ?: ""
                return when {
                    path.startsWith("/api/health") -> MockResponse().setBody("""{"ok":true}""")
                    path.endsWith("/register") -> {
                        registrations += req.body.readUtf8()
                        MockResponse().setBody("""{"ok":true,"model_tools":[],"heartbeat_seconds":30}""")
                    }
                    path.startsWith("/api/clients") -> MockResponse().setBody("""{"requests":[]}""")
                        .setBodyDelay(500, TimeUnit.MILLISECONDS)
                    path.startsWith("/api/state") -> MockResponse().setBody(stateBody())
                    path.startsWith("/api/personas") -> MockResponse().setBody("[]")
                    path.startsWith("/api/events") -> MockResponse().setBody("""{"events":[],"cursor":1}""")
                        .setBodyDelay(500, TimeUnit.MILLISECONDS)
                    else -> MockResponse().setResponseCode(404).setBody("{}")
                }
            }
        }
        server.start()
        Riko.settings.hubUrl = server.url("/").toString().trimEnd('/')
        Riko.settings.maPlayerOn = true
        Riko.settings.maPlayerName = ""
        LocalDuck.shared.reset()
    }

    @After
    fun tearDown() {
        LocalDuck.shared.reset()
        Riko.settings.hubUrl = ""
        runCatching { server.shutdown() }
    }

    private fun waitFor(what: String, ms: Long = 8_000, ok: () -> Boolean) {
        val end = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < end) {
            org.robolectric.Shadows.shadowOf(android.os.Looper.getMainLooper()).idle()
            if (ok()) return
            Thread.sleep(25)
        }
        throw AssertionError("timed out: $what")
    }

    @Test
    fun registrationCarriesMusicPlayer_andPersonaSwitchRestoresTheDuck() {
        val ui = Ui()
        val session = KioskSession(ctx, ui)
        session.start(kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO))
        try {
            waitFor("first registration") { registrations.isNotEmpty() }
            val reg = org.json.JSONObject(registrations.first())
            assertEquals("sendspin", reg.getJSONObject("music_player").getString("kind"))
            assertEquals("Riko Show", reg.getJSONObject("music_player").getString("name"))
            assertEquals("tidal", reg.getJSONObject("prefs").getString("music_default"))
            assertEquals(0, reg.getJSONArray("tools").length())
            assertFalse(registrations.first().contains("tidal_play_local"))

            waitFor("first state applied") { ui.personas.contains("jahoda") }
            // a clip of Jahoda's ducks the MA player and its end never comes
            LocalDuck.shared.acquire()
            assertTrue(LocalDuck.shared.ducked)
            activeId = "nicole"
            val before = registrations.size
            session.refreshNow()
            waitFor("re-register after the switch") { registrations.size > before }
            waitFor("duck restored by the persona switch") { !LocalDuck.shared.ducked }
        } finally {
            session.stop()
        }
    }
}
