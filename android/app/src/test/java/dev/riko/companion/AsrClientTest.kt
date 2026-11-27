package dev.riko.companion

import dev.riko.companion.asr.AsrClient
import dev.riko.companion.asr.Vocabulary
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * The multipart request must be exactly what an OpenAI-compatible server
 * (server/asr_server.py, speaches, Groq) reads — same fields the desktop's
 * riko/asr.py remote mode sends.
 */
class AsrClientTest {

    private lateinit var server: MockWebServer
    private lateinit var client: AsrClient

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        client = AsrClient(server.url("/v1").toString()) { "asr-key" }
    }

    @After
    fun tearDown() = server.shutdown()

    @Test
    fun `multipart carries the exact documented fields`() {
        server.enqueue(
            MockResponse().setBody(
                """{"text":"hello senpai","segments":[{"no_speech_prob":0.1,
                  "avg_logprob":-0.3,"compression_ratio":1.4}]}""",
            ),
        )
        val r = client.transcribe(byteArrayOf(82, 73, 70, 70), prompt = "Riko, Furina.")
        assertEquals("hello senpai", r.text)
        assertEquals(1, r.segments.size)
        assertEquals(0.1, r.segments[0].noSpeechProb!!, 1e-9)

        val rec = server.takeRequest()
        assertEquals("/v1/audio/transcriptions", rec.path)
        assertEquals("Bearer asr-key", rec.getHeader("Authorization"))
        assertTrue(rec.getHeader("Content-Type")!!.startsWith("multipart/form-data"))
        val body = rec.body.readUtf8()
        assertTrue(body, body.contains("""name="model""""))
        assertTrue(body, body.contains("whisper-1"))
        assertTrue(body, body.contains("""name="response_format""""))
        assertTrue(body, body.contains("verbose_json"))
        assertTrue(body, body.contains("""name="language""""))
        assertTrue(body, body.contains("en"))
        assertTrue(body, body.contains("""name="prompt""""))
        assertTrue(body, body.contains("Riko, Furina."))
        assertTrue(body, body.contains("""name="file"; filename="you.wav""""))
    }

    @Test
    fun `no key means no auth header and no prompt means no prompt field`() {
        val noKey = AsrClient(server.url("/v1").toString()) { "" }
        server.enqueue(MockResponse().setBody("""{"text":"ok"}"""))
        noKey.transcribe(byteArrayOf(1), prompt = "")
        val rec = server.takeRequest()
        assertEquals(null, rec.getHeader("Authorization"))
        assertTrue(!rec.body.readUtf8().contains("""name="prompt""""))
    }

    @Test
    fun `old server without segments still yields text`() {
        server.enqueue(MockResponse().setBody("""{"text":"plain mode"}"""))
        val r = client.transcribe(byteArrayOf(1), prompt = "")
        assertEquals("plain mode", r.text)
        assertEquals(emptyList<Any>(), r.segments)
    }

    @Test
    fun `asr http errors map through the same taxonomy`() {
        server.enqueue(MockResponse().setResponseCode(401).setBody("""{"detail":"bad key"}"""))
        val e = runCatching { client.transcribe(byteArrayOf(1), "") }.exceptionOrNull() as HubException
        assertEquals(HubErrorKind.UNAUTHORIZED, e.kind)
    }

    @Test
    fun `reachability probe hits models route`() {
        server.enqueue(MockResponse().setBody("""{"data":[]}"""))
        assertTrue(client.reachable())
        assertEquals("/v1/models", server.takeRequest().path)
    }
}

/** Vocabulary prompt: mirrors riko/asr.py asr_prompt() exactly. */
class VocabularyTest {

    @Test
    fun `active persona first, then the rest, deduped case-insensitively`() {
        val p = Vocabulary.prompt("Furina", listOf("Riko", "furina", "Asuka"), "senpai, Riko")
        assertEquals("Furina, Riko, Asuka, senpai.", p)
    }

    @Test
    fun `nothing configured gives an empty prompt`() {
        assertEquals("", Vocabulary.prompt("", emptyList(), ""))
    }

    @Test
    fun `prompt is capped at 200 chars on word boundaries`() {
        val extra = (1..80).joinToString(", ") { "word$it" }
        val p = Vocabulary.prompt("Riko", listOf("Furina"), extra)
        assertTrue(p.length <= Vocabulary.ASR_PROMPT_MAX)
        assertTrue(p.endsWith("."))
        // never cut mid-word: the tail is a whole word
        val tail = p.dropLast(1).substringAfterLast(' ')
        assertTrue(tail, tail.matches(Regex("word\\d+")))
    }
}
