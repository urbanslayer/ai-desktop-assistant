package dev.riko.companion.pages.frame

import android.content.Context
import android.graphics.Bitmap
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import java.io.ByteArrayOutputStream
import java.util.concurrent.TimeUnit
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/**
 * A4 tests that need Android: WebDAV against a MockWebServer shaped like a
 * real Nextcloud public share (404 on the modern dav/files endpoint, 207
 * multistatus on legacy public.php/webdav — the probe path PhotoFrame's
 * WebDavSource expects), real bitmap decode sampling, credentials never
 * landing in plain prefs, and the Settings section binding stored values.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class FrameAndroidTest {

    private val app: Context
        get() = ApplicationProvider.getApplicationContext()

    // ── WebDAV: PROPFIND parse + endpoint probe (MockWebServer) ──

    private val rootMultistatus = """
        <?xml version="1.0" encoding="utf-8"?>
        <d:multistatus xmlns:d="DAV:" xmlns:s="http://sabre.io/ns/" xmlns:oc="http://owncloud.org/ns">
          <d:response>
            <d:href>/public.php/webdav/</d:href>
            <d:propstat>
              <d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
          <d:response>
            <d:href>/public.php/webdav/sunset.jpg</d:href>
            <d:propstat>
              <d:prop>
                <d:resourcetype/>
                <d:getcontentlength>234567</d:getcontentlength>
                <d:getcontenttype>image/jpeg</d:getcontenttype>
                <d:getlastmodified>Mon, 04 Mar 2024 18:30:00 GMT</d:getlastmodified>
              </d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
          <d:response>
            <d:href>/public.php/webdav/notes.txt</d:href>
            <d:propstat>
              <d:prop>
                <d:resourcetype/>
                <d:getcontentlength>12</d:getcontentlength>
                <d:getcontenttype>text/plain</d:getcontenttype>
              </d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
          <d:response>
            <d:href>/public.php/webdav/2023/</d:href>
            <d:propstat>
              <d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
          <d:response>
            <d:href>/public.php/webdav/logo.png</d:href>
            <d:propstat>
              <d:prop>
                <d:resourcetype/>
                <d:getcontentlength>8192</d:getcontentlength>
                <d:getcontenttype>image/png</d:getcontenttype>
                <d:getlastmodified>Tue, 05 Mar 2024 08:00:00 GMT</d:getlastmodified>
              </d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
        </d:multistatus>
    """.trimIndent()

    private val subMultistatus = """
        <?xml version="1.0" encoding="utf-8"?>
        <d:multistatus xmlns:d="DAV:">
          <d:response>
            <d:href>/public.php/webdav/2023/</d:href>
            <d:propstat>
              <d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
          <d:response>
            <d:href>/public.php/webdav/2023/beach.jpg</d:href>
            <d:propstat>
              <d:prop>
                <d:resourcetype/>
                <d:getcontentlength>4242</d:getcontentlength>
                <d:getcontenttype>image/jpeg</d:getcontenttype>
                <d:getlastmodified>Wed, 06 Mar 2024 09:00:00 GMT</d:getlastmodified>
              </d:prop>
              <d:status>HTTP/1.1 200 OK</d:status>
            </d:propstat>
          </d:response>
        </d:multistatus>
    """.trimIndent()

    private fun davDispatcher(server: MockWebServer): Dispatcher = object : Dispatcher() {
        override fun dispatch(request: RecordedRequest): MockResponse {
            val path = request.path ?: return MockResponse().setResponseCode(404)
            if (request.method == "PROPFIND") {
                // Modern Nextcloud 29+ endpoint: this fake server is OLDER.
                if (path.startsWith("/public.php/dav/files/")) {
                    return MockResponse().setResponseCode(404)
                }
                if (path == "/public.php/webdav") {
                    return MockResponse().setResponseCode(207)
                        .setBody(rootMultistatus)
                }
                if (path == "/public.php/webdav/2023/") {
                    return MockResponse().setResponseCode(207)
                        .setBody(subMultistatus)
                }
                return MockResponse().setResponseCode(404)
            }
            if (request.method == "GET" && path == "/public.php/webdav/sunset.jpg") {
                return MockResponse().setResponseCode(200)
                    .setBody(
                        okio.Buffer().apply {
                            write(ByteArray(128) { it.toByte() })
                        },
                    )
            }
            return MockResponse().setResponseCode(404)
        }
    }

    @Test
    fun `webdav probes endpoints and lists images recursively`() {
        val server = MockWebServer()
        server.dispatcher = davDispatcher(server)
        server.start()
        try {
            val source = WebDavSource(
                shareUrl = server.url("/s/TOKEN123").toString(),
                sharePassword = "hunter2",
                client = OkHttpClient.Builder()
                    .protocols(listOf(okhttp3.Protocol.HTTP_1_1))
                    .build(),
            )
            val photos = kotlinx.coroutines.runBlocking { source.list() }
            assertEquals(
                listOf("sunset.jpg", "logo.png", "beach.jpg").toSet(),
                photos.map { it.name }.toSet(),
            )
            val sunset = photos.first { it.name == "sunset.jpg" }
            assertEquals(234567L, sunset.size)
            assertTrue(sunset.id.startsWith(server.url("/").toString()))
            // httpDate parsed (Mon, 04 Mar 2024 18:30:00 GMT)
            assertTrue(sunset.modified > 0L)
            // fell back to the legacy endpoint like PhotoFrame does
            assertEquals(
                server.url("/public.php/webdav").toString(),
                source.resolvedEndpoint()?.root,
            )
            // PROPFIND carries the X-Requested-With header Nextcloud demands
            val propfinds = (0 until server.requestCount)
                .map { server.takeRequest(0, TimeUnit.SECONDS)!! }
                .filter { it.method == "PROPFIND" }
            assertTrue(propfinds.isNotEmpty())
            assertTrue(propfinds.all { it.getHeader("X-Requested-With") == "XMLHttpRequest" })
            assertTrue(
                propfinds.first { it.path == "/public.php/webdav" }
                    .getHeader("Authorization")!!
                    .startsWith("Basic "),
            )
        } finally {
            server.shutdown()
        }
    }

    @Test
    fun `webdav open streams bytes for a photo`() {
        val server = MockWebServer()
        server.dispatcher = davDispatcher(server)
        server.start()
        try {
            val source = WebDavSource(
                server.url("/s/TOKEN123").toString(),
                "hunter2",
                client = OkHttpClient.Builder()
                    .protocols(listOf(okhttp3.Protocol.HTTP_1_1))
                    .build(),
            )
            val bytes = kotlinx.coroutines.runBlocking {
                val ref = dev.riko.companion.pages.frame.PhotoRef(
                    server.url("/public.php/webdav/sunset.jpg").toString(), "sunset.jpg", 128L, 1L,
                )
                source.open(ref).use { it.readBytes() }
            }
            assertEquals(128, bytes.size)
        } finally {
            server.shutdown()
        }
    }

    @Test
    fun `webdav rejects non-share links`() {
        kotlin.runCatching { WebDavSource("https://cloud.example.com/apps/files", "") }
            .onSuccess { error("expected require() to fail") }
            .onFailure { assertTrue(it.message!!.contains("share link")) }
    }

    // ── real decode: sampling + RGB_565 + corrupt file (native gfx) ──

    @GraphicsMode(GraphicsMode.Mode.NATIVE)
    @Config(qualifiers = "w960dp-h480dp-land-mdpi", sdk = [30])
    @Test
    fun `decode samples a big jpeg to near the view size`() {
        val jpeg = ByteArrayOutputStream().apply {
            Bitmap.createBitmap(2000, 1500, Bitmap.Config.ARGB_8888)
                .compress(Bitmap.CompressFormat.JPEG, 90, this)
        }.toByteArray()
        val bitmap = BitmapDecoder.decode(jpeg, 960, 480)
        assertNotNull(bitmap)
        // sample 2 -> ~1000x750 (Android's power-of-two subsampling)
        assertTrue("sampled width ${bitmap!!.width} must be near the view", bitmap.width <= 1000)
        assertTrue(bitmap.width >= 960)
        assertEquals(Bitmap.Config.RGB_565, bitmap.config)
    }

    @GraphicsMode(GraphicsMode.Mode.NATIVE)
    @Config(qualifiers = "w960dp-h480dp-land-mdpi", sdk = [30])
    @Test
    fun `corrupt file decodes to null instead of crashing`() {
        assertNull(BitmapDecoder.decode(ByteArray(0), 960, 480))
        assertNull(BitmapDecoder.decode("not an image at all".toByteArray(), 960, 480))
    }

    // ── credentials: Keystore store only, never plain prefs ──────

    @Test
    fun `frame passwords live in the secure store not plain prefs`() {
        Riko.init(app)
        Riko.secure.smbPassword = "Sup3rSecret!"
        Riko.secure.ncSharePassword = "NcPassw0rd"

        val plain = app.getSharedPreferences("riko_prefs", Context.MODE_PRIVATE)
        assertFalse(plain.all.values.any { it == "Sup3rSecret!" })
        assertFalse(plain.all.values.any { it == "NcPassw0rd" })
        // frame_* keys in plain prefs stay non-secret. (FrameSettings is
        // constructed on THIS test's prefs rather than Riko.frame: Robolectric
        // reuses static state across test classes, so the app-wide lazy may
        // still wrap a previous sandbox's SharedPreferences.)
        FrameSettings(dev.riko.companion.core.PrefsStore(plain)).smbUser = "riko"
        assertTrue(plain.all.keys.contains("frame_smb_user"))
        assertFalse(plain.all.values.any { it == "Sup3rSecret!" })

        // (EncryptedSharedPreferences flushes on a background executor, so we
        // assert the CONTRACT — value never in riko_prefs, round-trips back
        // out of the Keystore-backed store — not the raw file, same seam the
        // existing hub-key tests use.)
        assertEquals("Sup3rSecret!", Riko.secure.smbPassword)
        Riko.secure.smbPassword = ""
        Riko.secure.ncSharePassword = ""
    }

    @Test
    fun `factory never builds a source when nothing is configured`() {
        Riko.init(app)
        Riko.frame.sourceType = FrameSettings.SOURCE_NONE
        assertNull(SourceFactory.build(app, Riko.frame))
        // smb configured but host missing -> still null (no connection attempt)
        Riko.frame.sourceType = FrameSettings.SOURCE_SMB
        assertNull(SourceFactory.build(app, Riko.frame))
        Riko.frame.sourceType = FrameSettings.SOURCE_NONE
    }

    // ── Settings section: rows show STORED values (bindStoredText) ──

    @Test
    fun `frame settings rows show stored values not hints`() {
        Riko.init(app)
        Riko.frame.ncUrl = "https://cloud.example.com/s/ABC"
        Riko.frame.smbHost = "nasbox"
        Riko.frame.intervalSeconds = 45
        Riko.frame.shuffle = false
        Riko.frame.nightEnabled = true
        Riko.frame.nightStartHour = 22
        Riko.frame.nightEndHour = 6
        Riko.secure.smbPassword = "p@ss"

        val activity = org.robolectric.Robolectric.buildActivity(SettingsActivity::class.java)
            .setup().get()
        activity.openSection(SettingsRegistry.sections.first { it.id == "frame" })
        activity.supportFragmentManager.executePendingTransactions()
        val fragment = activity.supportFragmentManager
            .findFragmentById(R.id.settingsContainer) as androidx.preference.PreferenceFragmentCompat

        val nc = fragment.findPreference<androidx.preference.EditTextPreference>("frame_nc_share_url")!!
        assertEquals("https://cloud.example.com/s/ABC", nc.summary)
        assertEquals("https://cloud.example.com/s/ABC", nc.text) // dialog pre-filled

        val host = fragment.findPreference<androidx.preference.EditTextPreference>("frame_smb_host")!!
        assertEquals("nasbox", host.summary)

        val interval = fragment.findPreference<androidx.preference.EditTextPreference>("frame_interval")!!
        assertEquals("45", interval.summary)

        assertFalse(fragment.findPreference<androidx.preference.SwitchPreferenceCompat>("frame_shuffle")!!.isChecked)
        assertTrue(fragment.findPreference<androidx.preference.SwitchPreferenceCompat>("frame_night_enabled")!!.isChecked)
        assertEquals("22:00", fragment.findPreference<androidx.preference.ListPreference>("frame_night_start_hour")!!.summary)
        assertEquals("06:00", fragment.findPreference<androidx.preference.ListPreference>("frame_night_end_hour")!!.summary)

        // secret rows: set/unset label only, never the value, never pre-filled
        val pass = fragment.findPreference<androidx.preference.EditTextPreference>("frame_smb_password")!!
        assertEquals(app.getString(R.string.secret_set), pass.summary)
        assertEquals("", pass.text)

        Riko.frame.sourceType = FrameSettings.SOURCE_NONE
        Riko.secure.smbPassword = ""
    }

    // ── lifecycle gating: no decode while hidden ─────────────────

    @Test
    fun `kiosk activity gates frame decoding on page visibility`() {
        Riko.init(app)
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = "off"
        FrameController.resetForTest()

        val activity = org.robolectric.Robolectric.buildActivity(dev.riko.companion.KioskActivity::class.java)
            .setup().get()
        val dm = activity.resources.displayMetrics
        fun layout() {
            val specW = android.view.View.MeasureSpec.makeMeasureSpec(dm.widthPixels, android.view.View.MeasureSpec.EXACTLY)
            val specH = android.view.View.MeasureSpec.makeMeasureSpec(dm.heightPixels, android.view.View.MeasureSpec.EXACTLY)
            activity.window.decorView.measure(specW, specH)
            activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
            org.robolectric.Shadows.shadowOf(android.os.Looper.getMainLooper()).idle()
        }
        val pager = activity.findViewById<androidx.viewpager2.widget.ViewPager2>(R.id.pager)
        layout()
        // start page (0) = dashboard 1 (HOME1): the frame must not decode
        assertFalse("frame hidden on the start page", FrameController.decodingAllowed())

        val frameIdx = activity.pagerPages.indexOfFirst { it.id == "frame" }
        pager.setCurrentItem(frameIdx, false) // the frame page
        layout()
        assertTrue("frame visible on its own page", FrameController.decodingAllowed())

        pager.setCurrentItem(0, false)
        layout()
        assertFalse("frame hidden again when swiped away", FrameController.decodingAllowed())

        // night blanking wins over visibility
        pager.setCurrentItem(frameIdx, false)
        layout()
        FrameController.requestBlank(true)
        assertFalse(FrameController.decodingAllowed())
        FrameController.requestBlank(false)

        activity.finish()
        FrameController.resetForTest()
    }

    @Test
    fun `controller blocks decoding while hidden or blanked`() {
        FrameController.resetForTest()
        assertFalse(FrameController.decodingAllowed())
        FrameController.frameVisible = true
        assertTrue(FrameController.decodingAllowed())
        var fired: Boolean? = null
        FrameController.blankListener = { fired = it }
        FrameController.requestBlank(true)
        assertFalse(FrameController.decodingAllowed())
        assertEquals(true, fired)
        FrameController.frameVisible = false
        // idle screen (A5): visible flag false, but decoding still allowed
        FrameController.requestBlank(false)
        FrameController.idleScreen = true
        assertTrue(FrameController.decodingAllowed())
        FrameController.resetForTest()
        assertFalse(FrameController.decodingAllowed())
    }
}
