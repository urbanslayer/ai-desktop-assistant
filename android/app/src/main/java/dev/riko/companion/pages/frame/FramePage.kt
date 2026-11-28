package dev.riko.companion.pages.frame

import android.graphics.Bitmap
import android.view.LayoutInflater
import android.view.View
import android.widget.ImageView
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.databinding.PageFrameBinding
import dev.riko.companion.pages.PageHost
import java.io.File
import java.io.IOException
import java.util.Calendar
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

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
 */
class FramePage private constructor(
    private val binding: PageFrameBinding,
    host: PageHost,
) {

    private var playlist = FramePlaylist(emptyList(), shuffle = true)
    private var current: Bitmap? = null
    private var prefetch: Deferred<Bitmap?>? = null
    private var lastLoadOk = false
    private var lastRefresh = 0L
    private var sourceKind = FrameSettings.SOURCE_NONE
    private var source: PhotoSource? = null
    private var remote = false
    private var cache: DiskCache? = null
    private var scope: CoroutineScope? = null
    private var loop: Job? = null

    init {
        // "Show full screen as idle screen" — the A5 hook, reachable today:
        // A5 only needs to call FrameController.applyIdleScreen(true) later.
        binding.frameIdleButton.setOnClickListener { host.showFrameAsIdleScreen() }
        binding.root.addOnAttachStateChangeListener(
            object : View.OnAttachStateChangeListener {
                override fun onViewAttachedToWindow(v: View) = start()

                override fun onViewDetachedFromWindow(v: View) = stop()
            },
        )
    }

    private fun start() {
        if (loop != null) return
        val scope = CoroutineScope(Dispatchers.Main + Job())
        this.scope = scope
        loop = scope.launch { runLoop() }
    }

    private fun stop() {
        loop?.cancel()
        loop = null
        scope?.cancel()
        scope = null
        prefetch?.cancel()
        prefetch = null
        source?.close()
        source = null
        sourceKind = FrameSettings.SOURCE_NONE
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
            hideStatus()

            if (current == null) {
                val first = playlist.next() ?: continue
                val bitmap = load(first, binding.frameImage)
                if (bitmap != null) showImmediately(bitmap)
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
            prefetch = scope!!.async(Dispatchers.Default) { load(upcomingRef, binding.frameImage) }
            delay(Riko.frame.intervalSeconds * 1000L)
            if (!FrameController.decodingAllowed()) continue
            val upcoming = runCatching { prefetch?.await() }.getOrNull()
            prefetch = null
            if (upcoming != null) crossfade(upcoming)
        }
    }

    /**
     * Re-list the source when the kind changed or the refresh interval passed.
     * Returns true when a non-empty playlist is available afterwards
     * (a failed re-scan keeps the previous list, like PhotoFrame).
     */
    private suspend fun refreshIfNeeded(settings: FrameSettings): Boolean {
        val now = System.currentTimeMillis()
        val changed = settings.sourceType != sourceKind
        val expired = now - lastRefresh >= settings.refreshMinutes * 60_000L
        if (source != null && !changed && !expired) return !playlist.isEmpty()

        val built = runCatching { SourceFactory.build(binding.root.context, settings) }.getOrNull()
        source?.close()
        source = built
        sourceKind = settings.sourceType
        lastRefresh = now
        if (built == null) {
            playlist = FramePlaylist(emptyList(), settings.shuffle)
            return false
        }
        remote = SourceFactory.isRemote(settings)
        cache = if (remote) {
            DiskCache(File(binding.root.context.cacheDir, "frame_cache"), FrameSettings.CACHE_MAX_BYTES)
        } else {
            null
        }
        val photos = runCatching { built.list().sortedBy { it.name } }.getOrNull()
        if (photos == null) {
            // Failed re-scan: keep playing the last known list.
            return !playlist.isEmpty()
        }
        playlist = FramePlaylist(photos, settings.shuffle)
        releaseBitmaps()
        return !playlist.isEmpty()
    }

    private suspend fun load(ref: PhotoRef, view: ImageView): Bitmap? {
        val src = source ?: return null
        val bytes = try {
            if (remote) {
                val cache = cache ?: return null
                val key = cache.keyFor(ref)
                cache.read(key) ?: src.open(ref).use { it.readBytes() }.also { cache.write(key, it) }
            } else {
                src.open(ref).use { it.readBytes() }
            }
        } catch (e: IOException) {
            lastLoadOk = false
            return null
        } catch (e: Exception) {
            lastLoadOk = false
            return null
        }
        val bitmap = BitmapDecoder.decode(
            bytes,
            view.width.coerceAtLeast(1),
            view.height.coerceAtLeast(1),
        )
        lastLoadOk = bitmap != null
        return bitmap
    }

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

        fun create(host: PageHost, parent: android.view.ViewGroup): View =
            FramePage(
                PageFrameBinding.inflate(LayoutInflater.from(parent.context), parent, false),
                host,
            ).binding.root
    }
}
