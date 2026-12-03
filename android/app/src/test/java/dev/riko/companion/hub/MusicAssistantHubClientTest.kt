package dev.riko.companion.hub

import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test

/** MA3 HubClient routes against the contract-built [FakeMaHub]. */
class MusicAssistantHubClientTest {
    private lateinit var server: MockWebServer
    private lateinit var hub: FakeMaHub
    private lateinit var client: HubClient

    @Before
    fun setUp() {
        server = MockWebServer()
        hub = FakeMaHub()
        server.dispatcher = hub
        server.start()
        client = HubClient(server.url("/").toString()) { "test-key" }
    }

    @After
    fun tearDown() = server.shutdown()

    @Test
    fun `favourite playlists parse with ids, uris and image flags`() {
        val list = client.maPlaylists()
        assertEquals(7, list.size)
        assertEquals(MaPlaylist("1", "library://playlist/1", "Favourite 1", true), list[0])
        assertFalse(list[6].hasImage)
        val req = hub.requests.single()
        assertEquals("/api/music-assistant/playlists?favorite=1", req.path)
        assertEquals("Bearer test-key", req.getHeader("Authorization"))
    }

    @Test
    fun `play posts the playlist id, the shuffle choice and our client id`() {
        val r = client.maPlay("3", shuffle = true, clientId = "android-0123abcd")
        assertTrue(r.ok)
        assertTrue(r.line, r.line.contains("Favourite 3") && r.line.contains("shuffled"))
        val (path, body) = hub.bodies.single()
        assertEquals("/api/music-assistant/play", path)
        assertEquals("3", body.getString("playlist_id"))
        assertEquals(true, body.getBoolean("shuffle"))
        assertEquals("android-0123abcd", body.getString("client_id"))
        assertFalse("never an arbitrary uri from the app", body.has("uri"))
    }

    @Test
    fun `players carry the per-client active player, as a string or an object`() {
        val p = client.maPlayers("android-0123abcd")
        assertEquals("/api/music-assistant/players?client_id=android-0123abcd", hub.requests.last().path)
        assertEquals(3, p.players.size)
        assertEquals("media_player.riko_show", p.active)
        val show = p.byId("media_player.riko_show")!!
        assertTrue(show.playing && show.hasArt)
        assertEquals("Lion", show.title)
        assertEquals(0.15, show.volume!!, 1e-9)
        assertFalse(p.byId("media_player.kitchen")!!.usable)

        hub.activeAsObject = true
        hub.active = "media_player.living_room_tv"
        assertEquals("media_player.living_room_tv", client.maPlayers("x").active)
    }

    @Test
    fun `transfer and control post the contract bodies`() {
        val t = client.maTransfer("media_player.living_room_tv", "media_player.riko_show", "android-0123abcd")
        assertTrue(t.ok)
        assertEquals("Moved the music to Living room TV.", t.line)
        val (tp, tb) = hub.bodies.last()
        assertEquals("/api/music-assistant/transfer", tp)
        assertEquals("media_player.living_room_tv", tb.getString("to_entity_id"))
        assertEquals("media_player.riko_show", tb.getString("from_entity_id"))
        assertEquals("android-0123abcd", tb.getString("client_id"))

        client.maTransfer("media_player.kitchen", null, "")
        assertFalse("no source → the hub picks it", hub.bodies.last().second.has("from_entity_id"))

        client.maControl("media_player.living_room_tv", "pause")
        val (cp, cb) = hub.bodies.last()
        assertEquals("/api/music-assistant/control", cp)
        assertEquals("pause", cb.getString("action"))
        assertEquals("media_player.living_room_tv", cb.getString("entity_id"))
        assertEquals("paused", client.maPlayers("").byId("media_player.living_room_tv")!!.state)
    }

    @Test
    fun `an older hub answers 404 as a NOT_FOUND hub error`() {
        hub.oldHub = true
        try {
            client.maPlaylists()
            fail("expected a hub error")
        } catch (e: HubException) {
            assertEquals(HubErrorKind.NOT_FOUND, e.kind)
            assertEquals(404, e.httpCode)
        }
    }

    @Test
    fun `cover fetch is bounded and hub-relative only`() {
        val bytes = client.fetchImage(client.maPlaylists()[0].imagePath)
        assertEquals(FakeMaHub.PNG_1X1.toList(), bytes.toList())

        // Absolute URLs never get the key (and are never fetched at all).
        for (bad in listOf("https://resources.tidal.com/images/x/320x320.jpg", "//evil.example.com/x")) {
            val before = hub.requests.size
            try {
                client.fetchImage(bad)
                fail("absolute $bad must be refused")
            } catch (e: HubException) {
                assertEquals(HubErrorKind.BAD_RESPONSE, e.kind)
            }
            assertEquals("no request may leave for $bad", before, hub.requests.size)
        }

        // Over the cap → refused, not buffered.
        hub.imageBytes = ByteArray(4096) { 1 }
        try {
            client.fetchImage("/api/music-assistant/playlists/1/image", maxBytes = 1024)
            fail("oversize image must be refused")
        } catch (e: HubException) {
            assertTrue(e.message, e.message.contains("too large"))
        }

        // Not an image → refused.
        hub.imageType = "text/html"
        try {
            client.fetchImage("/api/music-assistant/playlists/1/image")
            fail("non-image must be refused")
        } catch (e: HubException) {
            assertTrue(e.message, e.message.contains("not an image"))
        }
    }

    @Test
    fun `chunked oversize body is cut at the cap`() {
        val raw = MockWebServer()
        raw.enqueue(
            MockResponse().setHeader("Content-Type", "image/jpeg")
                .setChunkedBody(Buffer().write(ByteArray(10_000) { 7 }), 512),
        )
        raw.start()
        try {
            val c = HubClient(raw.url("/").toString()) { "k" }
            c.fetchImage("/api/music-assistant/players/media_player.x/art", maxBytes = 2_000)
            fail("chunked oversize must be refused")
        } catch (e: HubException) {
            assertTrue(e.message.contains("too large"))
        } finally {
            raw.shutdown()
        }
    }

    @Test
    fun `missing fields never throw`() {
        val p = MaPlayers.from(org.json.JSONObject("""{"players":[{"entity_id":"media_player.a"},{}],"active":null}"""))
        assertEquals(1, p.players.size)
        assertEquals("media_player.a", p.players[0].name)
        assertEquals("", p.active)
        assertNull(p.players[0].volume)
        val r = MaResult.from(org.json.JSONObject("""{"detail":"Music Assistant is not available"}"""))
        assertEquals("Music Assistant is not available", r.line)
    }
}
