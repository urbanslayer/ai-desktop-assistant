package dev.riko.companion.pages.dashboard

import android.os.SystemClock
import android.text.format.DateFormat
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.databinding.PageDashboardBinding
import dev.riko.companion.hub.HubException
import dev.riko.companion.hub.Timer
import dev.riko.companion.pages.PageHost
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.min

/**
 * A6 dashboard page (docs/ANDROID.md "Dashboard widgets"): a column of tiles
 * (clock / timers / now playing / Home Assistant — which ones is a Settings
 * choice) with its own poll loop that does NOTHING while the page is not the
 * visible one, exactly like the frame page's loop rule. Views only, no
 * Compose: this box has 1 GB of RAM.
 */
class DashboardPage internal constructor(
    val binding: PageDashboardBinding,
    val pageNumber: Int,
    host: PageHost,
    val fetcher: DashboardFetcher,
    val visibility: () -> Boolean,
    val pollMs: () -> Long,
) {
    private val ctx = binding.root.context
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)

    /** The poll loop lives with ATTACHMENT (ViewPager2 recycles offscreen
     *  pages); visibility gates the work inside it. */
    private var loopScope: CoroutineScope? = null

    /** The tile kinds on THIS page (Settings > Dashboard decides). */
    var tiles: List<String> = emptyList()
        private set

    private var clockTile: ClockTile? = null
    private var timersTile: TimersTile? = null
    private var nowTile: NowPlayingTile? = null
    private var haContainer: LinearLayout? = null

    private var timersData: List<Timer>? = null
    private var timersError: String? = null
    private var nowData: NowPlaying? = null
    private var nowError: String? = null
    private var haData: List<HaTile>? = null
    private var haError: String? = null
    private var lastRenderSig = ""
    private val pictureCache = HashMap<String, ByteArray>()

    private var lastFetchMs = -1L
    private var artFetching = ""

    private val needsTimers get() = TileLayout.TIMERS in tiles
    private val needsNow get() = TileLayout.NOW_PLAYING in tiles
    private val needsHa get() = TileLayout.HA in tiles

    init {
        buildLayout()
        binding.root.addOnAttachStateChangeListener(object : android.view.View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(v: android.view.View) {
                startLoop()
                renderDynamic() // clock/date correct the moment the page shows
            }

            override fun onViewDetachedFromWindow(v: android.view.View) {
                loopScope?.cancel()
                loopScope = null
            }
        })
    }

    private fun startLoop() {
        if (loopScope?.isActive == true) return
        loopScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
            .also { it.launch { loop() } }
    }

    fun stop() {
        loopScope?.cancel()
        scope.cancel()
    }

    companion object {
        fun create(host: PageHost, parent: ViewGroup, pageNumber: Int): View {
            val ctx = parent.context
            val binding = PageDashboardBinding.inflate(LayoutInflater.from(ctx), parent, false)
            return DashboardPage(
                binding,
                pageNumber,
                host,
                HubDashboardFetcher(ctx.applicationContext),
                visibility = { host.dashboardVisible(pageNumber) },
                pollMs = { Riko.settings.dashboardRefreshSeconds * 1000L },
            ).binding.root
        }
    }

    // ── layout ──────────────────────────────────────────────

    private fun buildLayout() {
        tiles = TileLayout.tilesForPage(
            TileLayout.parse(Riko.settings.dashboardTilePages, Riko.settings.dashboardPages),
            pageNumber,
        )
        val column = binding.tileColumn
        if (TileLayout.CLOCK in tiles) {
            clockTile = ClockTile(ctx).also { column.addView(it.root) }
        }
        if (TileLayout.NOW_PLAYING in tiles) {
            nowTile = NowPlayingTile(ctx) { button -> onNowButton(button) }
                .also { column.addView(it.root) }
        }
        if (TileLayout.TIMERS in tiles) {
            timersTile = TimersTile(ctx).also { column.addView(it.root) }
        }
        if (TileLayout.HA in tiles) {
            // Tiles get added under a plain container in rows of two.
            haContainer = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }
                .also { column.addView(it) }
        }
        renderTimers()
        renderNow()
        renderHa()
    }

    // ── poll loop ───────────────────────────────────────────

    private suspend fun loop() {
        while (currentCoroutineContext().isActive) {
            if (visibility()) {
                val nowMs = SystemClock.elapsedRealtime()
                if (lastFetchMs < 0 || nowMs - lastFetchMs >= pollMs()) refreshAll()
                renderDynamic()
                delay(min(1_000L, pollMs().coerceAtLeast(50L)))
            } else {
                delay(500L)
            }
        }
    }

    private suspend fun refreshAll() {
        lastFetchMs = SystemClock.elapsedRealtime()
        val t = if (needsTimers) runCatching { withContext(Dispatchers.IO) { fetcher.timers() } } else null
        val n = if (needsNow) runCatching {
            withContext(Dispatchers.IO) { chooseNowPlaying(fetcher.localMedia(), fetcher.spotifyNow()) }
        } else {
            null
        }
        val h = if (needsHa) runCatching { withContext(Dispatchers.IO) { fetcher.haTiles() } } else null
        t?.onSuccess { timersData = it; timersError = null }
            ?.onFailure { timersError = shortError(it) }
        n?.onSuccess { nowData = it; nowError = null }
            ?.onFailure { nowError = shortError(it) }
        h?.onSuccess { haData = it; haError = null }
            ?.onFailure { haError = shortError(it) }
    }

    private fun shortError(e: Throwable): String = when (e) {
        is HubException -> e.chipText()
        is HaOfflineException -> ctx.getString(R.string.dash_ha_offline)
        else -> ctx.getString(R.string.frame_error)
    }

    // ── rendering ───────────────────────────────────────────

    private fun renderDynamic() {
        clockTile?.render(
            DateFormat.getTimeFormat(ctx).format(Date()),
            SimpleDateFormat("EEEE, d MMMM", Locale.getDefault()).format(Date()),
        )
        renderTimers()
        renderNow()
        renderHa()
    }

    private fun renderTimers() {
        val tile = timersTile ?: return
        val error = timersError
        if (error != null) {
            tile.renderMessage(error)
            return
        }
        val data = timersData ?: return
        val now = System.currentTimeMillis()
        val rows = visibleTimers(data).map { timerLabel(it) to remainingText(it.dueAtMs, now) }
        if (rows.isEmpty()) tile.renderMessage(ctx.getString(R.string.dash_no_timers)) else tile.renderRows(rows)
    }

    private fun renderNow() {
        val tile = nowTile ?: return
        val error = nowError
        val data = nowData
        when {
            error != null -> tile.renderMessage(error)
            data == null -> {} // no fetch yet: keep the placeholder
            data.source == NowSource.NONE -> {
                tile.lastArtUrl = ""
                tile.setArt(null)
                tile.renderMessage(ctx.getString(R.string.dash_nothing_playing))
            }

            else -> {
                tile.render(data)
                loadArt(data.artUrl)
            }
        }
    }

    private fun loadArt(url: String) {
        val tile = nowTile ?: return
        if (url == tile.lastArtUrl || url == artFetching) return
        if (url.isBlank()) {
            tile.lastArtUrl = ""
            tile.setArt(null)
            return
        }
        artFetching = url
        scope.launch {
            val bmp = withContext(Dispatchers.IO) {
                runCatching {
                    fetcher.fetchPicture(url)?.let { decodeSampled(it, ctx.dp(112)) }
                }.getOrNull()
            }
            if (artFetching == url) {
                artFetching = ""
                tile.lastArtUrl = url
                tile.setArt(bmp)
            }
        }
    }

    private fun renderHa() {
        val container = haContainer ?: return
        val error = haError
        val data = haData
        when {
            error != null -> setHaNote(error)
            data.isNullOrEmpty() -> setHaNote(ctx.getString(R.string.dash_ha_pin_hint))
            else -> {
                val sig = data.joinToString("|") { "${it.entityId}:${it.stateText}:${pictureCache.containsKey(picPath(it))}" }
                if (sig == lastRenderSig) return
                lastRenderSig = sig
                container.removeAllViews()
                val cards = data.map { tile ->
                    HaTileView(ctx, tile, ::onHaAction, tile.let { t -> picPath(t).let { p -> pictureCache[p] } })
                        .root
                }
                cards.chunked(2).forEach { row ->
                    val line = LinearLayout(ctx).apply { orientation = LinearLayout.HORIZONTAL }
                    row.forEach { card ->
                        val lp = card.layoutParams as LinearLayout.LayoutParams
                        lp.width = 0
                        lp.weight = 1f
                        lp.marginEnd = ctx.dp(8)
                        line.addView(card, lp)
                    }
                    if (row.size == 1) {
                        val lp = row[0].layoutParams as LinearLayout.LayoutParams
                        lp.width = LinearLayout.LayoutParams.MATCH_PARENT
                        lp.weight = 0f
                    }
                    container.addView(line)
                }
                // Media tiles: fetch missing pictures, then re-render once.
                data.mapNotNull { picPath(it) }
                    .filter { it !in pictureCache }
                    .forEach { path ->
                        scope.launch {
                            val bytes = withContext(Dispatchers.IO) {
                                runCatching { fetcher.fetchPicture(path) }.getOrNull()
                            }
                            if (bytes != null && path !in pictureCache) {
                                pictureCache[path] = bytes
                                lastRenderSig = ""
                                renderHa()
                            }
                        }
                    }
            }
        }
    }

    private fun setHaNote(text: String) {
        val container = haContainer ?: return
        val sig = "note:$text"
        if (sig == lastRenderSig) return
        lastRenderSig = sig
        container.removeAllViews()
        container.addView(NoteTile(ctx, ctx.getString(R.string.dash_home_assistant), text).root)
    }

    private fun picPath(tile: HaTile): String? =
        (tile as? HaTile.Media)?.picturePath?.takeIf { it.isNotBlank() }

    // ── user actions (buttons) ──────────────────────────────

    private fun onNowButton(button: String) {
        val data = nowData ?: return
        val local = data.controlsLocal
        scope.launch {
            val r = withContext(Dispatchers.IO) { runCatching { fetcher.controlNowPlaying(button, local) } }
            r.onFailure { nowError = shortError(it) }
            if (r.isSuccess && button == "play_pause") {
                nowData = data.copy(playing = !data.playing) // optimistic until the next poll
            }
            lastFetchMs = 0L // pull the truth on the next tick
            renderNow()
        }
    }

    private fun onHaAction(entityId: String, action: String) {
        scope.launch {
            val r = withContext(Dispatchers.IO) { runCatching { fetcher.haAction(entityId, action) } }
            r.onSuccess { fresh ->
                haData = haData?.map { if (it.entityId == entityId) fresh else it }
                haError = null
            }.onFailure { haError = shortError(it) }
            lastRenderSig = ""
            renderHa()
        }
    }
}
