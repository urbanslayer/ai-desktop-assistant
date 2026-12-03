package dev.riko.companion.pages.dashboard

import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.time.Instant
import java.time.temporal.ChronoUnit

/**
 * A6 hub route tests (docs/API.md Timers / Spotify / Dashboard W1): every
 * dashboard call must hit the right path with the right body and parse the
 * documented shapes — bodies are exactly what hub/server.py answers.
 */
class DashboardHubTest {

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

    private fun json(body: String, code: Int = 200) =
        MockResponse().setResponseCode(code)
            .setHeader("Content-Type", "application/json").setBody(body)

    private fun take(): RecordedRequest = server.takeRequest()

    @Test
    fun `timers hits GET api timers with the key and parses due_at`() {
        val due = Instant.now().plus(20, ChronoUnit.MINUTES).toString()
        server.enqueue(
            json(
                """{"timers":[{"id":7,"label":"pasta","prompt":"timer pasta",""" +
                    """"created_at":"2026-11-28T10:00:00+00:00",""" +
                    """"due_at":"$due","status":"pending",""" +
                    """"owner_persona":"riko","owner_speaker":"kitchen"}]}""",
            ),
        )
        val timers = client.timers()
        val req = take()
        assertEquals("GET", req.method)
        assertEquals("/api/timers", req.path)
        assertEquals("Bearer test-key", req.getHeader("Authorization"))
        assertEquals(1, timers.size)
        assertEquals("pasta", timers[0].label)
        assertEquals("pending", timers[0].status)
        assertEquals(Instant.parse(due).toEpochMilli(), timers[0].dueAtMs)
    }

    @Test
    fun `timers with a junk due_at still parses with dueAtMs zero`() {
        server.enqueue(json("""{"timers":[{"id":3,"label":"x","due_at":"soon","status":"pending"}]}"""))
        assertEquals(0L, client.timers().single().dueAtMs)
    }

    @Test
    fun `spotify now-playing parses the snapshot`() {
        server.enqueue(
            json(
                """{"playing":true,"track":"Nightcall","artists":"Kavinsky",""" +
                    """"art_url":"/api/spotify/picture/abc","device":"Study Speaker"}""",
            ),
        )
        val now = client.spotifyNowPlaying()!!
        val req = take()
        assertEquals("/api/spotify/now-playing", req.path)
        assertTrue(now.playing)
        assertEquals("Nightcall", now.track)
        assertEquals("Kavinsky", now.artists)
        assertEquals("/api/spotify/picture/abc", now.artUrl)
    }

    @Test
    fun `spotify now-playing maps 409 and 429 to no snapshot but keeps 401 fatal`() {
        server.enqueue(MockResponse().setResponseCode(409))
        assertNull(client.spotifyNowPlaying())
        take()
        server.enqueue(MockResponse().setResponseCode(429))
        assertNull(client.spotifyNowPlaying())
        take()
        server.enqueue(MockResponse().setResponseCode(401))
        val e = assertThrows(HubException::class.java) { client.spotifyNowPlaying() }
        assertEquals(HubErrorKind.UNAUTHORIZED, e.kind)
    }

    @Test
    fun `spotify control posts the action word`() {
        server.enqueue(json("""{"ok":true}"""))
        client.spotifyControl("toggle")
        val req = take()
        assertEquals("POST", req.method)
        assertEquals("/api/spotify/control", req.path)
        assertEquals("toggle", org.json.JSONObject(req.body.readUtf8()).getString("action"))
    }

    @Test
    fun `ha status parses configured and reachable`() {
        server.enqueue(json("""{"configured":true,"reachable":false}"""))
        val st = client.dashboardHaStatus()
        assertEquals("/api/dashboard/ha/status", take().path)
        assertEquals(true, st.configured)
        assertEquals(false, st.reachable)
    }

    @Test
    fun `ha states parses the pinned list in hub order`() {
        server.enqueue(
            json(
                """{"entities":[{"entity_id":"light.kitchen","name":"Kitchen",""" +
                    """"state":"on","attrs":{"brightness":180,"unit_of_measurement":""}},{""" +
                    """"entity_id":"sensor.temp","name":"Temp","state":"21.5",""" +
                    """"attrs":{"unit_of_measurement":"°C"}}]}""",
            ),
        )
        val ents = client.dashboardHaStates()
        assertEquals("/api/dashboard/ha/states", take().path)
        assertEquals(listOf("light.kitchen", "sensor.temp"), ents.map { it.entityId })
        assertEquals("light", ents[0].domain) // derived from the id when absent
        assertEquals("sensor", ents[1].domain)
        assertEquals("21.5", ents[1].state)
        assertEquals("°C", ents[1].attrs.getString("unit_of_measurement"))
    }

    @Test
    fun `ha action posts entity_id plus action and parses the fresh state`() {
        server.enqueue(
            json("""{"ok":true,"state":{"entity_id":"light.kitchen","state":"off","attrs":{}}}"""),
        )
        val fresh = client.dashboardHaAction("light.kitchen", "toggle")
        val req = take()
        assertEquals("POST", req.method)
        assertEquals("/api/dashboard/ha/action", req.path)
        val body = org.json.JSONObject(req.body.readUtf8())
        assertEquals("light.kitchen", body.getString("entity_id"))
        assertEquals("toggle", body.getString("action"))
        assertEquals("off", fresh.state)
    }

    @Test
    fun `ha action 502 is the offline kind the tile maps to Home Assistant offline`() {
        server.enqueue(MockResponse().setResponseCode(502))
        val e = assertThrows(HubException::class.java) {
            client.dashboardHaAction("light.kitchen", "toggle")
        }
        assertTrue(e.httpCode == 502)
    }

    // ── DB1 strip routes ────────────────────────────────────

    @Test
    fun `strip routes hit the documented paths with the key`() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("{\"cancelled\":7,\"label\":\"x\"}"))
        client.cancelTimer(7)
        var req = take()
        assertEquals("DELETE", req.method)
        assertEquals("/api/timers/7", req.path)
        assertEquals("Bearer test-key", req.getHeader("Authorization"))

        server.enqueue(json("""{"items":[{"source":"S","title":"T"}],"updated":null,"configured":true,"refresh_s":900}"""))
        assertEquals("T", client.headlines().items.single().title)
        assertEquals("/api/dashboard/headlines", take().path)

        server.enqueue(json("""{"found":true,"instrumental":false,"synced":[{"t_ms":0,"line":"a"}],"source":"lrclib"}"""))
        val ly = client.lyrics("One Last Kiss", "Hikaru Utada & Co", "", 252.0)
        assertTrue(ly.usable)
        req = take()
        assertEquals(
            "/api/dashboard/lyrics?title=One%20Last%20Kiss&artist=Hikaru%20Utada%20%26%20Co&duration=252.0",
            req.path,
        )
    }

    @Test
    fun `an older hub without the strip routes answers 404`() {
        server.enqueue(json("""{"detail":"Not Found"}""", 404))
        val e = assertThrows(HubException::class.java) { client.headlines() }
        assertEquals(404, e.httpCode)
    }
}
