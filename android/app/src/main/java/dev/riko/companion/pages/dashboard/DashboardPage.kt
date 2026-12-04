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
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import dev.riko.companion.pages.HubStatus
import dev.riko.companion.pages.LongPress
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
    private val host: PageHost,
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

    /** The clock tile on THIS page (null when Settings put it elsewhere). */
    internal var clockTile: ClockTile? = null
        private set

    /**
     * HOME1: the clock tile's hub/persona status follows the host's
     * listeners while the page is attached. Kept as fields (one stable
     * reference each) so detach removes exactly what attach added — pages
     * are recycled by ViewPager2 and rebuilt by Settings.
     */
    private val connectionListener: (String) -> Unit = { renderStatus() }
    private val personaListener: (String) -> Unit = { renderStatus() }
    private var statusSubscribed = false

    /** DB1: the full-width info strip (replaced the Timers tile). */
    internal var strip: InfoStrip? = null
        private set
    /** The now-playing tile (DB2 tests read its progress bar). */
    internal var nowTile: NowPlayingTile? = null
        private set
    private var haContainer: LinearLayout? = null

    /**
     * A6c: floating-mic keep-out for bottom-row content (96 dp mic + 8 dp
     * clearance). MUST be declared before the `init` block below — Kotlin
     * runs initializers in declaration order, and a later `= true` here
     * silently overwrote what buildLayout() had computed.
     */
    private var micRight = true
    private var micInset = 0

    private var timersData: List<Timer>? = null
    private var timersError: String? = null

    /** DB1 strip state: last headlines (null = none/older hub), when they
     *  were asked for, and the lyrics of the current track. */
    private var headlinesData: dev.riko.companion.hub.Headlines? = null
    private var lastHeadlinesMs = -1L
    private var lyricsKey = ""
    private var lyricsLines: List<dev.riko.companion.hub.LyricLine>? = null
    private var lyricsFetching = ""
    private var inAppProgressUnwatch: (() -> Unit)? = null
    private var tickerFor: dev.riko.companion.hub.Headlines? = null

    /** DB2: first time a paused source with no known pause time was seen
     *  (keyed by track), for the 5-minute lyric hold. */
    private var idleSeenKey = ""
    private var idleSeenMs = -1L
    private var tickerLine = ""
    private var nowData: NowPlaying? = null
    private var nowError: String? = null
    private var haData: List<HaTile>? = null
    private var haError: String? = null
    private var lastRenderSig = ""
    private val pictureCache = HashMap<String, ByteArray>()

    private var lastFetchMs = -1L
    private var artFetching = ""

    /** MA2c: the last polled local/hub layers, so an in-app change (track
     *  skip, pause, new art) re-picks the source at once without a fetch. */
    private var lastLocal: LocalMedia? = null
    private var lastHub: SpotifyNow? = null
    private var lastNowFail: Throwable? = null
    private var inAppUnwatch: (() -> Unit)? = null

    /** MA3: the last players answer (null = none/older hub) and the MA
     *  layer picked from it; failures are logged once per distinct error. */
    internal var lastMaPlayers: dev.riko.companion.hub.MaPlayers? = null
        private set
    private var lastMa: MaNow? = null
    private var lastMaLogged = ""
    private var lastArtLogged = ""

    /** MA3: the open output picker (tests drive it). */
    internal var outputPicker: OutputPicker? = null
        private set

    private val needsStrip get() = TileLayout.STRIP in tiles
    private val needsNowTile get() = TileLayout.NOW_PLAYING in tiles

    /** Now-playing data feeds the tile AND the strip's lyrics. */
    private val needsNow get() = needsNowTile || needsStrip
    private val needsHa get() = TileLayout.HA in tiles

    init {
        // DB3 test seam: the pager's page view reaches its controller
        // (nothing reads view tags in this app).
        binding.root.tag = this
        buildLayout()
        binding.root.addOnAttachStateChangeListener(object : android.view.View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(v: android.view.View) {
                if (needsNow && inAppUnwatch == null) inAppUnwatch = fetcher.watchInApp(::onInAppChanged)
                if (needsNow && inAppProgressUnwatch == null) {
                    inAppProgressUnwatch = fetcher.watchInAppProgress(::onInAppProgress)
                }
                subscribeStatus()
                startLoop()
                renderDynamic() // clock/date correct the moment the page shows
            }

            override fun onViewDetachedFromWindow(v: android.view.View) {
                unsubscribeStatus()
                outputPicker?.dismiss()
                inAppUnwatch?.invoke()
                inAppUnwatch = null
                inAppProgressUnwatch?.invoke()
                inAppProgressUnwatch = null
                strip?.setRunning(false) // nothing animates off-screen
                nowTile?.setProgressRunning(false)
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

    /** HOME1: listen to the shell only while attached and only with a clock. */
    private fun subscribeStatus() {
        if (clockTile == null || statusSubscribed) return
        host.addConnectionListener(connectionListener)
        host.addPersonaListener(personaListener)
        statusSubscribed = true
        renderStatus() // catch up on anything that changed while detached
    }

    private fun unsubscribeStatus() {
        if (!statusSubscribed) return
        host.removeConnectionListener(connectionListener)
        host.removePersonaListener(personaListener)
        statusSubscribed = false
    }

    /** HOME1: "● hub: online · Riko" from the host's last-known state. */
    private fun renderStatus() {
        val tile = clockTile ?: return
        val persona = host.currentPersonaName()
        tile.renderStatus(HubStatus.line(ctx, host.currentConnection(), persona), persona)
    }

    fun stop() {
        unsubscribeStatus()
        outputPicker?.dismiss()
        inAppUnwatch?.invoke()
        inAppUnwatch = null
        inAppProgressUnwatch?.invoke()
        inAppProgressUnwatch = null
        strip?.release()
        nowTile?.setProgressRunning(false)
        loopScope?.cancel()
        scope.cancel()
    }

    companion object {
        /**
         * HOME1: the clock tile's date WITH the year, locale-aware
         * ("Thursday 4 December 2026" in en-GB, "Thursday, December 4, 2026"
         * in en-US) from the full-date skeleton.
         */
        internal fun dateLine(date: Date, locale: Locale = Locale.getDefault()): String =
            SimpleDateFormat(DateFormat.getBestDateTimePattern(locale, "EEEEdMMMMy"), locale).format(date)

        /** lastArtUrl marker: the tile shows the in-app player's bitmap. */
        private const val IN_APP_ART = "\u0000sendspin"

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

    /**
     * A6b device review: a no-scroll weighted GRID, not a stacked column.
     * Page 1 (clock + now playing + timers) = clock top-left, now playing
     * top-right, timers below; every row gets a height weight so the grid
     * fills the pager down to the dots bar (the old column ended at ~2/3 of
     * the screen and clipped the transport buttons). No ScrollView: a
     * ScrollView measures UNSPECIFIED, so the weights would collapse to
     * wrap-content and overflow — a kiosk dashboard must not need scrolling.
     * A6c (owner review of the A6b screenshots): the pager now fills the
     * content column down to the slim dots row and the mic floats at the
     * column's outer bottom corner, so ONLY the bottom grid row ends short
     * — it stops before the mic edge + 8 dp on the mic's side; the rows
     * above use the full width. The HA container is exempt as a whole
     * (its rows live inside it): [renderHa] insets the LAST HA row.
     */
    private fun buildLayout() {
        tiles = TileLayout.tilesForPage(
            TileLayout.parse(Riko.settings.dashboardTilePages, Riko.settings.dashboardPages),
            pageNumber,
        )
        // A6c: the floating mic's keep-out on the bottom row. UI2: the mic
        // floats in the SCREEN's bottom corner (8 dp edge margin), so the
        // row stops before mic edge + 8 dp clearance = 96 + 8 + 8 = 112 dp
        // from the column's mic-side edge.
        micRight = Riko.settings.avatarSide != dev.riko.companion.core.AppSettings.AVATAR_RIGHT
        micInset = ctx.dp(96) + ctx.dp(8) + ctx.dp(8)
        val column = binding.tileColumn
        val grid = TileLayout.gridForPage(tiles)
        for ((rowIdx, row) in grid.withIndex()) {
            val line = LinearLayout(ctx).apply { orientation = LinearLayout.HORIZONTAL }
            val rowLp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, row.weight,
            )
            if (row.fixedDp > 0) {
                // DB1: the strip's row has a FIXED height (no weight), so
                // nothing it shows can change the page's measured layout.
                rowLp.height = ctx.dp(row.fixedDp)
                rowLp.weight = 0f
            }
            if (rowIdx > 0) rowLp.topMargin = ctx.dp(10)
            val haRow = row.tiles == listOf(TileLayout.HA)
            // DB1: the strip spans the FULL width of row 1 (identical
            // edges): the floating mic hangs below the pager, beside the
            // dots row, so the strip needs no mic keep-out (the layout
            // tests prove the rects are disjoint at the Show's density).
            val stripRow = row.tiles == listOf(TileLayout.STRIP)
            if (rowIdx == grid.lastIndex && !haRow && !stripRow) {
                if (micRight) rowLp.marginEnd = micInset else rowLp.marginStart = micInset
            }
            column.addView(line, rowLp)
            for ((i, kind) in row.tiles.withIndex()) {
                val lp = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.MATCH_PARENT, 1f)
                if (i > 0) lp.marginStart = ctx.dp(10)
                line.addView(tileView(kind, paired = row.tiles.size > 1), lp)
            }
        }
        renderStrip()
        renderNow()
        renderHa()
    }

    /** A6c: floating-mic keep-out for the bottom grid row (see buildLayout). */
    private fun applyMicInset(lp: LinearLayout.LayoutParams): LinearLayout.LayoutParams =
        if (micRight) lp.apply { marginEnd = micInset } else lp.apply { marginStart = micInset }

    private fun tileView(kind: String, paired: Boolean): View = when (kind) {
        TileLayout.CLOCK -> ClockTile(ctx, if (paired) 44f else 52f) // HOME1: +4 sp into the freed heading space
            .also { tile ->
                clockTile = tile
                // HOME1: the old Home page's 1.5 s long-press → Settings
                // (PIN gate in the host) lives on the clock tile now. Only
                // this tile gets the listener; other tiles' taps are untouched.
                LongPress.install(tile.root) { host.openSettingsFromLongPress() }
                renderStatus()
            }.root

        TileLayout.NOW_PLAYING -> NowPlayingTile(ctx, { button -> onNowButton(button) }, { openOutputPicker() })
            .also { nowTile = it }.root

        TileLayout.STRIP -> InfoStrip(ctx, ::onStopTimer).also { strip = it }.root

        // HA tiles get added under a plain container in rows of two; the
        // container stretches so page 2 fills the screen (A6b review item 5).
        TileLayout.HA -> LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            haContainer = this
        }

        else -> View(ctx)
    }

    // ── poll loop ───────────────────────────────────────────

    private suspend fun loop() {
        var wasVisible = false
        while (currentCoroutineContext().isActive) {
            if (visibility()) {
                // Back from hidden: in-app changes were ignored meanwhile
                // (onInAppChanged / a poll finishing hidden), so re-pick the
                // source from the stored layers + the CURRENT in-app snapshot.
                if (!wasVisible && needsNow && lastFetchMs >= 0) recomputeNow()
                wasVisible = true
                strip?.setRunning(true)
                nowTile?.setProgressRunning(true)
                val nowMs = SystemClock.elapsedRealtime()
                if (lastFetchMs < 0 || nowMs - lastFetchMs >= pollMs()) refreshAll()
                // A poll that started visible can finish after the page hid
                // (IO hops); a hidden page renders nothing.
                if (visibility()) {
                    renderDynamic()
                } else {
                    wasVisible = false
                    strip?.setRunning(false)
                    nowTile?.setProgressRunning(false)
                }
                delay(min(1_000L, pollMs().coerceAtLeast(50L)))
            } else {
                wasVisible = false
                strip?.setRunning(false) // hidden: no marquee, no lyric schedule
                nowTile?.setProgressRunning(false)
                delay(500L)
            }
        }
    }

    private suspend fun refreshAll() {
        lastFetchMs = SystemClock.elapsedRealtime()
        val t = if (needsStrip) runCatching { withContext(Dispatchers.IO) { fetcher.timers() } } else null
        // DB1: headlines at most once per the hub's own refresh interval
        // (refresh_s, floor 60 s) — the hub re-reads feeds no faster.
        // DB2: while the last answer was unconfigured/empty/missing, retry
        // every 60 s instead, so feeds added on the hub show within a minute
        // (owner bug: the Show had seen configured:false and then waited a
        // full refresh_s before asking again).
        val hlDue = needsStrip && (
            lastHeadlinesMs < 0 ||
                SystemClock.elapsedRealtime() - lastHeadlinesMs >= headlinesIntervalMs(headlinesData)
            )
        if (hlDue) {
            lastHeadlinesMs = SystemClock.elapsedRealtime()
            withContext(Dispatchers.IO) { runCatching { fetcher.headlines() } }
                .onSuccess { headlinesData = it }
                .onFailure { e ->
                    android.util.Log.w("Riko.strip", "headlines failed: ${e.javaClass.simpleName}: ${e.message}")
                }
        }
        // MA2c: the two polled layers fail independently, and a playing
        // in-app player wins even while the hub is down.
        val n = if (needsNow) {
            withContext(Dispatchers.IO) {
                runCatching { fetcher.localMedia() } to runCatching { fetcher.spotifyNow() }
            }
        } else {
            null
        }
        // MA3: the hub's Music Assistant players (the tile's MA layer). Its
        // own failure never blanks the tile; it is logged once per error.
        val m = if (needsNow) withContext(Dispatchers.IO) { runCatching { fetcher.maPlayers() } } else null
        val h = if (needsHa) runCatching { withContext(Dispatchers.IO) { fetcher.haTiles() } } else null
        t?.onSuccess { timersData = it; timersError = null }
            ?.onFailure { timersError = shortError(it) }
        m?.onSuccess { players ->
            lastMaPlayers = players
            lastMa = maNowOf(players, fetcher.maOwnName())
            lastMaLogged = ""
        }?.onFailure { e ->
            lastMaPlayers = null
            lastMa = null
            val sig = "${e.javaClass.simpleName}: ${e.message}"
            if (sig != lastMaLogged) {
                lastMaLogged = sig
                android.util.Log.w("Riko.music", "music assistant players failed: $sig")
            }
        }
        if (n != null) {
            val (local, hub) = n
            lastLocal = local.getOrNull()
            lastHub = hub.getOrNull()
            lastNowFail = local.exceptionOrNull() ?: hub.exceptionOrNull()
            // The poll may finish after the page hid (MA3 added an IO hop):
            // keep the polled layers, but don't re-pick from the in-app
            // snapshot — a hidden page ignores in-app changes, and the loop
            // recomputes when the page is visible again.
            if (visibility()) recomputeNow()
        }
        h?.onSuccess { haData = it; haError = null }
            ?.onFailure { haError = shortError(it) }
    }

    /**
     * Pick the tile's source from the in-app snapshot (read now) and the
     * last polled local/hub layers. A poll failure shows its error unless
     * the in-app player owns the tile.
     */
    private fun recomputeNow() {
        val choice = chooseNowPlaying(lastLocal, lastHub, fetcher.inAppMedia(), lastMa)
        val fail = lastNowFail
        if (fail != null && choice.source != NowSource.SENDSPIN && choice.source != NowSource.MA) {
            nowError = shortError(fail)
        } else {
            nowData = choice
            nowError = null
        }
    }

    /** MA2c: in-app player changed (main thread, once per real change). */
    private fun onInAppChanged() {
        if (!needsNow || !visibility()) return // the next visible poll picks it up
        recomputeNow()
        renderNow()
        renderStrip()
    }

    /** DB1: a fresh in-app position anchor → re-sync the lyric schedule. */
    private fun onInAppProgress() {
        if (!visibility()) return
        if (nowData?.source != NowSource.SENDSPIN) return
        if (needsStrip) renderStrip()
        renderNowProgress() // DB2: the tile's progress bar follows the same anchor
    }

    private fun shortError(e: Throwable): String = when (e) {
        is HubException -> e.chipText()
        is HaOfflineException -> ctx.getString(R.string.dash_ha_offline)
        else -> ctx.getString(R.string.frame_error)
    }

    // ── rendering ───────────────────────────────────────────

    private fun renderDynamic() {
        val now = Date()
        clockTile?.render(DateFormat.getTimeFormat(ctx).format(now), dateLine(now))
        renderStrip()
        renderNow()
        renderHa()
    }

    /**
     * DB1 strip: timers chips (independent of the lane) + the lane's
     * priority — lyrics of the now-playing track (in-app Sendspin or a
     * remote MA player, with a position) > headlines > "No timers".
     */
    private fun renderStrip() {
        val s = strip ?: return
        val force = StripDebug.force
        val pending = if (force == StripDebug.EMPTY) emptyList() else visibleTimers(timersData.orEmpty())
        s.setTimers(pending, System.currentTimeMillis())
        val hl = when (force) {
            StripDebug.EMPTY -> null
            StripDebug.HEADLINES -> StripDebug.fakeHeadlines
            else -> headlinesData
        }
        val emptyLine = timersError ?: if (hl != null && !hl.configured) {
            ctx.getString(R.string.dash_no_timers) + " · " + ctx.getString(R.string.dash_strip_feeds_hint)
        } else {
            ctx.getString(R.string.dash_no_timers)
        }
        if (hl !== tickerFor) { // rebuild the one ticker line only on new data
            tickerFor = hl
            tickerLine = tickerText(hl?.items.orEmpty())
        }
        s.setHeadlines(tickerLine, emptyLine)
        if (force != null) {
            s.setLyrics(null, null)
            return
        }
        // Lyrics: which track, which clock.
        val d = nowData
        val (clock, ended) = sourceClock(d)
        val durationS = if (d?.source == NowSource.MA) lastMaPlayers?.byId(d.entityId)?.durationS ?: 0.0 else 0.0
        val key = if (d != null && d.title.isNotBlank() && (d.source == NowSource.SENDSPIN || d.source == NowSource.MA)) {
            "${d.title}\u0000${d.artist}"
        } else {
            ""
        }
        if (key != lyricsKey) {
            lyricsKey = key
            lyricsLines = null
            if (key.isNotEmpty() && d != null) fetchLyrics(key, d.title, d.artist, d.album, durationS)
        }
        val lines = lyricsLines?.takeIf { key.isNotEmpty() }
        // DB2 (owner bug: the last lyric stayed after the queue ended): lyrics
        // only while the source PLAYS; a pause holds the line for at most
        // LYRIC_PAUSE_HOLD_MS, and an ended source (own MA player idle,
        // disconnected, moved away) drops to headlines at once.
        val c = clock
        val allowed = c != null && lyricsAllowed(c.playing, ended, idleSince(key, c), SystemClock.elapsedRealtime())
        s.setLyrics(lines, if (lines.isNullOrEmpty() || !allowed) null else c)
    }

    /**
     * DB2: the now-playing source's position clock (null = no position)
     * and whether that source has ENDED: in-app = this Show's own MA player
     * reported idle/off (MA keeps the metadata after a queue ends); remote
     * MA = its state is no longer playing/paused.
     */
    private fun sourceClock(d: NowPlaying?): Pair<LyricClock?, Boolean> = when (d?.source) {
        NowSource.SENDSPIN -> fetcher.inAppLyricClock() to ownMaPlayerEnded(lastMaPlayers, fetcher.maOwnName())
        NowSource.MA -> {
            val p = lastMaPlayers?.byId(d.entityId)
            if (p == null) {
                null to false
            } else {
                maLyricClock(p, System.currentTimeMillis(), SystemClock.elapsedRealtime()) to !(p.playing || p.paused)
            }
        }
        else -> null to false
    }

    /** DB2: when the paused source stopped (clock's own stamp, else first seen). */
    private fun idleSince(key: String, c: LyricClock): Long {
        if (c.playing) {
            idleSeenKey = ""
            idleSeenMs = -1L
            return -1L
        }
        if (c.idleSinceMs >= 0) return c.idleSinceMs
        if (idleSeenKey != key || idleSeenMs < 0) {
            idleSeenKey = key
            idleSeenMs = SystemClock.elapsedRealtime()
        }
        return idleSeenMs
    }

    /**
     * DB2: the tile's song progress bar — in-app Sendspin (the DB1 progress
     * anchor) or a remote MA player (players route position/duration).
     * Hidden for sources without a position/duration (hub Spotify, local
     * sessions), when nothing plays, and once the source has ended.
     */
    private fun renderNowProgress() {
        val tile = nowTile ?: return
        StripDebug.fakeProgress?.let {
            tile.setProgressClock(it)
            return
        }
        val d = nowData
        if (nowError != null || d == null || d.source == NowSource.NONE) {
            tile.setProgressClock(null)
            return
        }
        val (clock, ended) = sourceClock(d)
        tile.setProgressClock(if (ended && clock?.playing != true) null else clock)
    }

    private fun fetchLyrics(key: String, title: String, artist: String, album: String, durationS: Double) {
        if (lyricsFetching == key) return
        lyricsFetching = key
        scope.launch {
            val r = withContext(Dispatchers.IO) { runCatching { fetcher.lyrics(title, artist, album, durationS) } }
            if (lyricsFetching == key) lyricsFetching = ""
            r.exceptionOrNull()?.let { e ->
                android.util.Log.w("Riko.strip", "lyrics failed: ${e.javaClass.simpleName}: ${e.message}")
            }
            if (lyricsKey != key) return@launch // track moved on meanwhile
            val ly = r.getOrNull()
            lyricsLines = if (ly != null && ly.usable) ly.synced else emptyList()
            if (visibility()) renderStrip()
        }
    }

    /** DB1: a chip tap stops that timer (hub cancel; ringing ones too). */
    private fun onStopTimer(t: Timer) {
        timersData = timersData?.filter { it.id != t.id } // optimistic
        renderStrip()
        scope.launch {
            val r = withContext(Dispatchers.IO) { runCatching { fetcher.cancelTimer(t.id) } }
            r.exceptionOrNull()?.let { e ->
                android.util.Log.w("Riko.strip", "stop timer ${t.id} failed: ${e.javaClass.simpleName}: ${e.message}")
                if (e is HubException) host.showChip(e.chipText())
            }
            lastFetchMs = 0L // pull the truth on the next tick
        }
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
                // A6b review item 3: plain idle wording + note placeholder,
                // device name small when the hub knows one. Never "Spotify"
                // with an error-looking art glyph.
                tile.renderIdle(data.idleDevice)
            }

            data.source == NowSource.SENDSPIN -> {
                tile.render(data)
                showInAppArt()
            }

            else -> {
                tile.render(data)
                loadArt(data.artUrl)
            }
        }
        renderNowProgress()
    }

    /**
     * MA2c: the in-app player's art is a decoded bitmap (no URL, no fetch).
     * Set it only when it changed; the marker in lastArtUrl makes a later
     * switch to a URL source reload its own art.
     */
    private fun showInAppArt() {
        val tile = nowTile ?: return
        val bmp = fetcher.inAppArt()
        if (tile.lastArtUrl == IN_APP_ART && tile.shownBitmap === bmp) return
        artFetching = ""
        tile.lastArtUrl = IN_APP_ART
        tile.setArt(bmp)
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
            val ma = url.startsWith("/api/music-assistant/")
            val res = withContext(Dispatchers.IO) {
                runCatching {
                    fetcher.fetchPicture(url)?.let { decodeSampled(it, ctx.dp(112), rgb565 = ma) }
                }
            }
            res.exceptionOrNull()?.let { e ->
                val sig = "${e.javaClass.simpleName}: ${e.message}"
                if (sig != lastArtLogged) { // once per distinct failure
                    lastArtLogged = sig
                    android.util.Log.w("Riko.music", "now-playing art failed: $sig")
                }
            }
            val bmp = res.getOrNull()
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
                // A6b: rows share the page height (weight) and every card
                // fills its row slice, so page 2 fills the screen like page 1.
                val rows = cards.chunked(2)
                rows.forEachIndexed { rowIdx, row ->
                    val line = LinearLayout(ctx).apply { orientation = LinearLayout.HORIZONTAL }
                    val rowLp = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f,
                    )
                    if (rowIdx > 0) rowLp.topMargin = ctx.dp(10)
                    // A6c: only the LAST HA row ends before the floating mic.
                    if (rowIdx == rows.lastIndex) applyMicInset(rowLp)
                    row.forEach { card ->
                        val lp = card.layoutParams as LinearLayout.LayoutParams
                        lp.width = 0
                        lp.height = LinearLayout.LayoutParams.MATCH_PARENT
                        lp.weight = 1f
                        lp.marginEnd = ctx.dp(8)
                        line.addView(card, lp)
                    }
                    if (row.size == 1) {
                        val lp = row[0].layoutParams as LinearLayout.LayoutParams
                        lp.width = LinearLayout.LayoutParams.MATCH_PARENT
                        lp.weight = 0f
                    }
                    container.addView(line, rowLp)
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
        // A6b review item 5: the pin-hint/error note FILLS page 2 (it used to
        // sit as a thin strip at the top with the whole screen empty below).
        // A6c: it IS the bottom row then — keep it out of the mic corner.
        container.addView(
            NoteTile(ctx, ctx.getString(R.string.dash_home_assistant), text).root,
            applyMicInset(
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f),
            ),
        )
    }

    private fun picPath(tile: HaTile): String? =
        (tile as? HaTile.Media)?.picturePath?.takeIf { it.isNotBlank() }

    // ── user actions (buttons) ──────────────────────────────

    private fun onNowButton(button: String) {
        val data = nowData ?: return
        scope.launch {
            val r = withContext(Dispatchers.IO) {
                runCatching {
                    if (data.controlsMa) {
                        // MA3: music moved to another MA player → hub control.
                        val action = maActionFor(button, data.playing) ?: return@runCatching
                        fetcher.maControl(data.entityId, action)
                    } else {
                        fetcher.controlNowPlaying(button, data.source, data.playing)
                    }
                    Unit
                }
            }
            r.exceptionOrNull()?.let { e ->
                android.util.Log.w("Riko.music", "tile $button (${data.source}) failed: ${e.javaClass.simpleName}: ${e.message}")
            }
            r.onFailure { nowError = shortError(it) }
            // In-app: no optimistic flip — the server's own state update
            // reaches the tile through watchInApp within a moment (truthful).
            if (r.isSuccess && button == "play_pause" && !data.controlsInApp && !data.controlsMa) {
                nowData = data.copy(playing = !data.playing) // optimistic until the next poll
            }
            lastFetchMs = 0L // pull the truth on the next tick
            renderNow()
        }
    }

    // ── MA3 output picker ──────────────────────────────────

    /** The MA entity playing what the tile shows (tick + transfer source). */
    private fun currentMaEntity(players: dev.riko.companion.hub.MaPlayers?): String {
        val data = nowData
        return when {
            data?.source == NowSource.MA -> data.entityId
            data?.source == NowSource.SENDSPIN ->
                players?.players?.firstOrNull { samePlayerName(it.name, fetcher.maOwnName()) }?.entityId.orEmpty()
            else -> players?.active.orEmpty()
        }
    }

    private fun openOutputPicker() {
        val tile = nowTile ?: return
        val picker = outputPicker ?: OutputPicker(tile.root, binding.root) { onOutputPicked(it) }
            .also { outputPicker = it }
        picker.showMessage(ctx.getString(R.string.output_loading))
        picker.show()
        scope.launch {
            val r = withContext(Dispatchers.IO) { runCatching { fetcher.maPlayers() } }
            if (!picker.isShowing) return@launch
            r.onSuccess { players ->
                if (players == null) {
                    picker.showMessage(ctx.getString(R.string.output_hub_old))
                } else {
                    lastMaPlayers = players
                    picker.showPlayers(players.players, currentMaEntity(players))
                }
            }.onFailure { e ->
                android.util.Log.w("Riko.music", "output picker players failed: ${e.javaClass.simpleName}: ${e.message}")
                val why = if (e is HubException) e.chipText() else ctx.getString(R.string.frame_error)
                picker.showMessage(ctx.getString(R.string.output_error, why))
            }
        }
    }

    private fun onOutputPicked(target: dev.riko.companion.hub.MaPlayer) {
        val from = currentMaEntity(lastMaPlayers)
        outputPicker?.dismiss()
        if (target.entityId == from) return // already playing there
        host.showChip(ctx.getString(R.string.output_moving, target.name))
        scope.launch {
            val r = withContext(Dispatchers.IO) {
                runCatching { fetcher.maTransfer(target.entityId, from.ifBlank { null }) }
            }
            r.onSuccess { res ->
                if (!res.ok) android.util.Log.w("Riko.music", "transfer to ${target.entityId} not confirmed: ${res.line}")
                host.showChip(res.line.ifBlank { ctx.getString(R.string.output_on, target.name) })
            }.onFailure { e ->
                android.util.Log.w("Riko.music", "transfer to ${target.entityId} failed: ${e.javaClass.simpleName}: ${e.message}")
                host.showChip(if (e is HubException) e.chipText() else ctx.getString(R.string.frame_error))
            }
            lastFetchMs = 0L // the tile follows the music on the next tick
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
