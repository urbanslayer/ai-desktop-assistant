package dev.riko.companion.pages.frame

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Color
import android.os.Looper
import android.view.View
import android.widget.FrameLayout
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.pages.PageHost
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.test.TestCoroutineScheduler
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.coroutines.test.StandardTestDispatcher
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/**
 * A5 fix tests for the SMB black-screen bug (owner report): the fetch +
 * DiskCache + decode pipeline must run OFF the main looper end to end — a
 * fake source whose InputStream throws when read on main must still produce
 * a visible bitmap; the source must rebuild when the CONFIG changes (not
 * only the kind); and when nothing ever loads, the page must show an error
 * status after consecutive failures and back off instead of spinning.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class FramePageThreadingTest {

    private val app: Context
        get() = ApplicationProvider.getApplicationContext()

    private val pngBytes: ByteArray by lazy {
        val bmp = Bitmap.createBitmap(64, 64, Bitmap.Config.ARGB_8888)
        bmp.eraseColor(Color.RED)
        ByteArrayOutputStream().also { bmp.compress(Bitmap.CompressFormat.PNG, 100, it) }.toByteArray()
    }

    private val builds = AtomicInteger(0)
    private val opens = AtomicInteger(0)
    private val lists = AtomicInteger(0)
    private val scheduler = TestCoroutineScheduler()
    private var lastView: View? = null
    private var lastPage: FramePage? = null

    private val host = object : PageHost {
        override fun openSettingsFromLongPress() {}
        override fun addPersonaListener(listener: (String) -> Unit) {}
        override fun addConnectionListener(listener: (String) -> Unit) {}
        override fun currentConnection() = "online"
        override fun currentPersonaName() = "Test"
    }

    @Before
    fun setUp() {
        Thread.setDefaultUncaughtExceptionHandler { t, e -> println("UNCAUGHT| $t| $e") }
        Dispatchers.setMain(StandardTestDispatcher(scheduler))
        Riko.init(app)
        FrameController.resetForTest()
        FrameController.frameVisible = true
        Riko.frame.sourceType = FrameSettings.SOURCE_SMB // factory is injected; fields feed the fingerprint
        Riko.frame.intervalSeconds = 3
        Riko.frame.refreshMinutes = 120
        Riko.frame.nightEnabled = false
        Riko.frame.smbPath = ""
        builds.set(0)
        opens.set(0)
        lists.set(0)
    }

    /** Inflates a FramePage at 960x480 and starts the loop explicitly. */
    private fun attachPage(failRead: Boolean): FramePage {
        val container = FrameLayout(app)
        val page = FramePage.createPage(
            host,
            container,
            { _, _ -> FakeSource(pngBytes, failRead) },
            { true },
        )
        lastView = page.binding.root
        lastPage = page
        page.binding.root.measure(
            View.MeasureSpec.makeMeasureSpec(960, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(480, View.MeasureSpec.EXACTLY),
        )
        page.binding.root.layout(0, 0, 960, 480)
        page.start()
        return page
    }

    @org.junit.After
    fun tearDown() {
        // Flake fix (A6b): the slideshow loop used to outlive the test — an
        // IO-thread hop handing its result back after Dispatchers.resetMain()
        // made TestMainDispatcher throw (the intermittent
        // "Dispatchers.Main is used after resetMain" in configChange...).
        // Stop the page first, then drain every queued resume on the test
        // scheduler + looper BEFORE resetting Main.
        lastPage?.stop()
        lastPage = null
        runCatching { scheduler.advanceUntilIdle() }
        shadowOf(Looper.getMainLooper()).idle()
        Dispatchers.resetMain()
    }

    /**
     * Advances the test Main scheduler in 250 ms virtual steps (real 10 ms
     * sleeps let the actual IO threads finish and hand results back); the
     * slideshow's delays ride on the same virtual clock.
     */
    private fun pumpUntil(virtualMs: Long, what: String, cond: () -> Boolean) {
        var pumped = 0L
        while (pumped < virtualMs) {
            scheduler.advanceTimeBy(250L)
            shadowOf(Looper.getMainLooper()).idle()
            pumped += 250L
            if (cond()) return
            Thread.sleep(10)
        }
        println(
            "PUMP-TIMEOUT| $what | builds=${builds.get()} lists=${lists.get()} opens=${opens.get()} " +
                "attached=${lastView?.isAttachedToWindow} window=${lastView?.windowVisibility}",
        )
        fail("timed out waiting for: $what")
    }

    /** Guards every read call; counters record build/list/open traffic. */
    private inner class FakeSource(
        private val bytes: ByteArray,
        private val failRead: Boolean,
    ) : PhotoSource {
        init { builds.incrementAndGet() }

        override suspend fun list(): List<PhotoRef> {
            lists.incrementAndGet()
            check(Looper.myLooper() != Looper.getMainLooper()) { "list() ran on main" }
            return listOf(PhotoRef("fake://a/1.png", "1.png", bytes.size.toLong(), 1L))
        }

        override suspend fun open(ref: PhotoRef): InputStream {
            opens.incrementAndGet()
            val delegate = ByteArrayInputStream(bytes)
            return object : InputStream() {
                private fun guard() {
                    if (Looper.myLooper() == Looper.getMainLooper()) {
                        throw IOException("NetworkOnMainThreadException-equivalent: read on main looper")
                    }
                    if (failRead) throw IOException("simulated share outage")
                }

                override fun read(): Int = guard().let { delegate.read() }

                override fun read(b: ByteArray, off: Int, len: Int): Int =
                    guard().let { delegate.read(b, off, len) }

                override fun available() = delegate.available()
                override fun close() = delegate.close()
            }
        }
    }

    @Test
    fun photosLoadEvenWhenReadingOnMainWouldThrow() {
        val binding = attachPage(failRead = false).binding
        pumpUntil(15_000, "first bitmap shown") { binding.frameImage.drawable != null }
        assertTrue("source was never opened", opens.get() >= 1)
        assertTrue("list ran on main (would have thrown)", lists.get() >= 1)
    }

    @Test
    fun configChangeRebuildsSourceWithoutWaitingForRefreshInterval() {
        val binding = attachPage(failRead = false).binding
        pumpUntil(15_000, "first bitmap") { binding.frameImage.drawable != null }
        val afterFirst = builds.get()
        assertEquals("rebuilt too often already", 1, afterFirst)

        // Owner picks a different SMB folder in the browser: same kind,
        // different path -> must rebuild NOW, not after refresh_minutes.
        Riko.frame.smbPath = "Galleries/Next"
        pumpUntil(30_000, "rebuild after config change") { builds.get() > afterFirst }

        // And a password change (epoch bump, no config field changed).
        val afterPath = builds.get()
        Riko.secure.smbPassword = "rotated-secret"
        pumpUntil(30_000, "rebuild after password change") { builds.get() > afterPath }
    }

    @Test
    fun firstPhotoFailuresSurfaceAStatusAndBackOff() {
        val binding = attachPage(failRead = true).binding
        pumpUntil(30_000, "error status after ${FramePage.FAILURES_BEFORE_STATUS} failures") {
            binding.frameStatus.visibility == View.VISIBLE &&
                opens.get() >= FramePage.FAILURES_BEFORE_STATUS
        }
        assertEquals(app.getString(R.string.frame_error), binding.frameStatus.text.toString())
        assertTrue(binding.frameImage.drawable == null)

        // Back-off: over the next 5 s of slideshow time at most one more
        // attempt may squeeze in (the delay after 3 failures is 8 s, not the
        // old silent 0 ms spin).
        val before = opens.get()
        scheduler.advanceTimeBy(250L)
        repeat(19) { scheduler.advanceTimeBy(250L); Thread.sleep(5) }
        assertTrue(
            "no back-off: $before -> ${opens.get()} attempts in 5 s",
            opens.get() - before <= 1,
        )
    }
}
