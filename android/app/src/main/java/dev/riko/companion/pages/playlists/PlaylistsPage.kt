package dev.riko.companion.pages.playlists

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Rect
import android.os.SystemClock
import android.text.TextUtils
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.RecyclerView
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.ClientId
import dev.riko.companion.databinding.PagePlaylistsBinding
import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.MaPlaylist
import dev.riko.companion.hub.MaResult
import dev.riko.companion.pages.PageHost
import dev.riko.companion.pages.PageRegistry
import dev.riko.companion.pages.dashboard.decodeSampled
import dev.riko.companion.pages.dashboard.dp
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Everything the Playlists page asks of the hub. Blocking calls: the page
 * runs every one inside `withContext(Dispatchers.IO)` — open, read AND
 * decode (a cover is never read or decoded on main).
 */
interface PlaylistsFetcher {
    /** The owner's Music Assistant FAVOURITE playlists (hub-cached ~2 min). */
    fun playlists(): List<MaPlaylist>

    /** The playlist's cover, downsampled to at most [maxPx] and RGB_565
     *  (null = none). Throws on fetch failure (the page counts those). */
    fun cover(playlist: MaPlaylist, maxPx: Int): Bitmap?

    /** Play [playlist] on this Show's own MA player; the hub's `{ok, line}`. */
    fun play(playlist: MaPlaylist, shuffle: Boolean): MaResult
}

class HubPlaylistsFetcher : PlaylistsFetcher {
    private fun hub(): HubClient = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }

    override fun playlists(): List<MaPlaylist> = hub().maPlaylists(favorite = true)

    override fun cover(playlist: MaPlaylist, maxPx: Int): Bitmap? {
        if (!playlist.hasImage) return null
        val bytes = hub().fetchImage(playlist.imagePath)
        return decodeSampled(bytes, maxPx, rgb565 = true)
            ?: throw IllegalStateException("cover not decodable (${bytes.size} bytes)")
    }

    override fun play(playlist: MaPlaylist, shuffle: Boolean): MaResult =
        hub().maPlay(playlist.id, shuffle, ClientId.ensure(Riko.settings))
}

/**
 * MA3 Playlists page (docs/MUSIC_ASSISTANT.md "MA3 Android"): the owner's
 * favourite Music Assistant playlists as a cover grid; a tap plays one on
 * this Show at once, started shuffled or not per the remembered switch.
 *
 * Kiosk rules: the page root never scrolls (only the grid, a RecyclerView);
 * the grid fills the content column down to the dots row but keeps clear of
 * the floating mic/gear; the loop runs only while attached AND visible
 * (refresh on open, then every 5 min); covers are fetched + decoded on IO,
 * downsampled RGB_565, kept only for bound cells and recycled when a cell
 * is recycled.
 */
