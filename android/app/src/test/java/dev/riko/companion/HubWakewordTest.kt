package dev.riko.companion

import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubException
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * A7 hub contract (docs/ANDROID.md): the persona JSON advertises
 * `wakeword: {phrase, version}` (absent or malformed → text name gate) and
 * `GET /api/personas/<id>/wakeword` serves the ONNX head with ETag
 * caching; 404 is an answer, not an error. The sibling implements the hub
 * side — these fixtures are the contract, built with MockWebServer.
 */
class HubWakewordTest {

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
        MockResponse().setResponseCode(200)
            .setHeader("Content-Type", "application/json").setBody(body)

    @Test
    fun `persona wakeword field parses when present and tolerates absence`() {
        server.enqueue(
            json(
                """
                [{"id": "riko", "name": "Riko", "wakeword": {"phrase": "hey riko", "version": "v3"}},
                 {"id": "jane", "name": "Jane"},
                 {"id": "ana", "name": "Ana", "wakeword": {"phrase": "", "version": "v1"}},
                 {"id": "bob", "name": "Bob", "wakeword": "nonsense"}]
                """.trimIndent(),
            ),
        )
        val list = client.personas()
        assertEquals(4, list.size)
        assertEquals("hey riko", list[0].wakeword!!.phrase)
        assertEquals("v3", list[0].wakeword!!.version)
        assertNull("absent field -> text gate", list[1].wakeword)
        assertNull("empty phrase -> text gate", list[2].wakeword)
        assertNull("wrong type -> text gate", list[3].wakeword)
    }

    // ── A7b: the trained threshold travels with the head ───────────────

    @Test
    fun `wakeword threshold parses when valid and drops when junk`() {
        server.enqueue(
            json(
                """
                [{"id": "a", "name": "A", "wakeword": {"phrase": "hey a", "version": "v1", "threshold": 0.425}},
                 {"id": "b", "name": "B", "wakeword": {"phrase": "hey b", "version": "v1"}},
                 {"id": "c", "name": "C", "wakeword": {"phrase": "hey c", "version": "v1", "threshold": 1.5}},
                 {"id": "d", "name": "D", "wakeword": {"phrase": "hey d", "version": "v1", "threshold": "0.3"}},
                 {"id": "e", "name": "E", "wakeword": {"phrase": "hey e", "version": "v1", "threshold": 0}}]
                """.trimIndent(),
            ),
        )
        val list = client.personas()
        assertEquals(0.425f, list[0].wakeword!!.threshold!!, 1e-6f)
        assertNull("absent threshold -> local fallback", list[1].wakeword!!.threshold)
        assertNull("out-of-range threshold -> local fallback", list[2].wakeword!!.threshold)
        assertEquals("stringified number still parses", 0.3f, list[3].wakeword!!.threshold!!, 1e-6f)
        assertNull("0 is not a probability cutoff", list[4].wakeword!!.threshold)
    }

    @Test
    fun `head fetch returns bytes and etag, sends If-None-Match when known`() {
        server.enqueue(
            MockResponse().setResponseCode(200).setHeader("ETag", "W/\"e1\"")
                .setBody(okio.Buffer().write(byteArrayOf(9, 8, 7))),
        )
        val r = client.fetchWakewordHead("riko", null)
        assertEquals(200, r.status)
        assertEquals("W/\"e1\"", r.etag)
        assertEquals(3, r.bytes!!.size)
        assertNull(
            server.takeRequest().getHeader("If-None-Match"),
        )

        server.enqueue(MockResponse().setResponseCode(304))
        val r2 = client.fetchWakewordHead("riko", "W/\"e1\"")
        assertEquals(304, r2.status)
        assertNull(r2.bytes)
        assertEquals(
            "W/\"e1\"",
            server.takeRequest().getHeader("If-None-Match"),
        )
    }

    @Test
    fun `404 means no head, not an error`() {
        server.enqueue(MockResponse().setResponseCode(404).setBody("""{"detail":"no wakeword"}"""))
        val r = client.fetchWakewordHead("jane", null)
        assertEquals(404, r.status)
        assertNull(r.bytes)
    }

    @Test
    fun `server errors throw the typed hub exception`() {
        server.enqueue(MockResponse().setResponseCode(500).setBody("""{"detail":"boom"}"""))
        assertThrows(HubException::class.java) { client.fetchWakewordHead("riko", null) }
    }

    @Test
    fun `head fetch carries the bearer token`() {
        server.enqueue(MockResponse().setResponseCode(404))
        client.fetchWakewordHead("riko", null)
        val auth = server.takeRequest().getHeader("Authorization")
        assertTrue(auth == "Bearer test-key")
    }
}
