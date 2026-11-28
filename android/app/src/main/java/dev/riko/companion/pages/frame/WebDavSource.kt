package dev.riko.companion.pages.frame

import android.util.Xml
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.Credentials
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.xmlpull.v1.XmlPullParser
import java.io.IOException
import java.io.InputStream
import java.net.URI
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.TimeUnit

/**
 * Ported from the owner's PhotoFrame WebDavSource: talks to a Nextcloud
 * public share link over WebDAV.
 *
 * Nextcloud 29 and later expose /public.php/dav/files/{token}, authenticated
 * as "anonymous" with the share password. Older servers only have the legacy
 * /public.php/webdav, where the token itself is the username. We probe for
 * whichever answers.
 *
 * Non-GET requests to the public endpoint need X-Requested-With, otherwise
 * the server answers 401 regardless of credentials.
 *
 * [client] is injectable so the unit tests run this against a MockWebServer
 * built from a real Nextcloud PROPFIND response shape.
 */
class WebDavSource(
    shareUrl: String,
    private val sharePassword: String,
    client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build(),
) : PhotoSource {

    internal data class Endpoint(val root: String, val user: String, val pass: String)

    private val client = client

    private val origin: String
    private val candidates: List<Endpoint>
    private var resolved: Endpoint? = null

    init {
        val url = shareUrl.trim().trimEnd('/')
        val marker = url.indexOf("/s/")
        require(marker > 0) { "That doesn't look like a share link (no /s/ in it)" }

        val prefix = url.substring(0, marker).removeSuffix("/index.php")
        val token = url.substring(marker + 3).substringBefore('/').substringBefore('?')
        require(token.isNotEmpty()) { "The share link has no token after /s/" }

        val parsed = URI(prefix)
        origin = "${parsed.scheme}://${parsed.authority}"

        candidates = listOf(
            Endpoint("$prefix/public.php/dav/files/$token", "anonymous", sharePassword),
            Endpoint("$prefix/public.php/webdav", token, sharePassword),
        )
    }

    /** Exposed for tests: which candidate endpoint answered the PROPFIND probe. */
    internal fun resolvedEndpoint(): Endpoint? = resolved

    override suspend fun list(): List<PhotoRef> = withContext(Dispatchers.IO) {
        val endpoint = endpoint()
        val out = mutableListOf<PhotoRef>()
        val queue = ArrayDeque(listOf(endpoint.root))
        val seen = mutableSetOf<String>()
        var depth = 0

        while (queue.isNotEmpty() && depth < FRAME_MAX_DEPTH) {
            val level = queue.toList()
            queue.clear()
            depth++
            for (collection in level) {
                if (!seen.add(collection)) continue
                for (entry in propfind(collection, endpoint)) {
                    if (entry.url.trimEnd('/') == collection.trimEnd('/')) continue
                    if (entry.isCollection) {
                        queue.addLast(entry.url)
                    } else if (entry.contentType.startsWith("image/") || looksLikeImage(entry.url)) {
                        out += PhotoRef(
                            id = entry.url,
                            name = entry.url.substringAfterLast('/'),
                            size = entry.size,
                            modified = entry.modified,
                        )
                    }
                }
            }
        }
        out
    }

    override suspend fun open(ref: PhotoRef): InputStream = withContext(Dispatchers.IO) {
        val endpoint = endpoint()
        val request = Request.Builder()
            .url(ref.id)
            .header("Authorization", Credentials.basic(endpoint.user, endpoint.pass))
            .header("X-Requested-With", "XMLHttpRequest")
            .build()
        val response = client.newCall(request).execute()
        if (!response.isSuccessful) {
            response.close()
            throw IOException("HTTP ${response.code} fetching ${ref.name}")
        }
        response.body?.byteStream() ?: throw IOException("Empty body for ${ref.name}")
    }

    private fun endpoint(): Endpoint {
        resolved?.let { return it }
        var lastCode = 0
        for (candidate in candidates) {
            val code = runCatching { probe(candidate) }.getOrElse { -1 }
            if (code == 207) {
                resolved = candidate
                return candidate
            }
            lastCode = code
        }
        throw IOException(
            if (lastCode == 401) "Share password rejected"
            else "No WebDAV endpoint answered (last status $lastCode)",
        )
    }

    private fun probe(endpoint: Endpoint): Int =
        buildPropfind(endpoint.root, endpoint).use { it.code }

    private fun propfind(url: String, endpoint: Endpoint): List<DavEntry> =
        buildPropfind(url, endpoint).use { response ->
            if (response.code != 207) return emptyList()
            val body = response.body ?: return emptyList()
            parseMultistatus(body.byteStream())
        }

    private fun buildPropfind(url: String, endpoint: Endpoint) = client.newCall(
        Request.Builder()
            .url(url)
            .method("PROPFIND", PROPFIND_BODY.toRequestBody("application/xml".toMediaType()))
            .header("Depth", "1")
            .header("X-Requested-With", "XMLHttpRequest")
            .header("Authorization", Credentials.basic(endpoint.user, endpoint.pass))
            .build(),
    ).execute()

    internal data class DavEntry(
        val url: String,
        val isCollection: Boolean,
        val size: Long,
        val modified: Long,
        val contentType: String,
    )

    /** Parses a WebDAV multistatus body (namespaces ignored, as on Android's pull parser). */
    internal fun parseMultistatus(input: InputStream): List<DavEntry> {
        val parser = Xml.newPullParser()
        parser.setFeature(XmlPullParser.FEATURE_PROCESS_NAMESPACES, true)
        parser.setInput(input, null)

        val entries = mutableListOf<DavEntry>()
        var href: String? = null
        var isCollection = false
        var size = 0L
        var modified = 0L
        var contentType = ""

        var event = parser.eventType
        while (event != XmlPullParser.END_DOCUMENT) {
            when (event) {
                XmlPullParser.START_TAG -> when (parser.name) {
                    "response" -> {
                        href = null; isCollection = false
                        size = 0L; modified = 0L; contentType = ""
                    }
                    "href" -> href = parser.nextText().trim()
                    "collection" -> isCollection = true
                    "getcontentlength" -> size = parser.nextText().trim().toLongOrNull() ?: 0L
                    "getlastmodified" -> modified = httpDate(parser.nextText().trim())
                    "getcontenttype" -> contentType = parser.nextText().trim()
                }
                XmlPullParser.END_TAG -> if (parser.name == "response") {
                    href?.let {
                        entries += DavEntry(absolute(it), isCollection, size, modified, contentType)
                    }
                    href = null
                }
            }
            event = parser.next()
        }
        return entries
    }

    /** Server hrefs are usually absolute paths; keep them percent-encoded. */
    private fun absolute(href: String): String =
        if (href.startsWith("http://") || href.startsWith("https://")) href else origin + href

    private fun httpDate(value: String): Long = runCatching {
        SimpleDateFormat("EEE, dd MMM yyyy HH:mm:ss zzz", Locale.US)
            .apply { timeZone = TimeZone.getTimeZone("GMT") }
            .parse(value)?.time ?: 0L
    }.getOrDefault(0L)

    private companion object {
        val PROPFIND_BODY = """
            <?xml version="1.0" encoding="utf-8"?>
            <d:propfind xmlns:d="DAV:">
              <d:prop>
                <d:resourcetype/>
                <d:getcontentlength/>
                <d:getcontenttype/>
                <d:getlastmodified/>
              </d:prop>
            </d:propfind>
        """.trimIndent()
    }
}
