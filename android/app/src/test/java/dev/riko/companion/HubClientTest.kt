package dev.riko.companion

import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.shouldPlayTimerTurn
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.SocketPolicy
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * Fixtures below are copied from docs/API.md examples (the shapes the real
 * hub answers with) — the cross-system probe re-checks them against a live
 * scratch hub.
 */
class HubClientTest {

    private lateinit var server: MockWebServer
    private lateinit var client: HubClient

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        client = HubClient(server.url("/").toString()) { "test-key" }
    }

    @After
    fun tearDown() = server.shutdown()

    private fun json(body: String) =
        MockResponse().setResponseCode(200).setHeader("Content-Type", "application/json").setBody(body)

    // docs/API.md: GET /api/health → {"ok": true, "version": "1"}
    private val healthBody = """{"ok": true, "version": "1"}"""

    // docs/API.md State object
    private val stateBody = """
        {"version": 17,
         "active": {"id": "riko", "name": "Riko", "keywords": ["riko"],
                    "greeting": "Riko here. Miss me, senpai?", "voice_version": 1},
         "personas": [{"id": "riko", "name": "Riko"}, {"id": "asuka", "name": "Asuka"}],
         "last_message_id": 42, "llm_model": "qwen4exp"}
    """.trimIndent()

    // docs/API.md ChatResult
    private val chatBody = """
        {"reply": "It is 21 C and sunny in Tokyo today, senpai.",
         "speech": "It is 21 C and sunny in Tokyo today, senpai.",
         "persona": "riko", "switched": false, "emotion": "happy",
         "actions": [{"name": "wave", "at": 0.0}],
         "tools_used": [], "memory_writes": [], "timers_set": [],
         "message_ids": [41, 42], "audio_url": "/api/messages/42/audio",
         "state_version": 17}
    """.trimIndent()

    @Test
    fun `health needs no auth header and parses ok flag`() {
        server.enqueue(json(healthBody))
        assertTrue(client.health())
        val rec = server.takeRequest()
        assertEquals("/api/health", rec.path)
        assertNull(rec.getHeader("Authorization")) // the only route without auth
    }

    @Test
    fun `every other route carries the bearer key`() {
        server.enqueue(json(stateBody))
        client.state()
        assertEquals("Bearer test-key", server.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun `no key configured means no auth header`() {
        val noKey = HubClient(server.url("/").toString()) { "" }
        server.enqueue(json(stateBody))
        noKey.state()
        assertNull(server.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun `state parses the docs fixture`() {
        server.enqueue(json(stateBody))
        val s = client.state()
        assertEquals(17, s.version)
        assertEquals("riko", s.active.id)
        assertEquals("Riko here. Miss me, senpai?", s.active.greeting)
        assertEquals(listOf("riko" to "Riko", "asuka" to "Asuka"), s.personas)
        assertEquals(42L, s.lastMessageId)
        assertEquals("qwen4exp", s.llmModel)
    }

    @Test
    fun `personas returns the list in order`() {
        server.enqueue(
            json("""[{"id":"riko","name":"Riko","keywords":["riko"],"greeting":"hi","voice_version":2},
                     {"id":"asuka","name":"Asuka","keywords":[],"greeting":"yo","voice_version":0}]"""),
        )
        val list = client.personas()
        assertEquals(listOf("riko", "asuka"), list.map { it.id })
        assertEquals(2, list[0].voiceVersion)
        assertEquals("Bearer test-key", server.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun `set active posts the persona id`() {
        server.enqueue(json(stateBody))
        client.setActive("asuka")
        val rec = server.takeRequest()
        assertEquals("/api/active", rec.path)
        assertEquals("asuka", org.json.JSONObject(rec.body.readUtf8()).getString("persona"))
    }

    @Test
    fun `chat posts text source voice and parses the ChatResult`() {
        server.enqueue(json(chatBody))
        val r = client.chat("what's the weather", voice = true)
        val rec = server.takeRequest()
        assertEquals("/api/chat", rec.path)
        val body = org.json.JSONObject(rec.body.readUtf8())
        assertEquals("what's the weather", body.getString("text"))
        assertEquals("android", body.getString("source"))
        assertTrue(body.getBoolean("voice"))
        assertEquals("It is 21 C and sunny in Tokyo today, senpai.", r.reply)
        assertEquals("happy", r.emotion)
        assertFalse(r.switched)
        assertEquals("/api/messages/42/audio", r.audioUrl)
        assertEquals(listOf(41L, 42L), r.messageIds)
        assertEquals(17, r.stateVersion)
    }

    @Test
    fun `chat without audio has null audio_url`() {
        server.enqueue(json(chatBody.replace("\"audio_url\": \"/api/messages/42/audio\"", "\"audio_url\": null")))
        assertNull(client.chat("hi", voice = false).audioUrl)
    }

    @Test
    fun `events long-poll uses the wait param`() {
        server.enqueue(
            json("""{"events":[{"seq":21,"type":"turn_finished","persona":"riko","origin":"timer",
                                 "reply":"Your tea is ready!","audio_url":"/api/messages/42/audio"}],
                      "last":21}"""),
        )
        val page = client.events(after = 20, waitSeconds = 25)
        assertTrue(server.takeRequest().path!!.startsWith("/api/events?after=20&wait=25"))
        assertEquals(21L, page.last)
        assertEquals("turn_finished", page.events[0].getString("type"))
        assertEquals("timer", page.events[0].getString("origin"))
        assertEquals("Your tea is ready!", page.events[0].getString("reply"))
    }

    @Test
    fun `register sends android kind with empty tools and reads heartbeat`() {
        server.enqueue(json("""{"ok":true,"model_tools":[],"heartbeat_seconds":30}"""))
        val hb = client.register("android-deadbeef", "Echo Show")
        assertEquals(30, hb)
        val rec = server.takeRequest()
        assertEquals("/api/clients/android-deadbeef/register", rec.path)
        val body = org.json.JSONObject(rec.body.readUtf8())
        assertEquals("Echo Show", body.getString("name"))
        assertEquals("android", body.getString("kind"))
        assertEquals(0, body.getJSONArray("tools").length())
    }

    @Test
    fun `register carries music_player and prefs when given (MA2)`() {
        server.enqueue(json("""{"ok":true,"model_tools":[],"heartbeat_seconds":30}"""))
        client.register(
            "android-deadbeef", "Echo Show",
            prefs = org.json.JSONObject().put("music_default", "tidal"),
            musicPlayer = org.json.JSONObject().put("kind", "sendspin").put("name", "Riko Show"),
        )
        val body = org.json.JSONObject(server.takeRequest().body.readUtf8())
        assertEquals("sendspin", body.getJSONObject("music_player").getString("kind"))
        assertEquals("Riko Show", body.getJSONObject("music_player").getString("name"))
        assertEquals("tidal", body.getJSONObject("prefs").getString("music_default"))
        server.enqueue(json("""{"ok":true,"model_tools":[],"heartbeat_seconds":30}"""))
        client.register("android-deadbeef", "Echo Show")
        assertFalse(org.json.JSONObject(server.takeRequest().body.readUtf8()).has("music_player"))
    }

    @Test
    fun `heartbeat and delete hit the client channel routes`() {
        server.enqueue(json("""{"ok":true}"""))
        client.heartbeat("android-deadbeef")
        assertEquals("/api/clients/android-deadbeef/heartbeat", server.takeRequest().path)
        server.enqueue(json("""{"ok":true}"""))
        client.unregister("android-deadbeef")
        val rec = server.takeRequest()
        assertEquals("DELETE", rec.method)
        assertEquals("/api/clients/android-deadbeef", rec.path)
    }

    @Test
    fun `clients list shows who is embodied`() {
        // hub/clients.py _public_locked: client_id, name, kind, seconds_since_seen, body, tools
        server.enqueue(
            json("""{"clients":[{"client_id":"my-desktop","name":"Lain desktop","kind":"desktop",
                                   "seconds_since_seen":1.2,
                                   "body":{"actions":["wave"],"expressions":["happy"]},"tools":[]},
                                  {"client_id":"android-deadbeef","name":"Echo Show","kind":"android",
                                   "seconds_since_seen":0.4,"body":{"actions":[],"expressions":[]},"tools":[]}],
                      "heartbeat_s":30,"offline_after_s":90}"""),
        )
        val list = client.clients()
        assertEquals(2, list.size)
        assertTrue(list[0].embodied)
        assertFalse(list[1].embodied)
        assertFalse(shouldPlayTimerTurn(listOf(list[0]))) // desktop embodied → stay quiet
        assertTrue(shouldPlayTimerTurn(listOf(list[1]))) // only us online → play
        assertFalse(shouldPlayTimerTurn(list)) // desktop + us → stay quiet
    }

    @Test
    fun `audio fetch sends the key and returns bytes`() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("RIFFxxxx"))
        val bytes = client.fetchAudio("/api/messages/42/audio?v=1")
        assertEquals(8, bytes.size)
        val rec = server.takeRequest()
        assertEquals("/api/messages/42/audio?v=1", rec.path)
        assertEquals("Bearer test-key", rec.getHeader("Authorization"))
    }

    @Test
    fun `greeting audio tolerates no-tts answers`() {
        server.enqueue(MockResponse().setResponseCode(409).setBody("""{"detail":"voice off"}"""))
        assertNull(client.greetingAudio("riko", 3))
        server.takeRequest()
        server.enqueue(MockResponse().setResponseCode(503).setBody("""{"detail":"TTS down"}"""))
        assertNull(client.greetingAudio("riko", 3))
    }

    @Test
    fun `error codes map to kinds per docs error table`() {
        val cases = listOf(
            401 to HubErrorKind.UNAUTHORIZED,
            404 to HubErrorKind.NOT_FOUND,
            409 to HubErrorKind.CONFLICT,
            422 to HubErrorKind.VALIDATION,
            502 to HubErrorKind.LLM_FAILED,
            503 to HubErrorKind.UNAVAILABLE,
            500 to HubErrorKind.SERVER,
        )
        for ((code, kind) in cases) {
            server.enqueue(MockResponse().setResponseCode(code).setBody("""{"detail":"x"}"""))
            val e = runCatching { client.state() }.exceptionOrNull() as HubException
            assertEquals("$code", kind, e.kind)
            assertEquals(code, e.httpCode)
        }
    }

    @Test
    fun `502 is retryable with history intact, 401 is not`() {
        server.enqueue(MockResponse().setResponseCode(502).setBody("""{"detail":"RuntimeError: boom"}"""))
        val e = runCatching { client.chat("hi", false) }.exceptionOrNull() as HubException
        assertTrue(e.retryable)
        server.enqueue(MockResponse().setResponseCode(401).setBody("""{"detail":"invalid api key"}"""))
        assertFalse((runCatching { client.state() }.exceptionOrNull() as HubException).retryable)
    }

    @Test
    fun `non-JSON 2xx is a BAD_RESPONSE not a crash`() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("<html>proxy ate it</html>"))
        val e = runCatching { client.state() }.exceptionOrNull() as HubException
        assertEquals(HubErrorKind.BAD_RESPONSE, e.kind)
    }

    @Test
    fun `connection refused maps to NETWORK`() {
        val dead = HubClient("http://127.0.0.1:1") { "k" }
        val e = runCatching { dead.health() }.exceptionOrNull() as HubException
        assertEquals(HubErrorKind.NETWORK, e.kind)
    }

    @Test
    fun `silent server times out`() {
        server.enqueue(MockResponse().setSocketPolicy(SocketPolicy.NO_RESPONSE))
        val e = runCatching { client.health() }.exceptionOrNull() as HubException
        assertEquals(HubErrorKind.TIMEOUT, e.kind)
    }

    @Test
    fun `blank hub url is NOT_CONFIGURED`() {
        val off = HubClient("") { "k" }
        assertFalse(off.configured)
        val e = runCatching { off.health() }.exceptionOrNull() as HubException
        assertEquals(HubErrorKind.NOT_CONFIGURED, e.kind)
    }
}
