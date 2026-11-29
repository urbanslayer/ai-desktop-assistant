package dev.riko.companion.pages.frame

import android.content.Context
import android.graphics.Bitmap
import android.util.Log
import android.view.LayoutInflater
import android.view.View
import android.widget.ImageView
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.databinding.PageFrameBinding
import dev.riko.companion.pages.PageHost
import java.io.File
import java.util.Calendar
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * A4 photo-frame page — a port of the owner's PhotoFrame FrameActivity
 * slideshow into the kiosk pager (the shell keeps lifecycle/boot/service
 * ownership; FrameService/BootReceiver were deliberately NOT ported).
 *
 * Memory rule (docs/ANDROID.md "Photo frame page"): at most current + next
 * bitmaps exist, each decoded sampled to the view size in RGB_565
 * ([BitmapDecoder]); the outgoing bitmap is recycled the moment its crossfade
 * ends, and while the page is hidden NOTHING decodes and no bitmaps are held
 * — unless A5 presence has made the frame the idle screen ([FrameController]).
 *
 * The loop lives as long as the view is ATTACHED (ViewPager2 attaches current
 * ±1); actual work is gated on [FrameController.decodingAllowed] so adjacent
 * pages don't burn the memory budget next to the visible one.
 *
 * Threading (A5 SMB fix): the loop runs on [Dispatchers.Main] but EVERY byte
 * transfer (SmbSource/WebDavSource socket read, [DiskCache] file IO) and the
 * bitmap decode happen inside `withContext(Dispatchers.IO)` — reading the
 * jcifs socket on the main thread threw NetworkOnMainThreadException, which
 * the old silent `catch` turned into an eternal black screen. Failures are
 * now logged once per photo under tag `Riko.frame` and the FIRST photo shows
 * an error status after [FAILURES_BEFORE_STATUS] consecutive misses instead
 * of spinning invisibly.
 */