class PlaylistsPage internal constructor(
    val binding: PagePlaylistsBinding,
    private val host: PageHost,
    private val fetcher: PlaylistsFetcher,
    private val visibility: () -> Boolean,
    private val refreshMs: Long = REFRESH_MS,
    private val retryMs: Long = RETRY_MS,
    /** Loop tick (the visibility check); tests shorten it. */
    private val tickMs: Long = 500L,
    private val shuffleGet: () -> Boolean = { Riko.settings.playlistShuffle },
    private val shuffleSet: (Boolean) -> Unit = { Riko.settings.playlistShuffle = it },
    /** Debounce for grid span/padding reactions (tests shorten it). */
    private val layoutSettleMs: Long = 120L,
) {
    private val ctx: Context = binding.root.context
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var loopScope: CoroutineScope? = null

    /** The list on screen (empty until the first successful fetch). */
    var items: List<MaPlaylist> = emptyList()
        private set

    /** Last list-fetch error text (null = last fetch fine). */
    var errorText: String? = null
        private set

    private var lastFetchMs = -1L
    private var wasVisible = false
    private var fetching = false
    private var playingId: String? = null
    private var lastLoggedListError = ""
    private val loggedCoverIds = HashSet<String>()
    private var coverFailures = 0
    private var coverStatus: String? = null
    private var actionStatus: String? = null

    /** Grid cell edge in px (cover decode target); set on grid layout. */
    internal var cellPx = 0
        private set

    /**
     * Cell HEIGHT in px chosen from the settled grid geometry (0 = not yet
     * known: cells stay square). See [cellHeightFor].
     */
    internal var cellHeightPx = 0
        private set

    private val applyStableLayout = Runnable { applyStableLayout() }

    private val adapter = Adapter()

    init {
        val shuffle = binding.playlistsShuffle
        shuffle.isChecked = shuffleGet()
        shuffle.setOnCheckedChangeListener { _, on -> shuffleSet(on) }

        val grid = binding.playlistsGrid
        grid.layoutManager = GridLayoutManager(ctx, 3)
        grid.setHasFixedSize(true)
        // Span + chrome padding must react only to QUIESCENT geometry: while
        // the pager settles a swipe it re-measures every page at a run of
        // transient widths, and reacting to each (a padding change dirties
        // the pager again through the grid's requestLayout) restarts the
        // settle — on Robolectric it never terminates, on a real device it
        // flickers forever. Debounce: act ~120 ms after the LAST layout
        // pass, i.e. when the pager has actually stopped moving; both
        // adjustments are idempotent pure functions of the current rects, so
        // the settled pass converges in one shot and stops re-scheduling.
        val box = binding.playlistsGridBox
        box.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            box.removeCallbacks(applyStableLayout)
            box.postDelayed(applyStableLayout, layoutSettleMs)
        }
        renderMessage()

        binding.root.addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(v: View) {
                if (grid.adapter == null) grid.adapter = adapter
                startLoop()
            }

            override fun onViewDetachedFromWindow(v: View) {
                loopScope?.cancel()
                loopScope = null
                wasVisible = false
                // Offscreen: drop every bound cell (and its cover bitmap).
                grid.adapter = null
            }
        })
    }

    fun stop() {
        loopScope?.cancel()
        scope.cancel()
        binding.playlistsGrid.adapter = null
    }

    companion object {
        const val REFRESH_MS = 5 * 60_000L
        const val RETRY_MS = 30_000L
        private const val TAG = "Riko.music"

        /** Consecutive cover failures before the header says so. */
        const val COVER_FAILS_FOR_STATUS = 3

        /** Test seam: the fetcher the real page gets. */
        @JvmStatic
        internal var fetcherFactory: (Context) -> PlaylistsFetcher = { HubPlaylistsFetcher() }

        /**
         * Test seam: where hub/cover I/O runs. Always [Dispatchers.IO] in the
         * app; layout tests use an inline dispatcher so a real IO thread can't
         * lose the race against Robolectric's virtual clock under suite load.
         */
        @JvmStatic
        internal var ioDispatcher: CoroutineDispatcher = Dispatchers.IO

        fun create(host: PageHost, parent: ViewGroup): View {
            val ctx = parent.context
            val binding = PagePlaylistsBinding.inflate(LayoutInflater.from(ctx), parent, false)
            return PlaylistsPage(
                binding,
                host,
                fetcherFactory(ctx.applicationContext),
                visibility = { host.pageVisible(PageRegistry.PLAYLISTS) },
            ).binding.root
        }

        /** Grid columns for a grid [widthPx] wide: ~110 dp cells, never < 96 dp. */
        internal fun spanFor(widthPx: Int, density: Float): Int {
            val target = (110 * density).toInt().coerceAtLeast(1)
            return (widthPx / target).coerceIn(1, 8)
        }

        /** Margin around every cell (dp): 6 dp between neighbours. */
        const val CELL_MARGIN_DP = 3

        /** Preferred minimum cell edge (kiosk touch target). */
        const val MIN_CELL_DP = 96

        /** Hard floor when [MIN_CELL_DP] can't fit two full rows. */
        const val FLOOR_CELL_DP = 48

        /**
         * Cell height for [count] items in [span] columns, [cellW] px wide,
         * in a viewport [availH] px tall (padding already removed), every
         * cell with [marginPx] on each side. Pure + idempotent.
         *
         * Rows shown whole = as many as fit at >= 96 dp, but at least TWO
         * whenever two are needed and two still fit at >= 48 dp (the Show:
         * 7 favourites = 2 rows of 4, both complete with names); the cell
         * is then min(width-derived, availH / rows - margins), so the
         * visible rows end exactly at the viewport's bottom and anything
         * beyond scrolls inside the grid.
         */
        internal fun cellHeightFor(
            count: Int,
            span: Int,
            cellW: Int,
            availH: Int,
            marginPx: Int,
            density: Float,
        ): Int {
            if (cellW <= 0 || availH <= 0) return cellW.coerceAtLeast(0)
            val rowsNeeded = ((count.coerceAtLeast(1) + span - 1) / span).coerceAtLeast(1)
            val minPx = (MIN_CELL_DP * density).toInt()
            val floorPx = (FLOOR_CELL_DP * density).toInt()
            val fit96 = availH / (minPx + 2 * marginPx)
            val rows = when {
                fit96 >= 2 -> minOf(rowsNeeded, fit96)
                rowsNeeded >= 2 && availH / 2 - 2 * marginPx >= floorPx -> 2
                else -> 1
            }
            val fitted = availH / rows - 2 * marginPx
            return minOf(cellW, fitted).coerceAtLeast(minOf(cellW, floorPx))
        }
    }

    // ── loop ────────────────────────────────────────────────

    private fun startLoop() {
        if (loopScope?.isActive == true) return
        loopScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
            .also { it.launch { loop() } }
    }

    private suspend fun loop() {
        while (currentCoroutineContext().isActive) {
            val vis = visibility()
            if (vis) {
                val now = SystemClock.elapsedRealtime()
                val every = if (errorText != null) retryMs else refreshMs
                // Refresh when the page is OPENED, then on the interval.
                if (!wasVisible || lastFetchMs < 0 || now - lastFetchMs >= every) refresh()
            }
            wasVisible = vis
            delay(tickMs)
        }
    }

    internal suspend fun refresh() {
        if (fetching) return
        fetching = true
        lastFetchMs = SystemClock.elapsedRealtime()
        if (items.isEmpty() && errorText == null) renderMessage()
        val r = withContext(ioDispatcher) { runCatching { fetcher.playlists() } }
        fetching = false
        r.onSuccess { list ->
            errorText = null
            lastLoggedListError = ""
            if (list != items) {
                items = list
                adapter.notifyDataSetChanged()
            }
        }.onFailure { e ->
            errorText = listError(e)
            val sig = "${e.javaClass.simpleName}: ${e.message}"
            if (sig != lastLoggedListError) { // once per distinct failure, never per poll
                lastLoggedListError = sig
                Log.w(TAG, "playlists fetch failed: $sig")
            }
        }
        renderMessage()
        renderStatus()
    }

    private fun listError(e: Throwable): String = when {
        e is HubException && e.kind == HubErrorKind.NOT_FOUND -> ctx.getString(R.string.playlists_hub_old)
        e is HubException -> ctx.getString(R.string.playlists_error, e.chipText())
        else -> ctx.getString(R.string.playlists_error, ctx.getString(R.string.frame_error))
    }

    // ── rendering ───────────────────────────────────────────

    private fun renderMessage() {
        val msg = binding.playlistsMessage
        val text = when {
            items.isNotEmpty() -> null
            errorText != null -> errorText
            lastFetchMs < 0 || fetching -> ctx.getString(R.string.playlists_loading)
            else -> ctx.getString(R.string.playlists_empty)
        }
        if (text == null) {
            msg.visibility = View.GONE
        } else {
            msg.text = text
            msg.visibility = View.VISIBLE
        }
    }

    /** Header line: the last tap's answer, else a refresh/cover problem. */
    private fun renderStatus() {
        val text = actionStatus
            ?: errorText?.takeIf { items.isNotEmpty() }
            ?: coverStatus
            ?: ""
        if (binding.playlistsStatus.text.toString() != text) binding.playlistsStatus.text = text
    }

    /**
     * The debounced reaction to a settled layout (see the listener above).
     * Idempotent: when span AND padding already match the current rects it
     * touches nothing and schedules no further pass — that is what ends the
     * relayout chain.
     */
    internal fun applyStableLayout() {
        val grid = binding.playlistsGrid
        val box = binding.playlistsGridBox
        if (box.width <= 0 || grid.width <= 0 || grid.height <= 0) return
        val density = ctx.resources.displayMetrics.density
        val span = spanFor(box.width, density)
        val lm = grid.layoutManager as GridLayoutManager
        var dirty = false
        if (lm.spanCount != span) {
            // spanCount alone re-lays out (and re-measures every cell → the
            // 96 dp min holds even after the first frame). NOT
            // notifyDataSetChanged: a full invalidation recreates every cell.
            lm.spanCount = span
            dirty = true
        }
        val loc = IntArray(2).also { grid.getLocationInWindow(it) }
        val bottom = loc[1] + grid.height
        val right = loc[0] + grid.width
        val gap = ctx.dp(4)
        val tops = host.floatingChromeRects()
            .filter { it.left < right && it.right > loc[0] && it.bottom > loc[1] && it.top < bottom }
            .map { it.top }
        val need = if (tops.isEmpty()) 0 else (bottom - tops.min() + gap).coerceAtLeast(0)
        if (grid.paddingBottom != need) {
            grid.setPadding(0, 0, 0, need)
            dirty = true
        }
        // Cell size from the SETTLED viewport (grid height minus the chrome
        // band): width from the span, height = min(width, the height that
        // shows whole rows). A change re-measures only the bound cells.
        val margin = ctx.dp(CELL_MARGIN_DP)
        val cellW = box.width / span - 2 * margin
        val cellH = cellHeightFor(items.size, span, cellW, grid.height - need, margin, density)
        cellPx = maxOf(cellW, cellH) // cover decode target
        if (cellH != cellHeightPx) {
            cellHeightPx = cellH
            for (i in 0 until grid.childCount) (grid.getChildAt(i) as? Cell)?.fixedHeight = cellH
            dirty = true
        }
        if (dirty && binding.root.isAttachedToWindow) {
            box.removeCallbacks(applyStableLayout)
            box.postDelayed(applyStableLayout, layoutSettleMs)
        }
    }

    // ── actions ─────────────────────────────────────────────

    private fun onTap(p: MaPlaylist) {
        if (playingId != null) return // one start at a time (slow touch double-taps)
        playingId = p.id
        actionStatus = ctx.getString(R.string.playlists_starting, p.name)
        renderStatus()
        val shuffle = binding.playlistsShuffle.isChecked
        scope.launch {
            val r = withContext(ioDispatcher) { runCatching { fetcher.play(p, shuffle) } }
            playingId = null
            r.onSuccess { res ->
                val line = res.line.ifBlank { p.name }
                if (!res.ok) Log.w(TAG, "playlist ${p.id} play not confirmed: $line")
                actionStatus = line
                host.showChip(line)
            }.onFailure { e ->
                Log.w(TAG, "playlist ${p.id} play failed: ${e.javaClass.simpleName}: ${e.message}")
                val text = if (e is HubException) e.chipText() else ctx.getString(R.string.frame_error)
                actionStatus = text
                host.showChip(text)
            }
            renderStatus()
        }
    }

    private fun onCoverResult(p: MaPlaylist, error: Throwable?) {
        if (error == null) {
            coverFailures = 0
            if (coverStatus != null) {
                coverStatus = null
                renderStatus()
            }
            return
        }
        if (loggedCoverIds.add(p.id)) { // once per playlist
            Log.w(TAG, "playlist ${p.id} cover failed: ${error.javaClass.simpleName}: ${error.message}")
        }
        coverFailures++
        if (coverFailures >= COVER_FAILS_FOR_STATUS && coverStatus == null) {
            val why = if (error is HubException) error.chipText() else error.javaClass.simpleName
            coverStatus = ctx.getString(R.string.playlists_covers_failing, why)
            renderStatus()
        }
    }

    // ── grid ────────────────────────────────────────────────

    /** Square cell: cover + the name on a dark strip along its bottom. */
    private class Cell(context: Context) : FrameLayout(context) {
        val image = ImageView(context).apply {
            scaleType = ImageView.ScaleType.CENTER_CROP
        }
        val name = TextView(context).apply {
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
            setBackgroundColor(Color.parseColor("#B3000000"))
            val p = (6 * resources.displayMetrics.density).toInt()
            setPadding(p, p / 2, p, p / 2)
        }

        init {
            setBackgroundResource(R.drawable.bg_tile)
            clipToOutline = true
            isClickable = true
            isFocusable = true
            val ta = context.obtainStyledAttributes(intArrayOf(android.R.attr.selectableItemBackground))
            foreground = ta.getDrawable(0)
            ta.recycle()
            addView(image, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT))
            addView(
                name,
                LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT, Gravity.BOTTOM),
            )
        }

        /** Height from the page's settled geometry; 0 = square. */
        var fixedHeight = 0
            set(value) {
                if (field != value) {
                    field = value
                    requestLayout()
                }
            }

        override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
            // The grid's span sets the width; the height is the page's
            // whole-rows height (square until that is known).
            val h = if (fixedHeight > 0) {
                MeasureSpec.makeMeasureSpec(fixedHeight, MeasureSpec.EXACTLY)
            } else {
                widthMeasureSpec
            }
            super.onMeasure(widthMeasureSpec, h)
        }
    }

    private inner class Holder(val cell: Cell) : RecyclerView.ViewHolder(cell) {
        var boundId: String? = null
        var bitmap: Bitmap? = null
        var job: Job? = null

        fun clearCover() {
            job?.cancel()
            job = null
            cell.image.setImageResource(R.drawable.ic_tile_music)
            cell.image.scaleType = ImageView.ScaleType.CENTER
            bitmap?.recycle() // offscreen: give the pixels back at once
            bitmap = null
        }
    }

    private inner class Adapter : RecyclerView.Adapter<Holder>() {
        override fun getItemCount(): Int = items.size

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): Holder {
            val cell = Cell(parent.context)
            val m = ctx.dp(CELL_MARGIN_DP)
            cell.fixedHeight = cellHeightPx
            cell.layoutParams = RecyclerView.LayoutParams(
                RecyclerView.LayoutParams.MATCH_PARENT, RecyclerView.LayoutParams.WRAP_CONTENT,
            ).apply { setMargins(m, m, m, m) }
            return Holder(cell)
        }

        override fun onBindViewHolder(holder: Holder, position: Int) {
            val p = items[position]
            holder.cell.name.text = p.name
            holder.cell.contentDescription = p.name
            holder.cell.setOnClickListener { onTap(p) }
            holder.cell.fixedHeight = cellHeightPx
            // Same playlist re-bound (a relayout): keep the cover AND an
            // in-flight fetch — swapping the placeholder back in would
            // request another layout pass for nothing.
            if (holder.boundId == p.id && (holder.bitmap != null || holder.job != null)) return
            holder.clearCover()
            holder.boundId = p.id
            if (!p.hasImage) return
            val px = cellPx.coerceAtLeast(ctx.dp(MIN_CELL_DP))
            holder.job = scope.launch {
                val r = withContext(ioDispatcher) { runCatching { fetcher.cover(p, px) } }
                val bmp = r.getOrNull()
                if (holder.boundId != p.id || holder.job == null) {
                    bmp?.recycle() // rebound/recycled meanwhile
                    return@launch
                }
                holder.job = null
                onCoverResult(p, r.exceptionOrNull())
                if (bmp != null) {
                    holder.bitmap = bmp
                    holder.cell.image.scaleType = ImageView.ScaleType.CENTER_CROP
                    holder.cell.image.setImageBitmap(bmp)
                }
            }
        }

        override fun onViewRecycled(holder: Holder) {
            holder.clearCover()
            holder.boundId = null
        }
    }
}
