package dev.riko.companion.asr

import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.classify
import dev.riko.companion.hub.classifyIo
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * Speech recognition, mirroring the desktop's `remote` mode (riko/asr.py):
 * an OpenAI-compatible `POST <asr_url>/audio/transcriptions` (multipart)
 * with `response_format=verbose_json` and the vocabulary `prompt`.
 * The field names below are the ones the OpenAI SDK puts on the wire and
 * the ones asr_server.py / speaches read.
 */
class AsrClient(
    private val baseUrl: String,
    baseClient: OkHttpClient? = null,
    private val keyProvider: () -> String,
) {
    private val client: OkHttpClient = (baseClient ?: OkHttpClient()).newBuilder()
        .connectTimeout(8, TimeUnit.SECONDS)
        // Transcribing a few seconds of audio is quick on a GPU box, but a
        // cold model load can take a while.
        .readTimeout(120, TimeUnit.SECONDS)
        .build()

    private val root: String = baseUrl.trim().trimEnd('/')
    private val key: String get() = keyProvider().trim()

    val configured: Boolean get() = root.isNotEmpty()

    data class Segment(
        val noSpeechProb: Double?,
        val avgLogprob: Double?,
        val compressionRatio: Double?,
    )

    data class Result(val text: String, val segments: List<Segment>)

    /**
     * One clip → transcript + verbose_json evidence (A2's noise filter uses
     * the segment numbers; A1 only needs `text`).
     */
    fun transcribe(wavBytes: ByteArray, prompt: String): Result {
        if (root.isEmpty()) {
            throw HubException(HubErrorKind.NOT_CONFIGURED, message = "no ASR URL")
        }
        val form = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("model", MODEL)
            .addFormDataPart("response_format", "verbose_json")
            .addFormDataPart("language", LANGUAGE)
            .apply {
                if (prompt.isNotEmpty()) addFormDataPart("prompt", prompt)
            }
            .addFormDataPart(
                "file", "you.wav",
                wavBytes.toRequestBody("audio/wav".toMediaType()),
            )
            .build()

        val builder = Request.Builder().url("$root/audio/transcriptions").post(form)
        if (key.isNotEmpty()) builder.header("Authorization", "Bearer $key")

        val response = try {
            client.newCall(builder.build()).execute()
        } catch (e: IOException) {
            throw classifyIo(e)
        }
        response.use { resp ->
            if (!resp.isSuccessful) {
                val detail = try {
                    JSONObject(resp.body?.string() ?: "").optString("detail")
                } catch (e: Exception) {
                    "HTTP ${resp.code}"
                }
                throw classify(resp.code, detail.ifEmpty { "ASR HTTP ${resp.code}" })
            }
            val body = try {
                resp.body?.string() ?: ""
            } catch (e: IOException) {
                throw classifyIo(e)
            }
            val o = try {
                JSONObject(body)
            } catch (e: Exception) {
                throw HubException(HubErrorKind.BAD_RESPONSE, message = "ASR sent non-JSON")
            }
            val text = o.optString("text").trim()
            // verbose_json without segments = an older server: no evidence.
            val segs = o.optJSONArray("segments") ?: return Result(text, emptyList())
            val segments = (0 until segs.length()).mapNotNull { i ->
                segs.optJSONObject(i)?.let { s ->
                    Segment(
                        if (s.has("no_speech_prob")) s.optDouble("no_speech_prob") else null,
                        if (s.has("avg_logprob")) s.optDouble("avg_logprob") else null,
                        if (s.has("compression_ratio")) s.optDouble("compression_ratio") else null,
                    )
                }
            }
            return Result(text, segments)
        }
    }

    /** Settings "Test": the desktop probes the server with GET /models. */
    fun reachable(): Boolean {
        if (root.isEmpty()) throw HubException(HubErrorKind.NOT_CONFIGURED, message = "no ASR URL")
        val builder = Request.Builder().url("$root/models").get()
        if (key.isNotEmpty()) builder.header("Authorization", "Bearer $key")
        val probeClient = client.newBuilder()
            .readTimeout(8, TimeUnit.SECONDS).build()
        val response = try {
            probeClient.newCall(builder.build()).execute()
        } catch (e: IOException) {
            throw classifyIo(e)
        }
        response.close()
        return response.isSuccessful
    }

    companion object {
        /** The OpenAI-compatible default the desktop code falls back to. */
        const val MODEL = "whisper-1"
        const val LANGUAGE = "en"
    }
}