class FramePage internal constructor(
    val binding: PageFrameBinding,
    host: PageHost,
    private val buildSource: (Context, FrameSettings) -> PhotoSource?,
    private val remoteCheck: (FrameSettings) -> Boolean,
) {

    private var playlist = FramePlaylist(emptyList(), shuffle = true)
    private var current: Bitmap? = null
    private var prefetch: Deferred<Bitmap?>? = null
    private var lastLoadOk = false
    private var lastRefresh = 0L
    private var consecutiveFailures = 0
    private var sourceConfig = ""
    private var source: PhotoSource? = null
    private var remote = false
    private var cache: DiskCache? = null
    private var scope: CoroutineScope? = null
    private var loop: Job? = null

    init {
        // "Show full screen as idle screen" — the A5 hook, reachable today:
        // A5 only needs to call FrameController.applyIdleScreen(true) later.
        binding.frameIdleButton.setOnClickListener { host.showFrameAsIdleScreen() }
        // A6c: the floating mic owns the content column's OUTER bottom corner
        // (the photo may bleed under it, but a button may not hide under it)
        // — park the button in the opposite corner. The pages are rebuilt
        // when the side changes (KioskActivity.refreshPagesIfNeeded).
        val buttonLp = binding.frameIdleButton.layoutParams
            as android.widget.FrameLayout.LayoutParams
        buttonLp.gravity = android.view.Gravity.BOTTOM or
            if (Riko.settings.avatarSide == dev.riko.companion.core.AppSettings.AVATAR_RIGHT) {
                android.view.Gravity.END
            } else {
                android.view.Gravity.START
            }
        binding.frameIdleButton.layoutParams = buttonLp
        binding.root.addOnAttachStateChangeListener(
            object : View.OnAttachStateChangeListener {
                override fun onViewAttachedToWindow(v: View) = start()

                override fun onViewDetachedFromWindow(v: View) = stop()
            },
        )
    }

    internal fun start() {
        if (loop != null) return
        val scope = CoroutineScope(Dispatchers.Main + Job())
        this.scope = scope
        loop = scope.launch { runLoop() }
    }

    internal fun stop() {
        loop?.cancel()
        loop = null
        scope?.cancel()
        scope = null
        prefetch?.cancel()
        prefetch = null
        source?.close()
        source = null
        sourceConfig = ""
        consecutiveFailures = 0
        releaseBitmaps()
    }

    private suspend fun runLoop() {
        val view = binding.root
        while (true) {
            if (!FrameController.decodingAllowed()) {
                // Hidden page (or night-blanked idle screen): zero bitmaps,
                // zero downloads (docs/ANDROID.md A4 memory rule).
                releaseBitmaps()
                delay(500)
                continue
            }
            val settings = Riko.frame
            if (NightWindow.inWindow(
                    settings.nightEnabled,
                    settings.nightStartHour,
                    settings.nightEndHour,
                    Calendar.getInstance().get(Calendar.HOUR_OF_DAY),
                )
            ) {
                // PhotoFrame's sleep_* semantics: black screen, app keeps
                // running; any touch (KioskActivity) unblanks.
                FrameController.requestBlank(true)
                delay(60_000)
                continue
            }
            FrameController.requestBlank(false)

            val ready = refreshIfNeeded(settings)
            if (!ready) {
                showStatus(
                    if (settings.sourceType == FrameSettings.SOURCE_NONE) {
                        view.context.getString(R.string.frame_no_source)
                    } else {
                        view.context.getString(R.string.frame_empty)
                    },
                )
                delay(2000)
                continue
            }
            if (current != null && lastLoadOk) hideStatus()

            // ImageView size must be read on the main thread; the decode
            // sampling uses it inside load() on IO.
            val targetW = binding.frameImage.width.coerceAtLeast(1)
            val targetH = binding.frameImage.height.coerceAtLeast(1)

            if (current == null) {
                val first = playlist.next() ?: continue
                val bitmap = load(first, targetW, targetH)
                if (bitmap != null) {
                    consecutiveFailures = 0
                    showImmediately(bitmap)
                } else {
                    // Nothing has EVER shown: after a few tries say so on the
                    // screen (the black-without-status bug) and back off
                    // 2 s → 4 → 8 → … capped at 30 s.
                    consecutiveFailures += 1
                    if (consecutiveFailures >= FAILURES_BEFORE_STATUS) {
                        showStatus(view.context.getString(R.string.frame_error))
                    }
                    delay(
                        minOf(
                            BACKOFF_BASE_MS shl consecutiveFailures.coerceAtMost(MAX_BACKOFF_SHIFT),
                            BACKOFF_MAX_MS,
                        ),
                    )
                }
                continue
            }
            if (!lastLoadOk) {
                // Last photo failed (network down / corrupt): keep the screen
                // as-is and back off instead of spinning (PhotoFrame's shape).
                showStatus(view.context.getString(R.string.frame_error))
                recycleCurrent()
                delay(5000)
                continue
            }

            val upcomingRef = playlist.next() ?: continue
            // Prefetch + decode the next photo while this one shows, so the
            // crossfade never waits on a download (PhotoFrame's pipeline).
            prefetch = scope!!.async(Dispatchers.IO) { load(upcomingRef, targetW, targetH) }
            delay(Riko.frame.intervalSeconds * 1000L)
            if (!FrameController.decodingAllowed()) continue
            val upcoming = runCatching { prefetch?.await() }.getOrNull()
            prefetch = null
            if (upcoming != null) crossfade(upcoming)
        }
    }

    /**
     * Rebuild + re-list the source when its CONFIG changed (kind, folder,
     * host, url, tree — or a saved password, via the epoch counter) or the
     * refresh interval passed. A mere `sourceType` compare ignored folder
     * changes for frame_refresh_minutes; the browser sets the folder and
     * expects the next photo, not the next noon. Returns true when a
     * non-empty playlist is available afterwards (a failed re-scan keeps the
     * previous list, like PhotoFrame). Build + list run on [Dispatchers.IO]
     * — SMB/WebDAV enumeration is socket IO.
     */
    private suspend fun refreshIfNeeded(settings: FrameSettings): Boolean {
        val now = System.currentTimeMillis()
        val config = fingerprint(settings)
        val expired = now - lastRefresh >= settings.refreshMinutes * 60_000L
        if (source != null && config == sourceConfig && !expired) return !playlist.isEmpty()

        val built = withContext(Dispatchers.IO) {
            runCatching { buildSource(binding.root.context, settings) }
                .onFailure { Log.w(TAG, "frame source build failed: ${it.describe()}") }
                .getOrNull()
        }
        source?.close()
        source = built
        sourceConfig = config
        lastRefresh = now
        if (built == null) {
            playlist = FramePlaylist(emptyList(), settings.shuffle)
            return false
        }
        remote = remoteCheck(settings)
        cache = if (remote) {
            DiskCache(File(binding.root.context.cacheDir, "frame_cache"), FrameSettings.CACHE_MAX_BYTES)
        } else {
            null
        }
        val photos = withContext(Dispatchers.IO) {
            runCatching { built.list().sortedBy { it.name } }
                .onFailure { Log.w(TAG, "frame list failed (${sourceDesc(settings)}): ${it.describe()}") }
                .getOrNull()
        }
        if (photos == null) {
            // Failed re-scan: keep playing the last known list.
            return !playlist.isEmpty()
        }
        Log.i(TAG, "listed ${photos.size} photos (${sourceDesc(settings)})")
        playlist = FramePlaylist(photos, settings.shuffle)
        releaseBitmaps()
        return !playlist.isEmpty()
    }

    /**
     * Fetch + cache + decode, entirely on [Dispatchers.IO]. Only scalars in,
     * a finished Bitmap out — nothing touches the network or a file on the
     * main thread (NetworkOnMainThreadException was the black-screen bug).
     */
    private suspend fun load(ref: PhotoRef, targetW: Int, targetH: Int): Bitmap? =
        withContext(Dispatchers.IO) {
            val src = source ?: return@withContext null
            val bytes = try {
                if (remote) {
                    val cache = cache ?: return@withContext null
                    val key = cache.keyFor(ref)
                    cache.read(key) ?: src.open(ref).use { it.readBytes() }.also { cache.write(key, it) }
                } else {
                    src.open(ref).use { it.readBytes() }
                }
            } catch (e: Exception) {
                // One line per failed photo; class + message only, with both
                // source passwords masked out just in case a stack message
                // carries one (host/share/path are fine to show).
                Log.w(TAG, "frame load failed name=${ref.name}: ${sanitize(e.describe())}")
                lastLoadOk = false
                return@withContext null
            }
            val bitmap = BitmapDecoder.decode(bytes, targetW, targetH)
            lastLoadOk = bitmap != null
            if (bitmap != null) {
                Log.i(
                    TAG,
                    "frame loaded name=${ref.name} bytes=${bytes.size} " +
                        "bitmap=${bitmap.width}x${bitmap.height}",
                )
            } else {
                Log.w(TAG, "frame decode failed name=${ref.name} bytes=${bytes.size}")
            }
            bitmap
        }

    /**
     * Source identity for rebuild decisions: the config fields plus the
     * password-changed epoch — never a password, never a raw URL with one.
     */
    private fun fingerprint(s: FrameSettings): String = when (s.sourceType) {
        FrameSettings.SOURCE_SMB -> "smb|${s.smbHost}|${s.smbShare}|${s.smbPath}|${s.smbUser}|${s.smbDomain}|p${Riko.secure.passwordEpoch}"
        FrameSettings.SOURCE_NEXTCLOUD -> "nc|${s.ncUrl}|p${Riko.secure.passwordEpoch}"
        FrameSettings.SOURCE_LOCAL -> "local|${s.localTreeUri}"
        else -> "none"
    }

    /** Human description for logs: host/share/path only, no credentials. */
    private fun sourceDesc(s: FrameSettings): String = when (s.sourceType) {
        FrameSettings.SOURCE_SMB -> "smb://${s.smbHost}/${s.smbShare}/${s.smbPath}"
        FrameSettings.SOURCE_NEXTCLOUD -> "nextcloud host " +
            s.ncUrl.substringAfter("://", s.ncUrl).substringBefore('/')
        FrameSettings.SOURCE_LOCAL -> "local tree"
        else -> "none"
    }

    private fun sanitize(text: String): String {
        var out = text
        for (secret in listOf(Riko.secure.smbPassword, Riko.secure.ncSharePassword)) {
            if (secret.isNotEmpty()) out = out.replace(secret, "***")
        }
        return out
    }

    private fun Throwable.describe(): String =
        "${javaClass.simpleName}: ${message?.take(160) ?: "no message"}"

    private fun showImmediately(bitmap: Bitmap) {
        applyScaleType(bitmap)
        binding.frameImage.setImageBitmap(bitmap)
        current = bitmap
    }

    /** PhotoFrame's crossfade: old photo on top fading out, new underneath. */
    private fun crossfade(next: Bitmap) {
        val previous = current
        if (previous == null) {
            showImmediately(next)
            return
        }
        val ghost = binding.frameGhost
        ghost.setImageBitmap(previous)
        ghost.scaleType = binding.frameImage.scaleType
        ghost.visibility = View.VISIBLE
        ghost.alpha = 1f
        ghost.animate().alpha(0f).setDuration(CROSSFADE_MS).withEndAction {
            ghost.visibility = View.GONE
            ghost.setImageDrawable(null)
            previous.recycle() // A4: outgoing bitmap dies with its fade
        }.start()
        applyScaleType(next)
        binding.frameImage.setImageBitmap(next)
        current = next
    }

    /** PhotoFrame ScaleChooser semantics, decided per photo. */
    private fun applyScaleType(bitmap: Bitmap) {
        val settings = Riko.frame
        val view = binding.frameImage
        val fit = ScaleChooser.shouldFit(
            fit = settings.fit,
            mismatchedOnly = settings.fitMismatchedOnly,
            imageW = bitmap.width,
            imageH = bitmap.height,
            viewW = view.width,
            viewH = view.height,
        )
        view.scaleType = if (fit) ImageView.ScaleType.FIT_CENTER else ImageView.ScaleType.CENTER_CROP
        binding.frameGhost.scaleType = view.scaleType
    }

    private fun recycleCurrent() {
        binding.frameImage.setImageDrawable(null)
        current?.recycle()
        current = null
    }

    private fun releaseBitmaps() {
        prefetch?.cancel()
        prefetch = null
        recycleCurrent()
    }

    private fun showStatus(text: String) {
        binding.frameStatus.visibility = View.VISIBLE
        binding.frameStatus.text = text
    }

    private fun hideStatus() {
        binding.frameStatus.visibility = View.GONE
    }

    companion object {
        const val CROSSFADE_MS = 800L
        private const val TAG = "Riko.frame"

        /** Consecutive first-photo misses before the error status appears. */
        internal const val FAILURES_BEFORE_STATUS = 3
        private const val BACKOFF_BASE_MS = 1_000L
        private const val BACKOFF_MAX_MS = 30_000L
        private const val MAX_BACKOFF_SHIFT = 5

        fun create(
            host: PageHost,
            parent: android.view.ViewGroup,
            factory: (Context, FrameSettings) -> PhotoSource? = { c, s -> SourceFactory.build(c, s) },
            remote: (FrameSettings) -> Boolean = { s -> SourceFactory.isRemote(s) },
        ): View = createPage(host, parent, factory, remote).binding.root

        /** Same, handing back the controller (tests drive the lifecycle). */
        internal fun createPage(
            host: PageHost,
            parent: android.view.ViewGroup,
            factory: (Context, FrameSettings) -> PhotoSource?,
            remote: (FrameSettings) -> Boolean,
        ): FramePage =
            FramePage(
                PageFrameBinding.inflate(LayoutInflater.from(parent.context), parent, false),
                host,
                factory,
                remote,
            )
    }
}
