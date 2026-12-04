package dev.riko.companion.pages.dashboard

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Typeface
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.Switch
import android.widget.TextView
import androidx.appcompat.widget.AppCompatImageButton
import dev.riko.companion.R

internal fun Context.dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

private val MUTED = Color.parseColor("#99FFFFFF")
private val ACCENT = Color.parseColor("#FFB6C1FF")

/** One rounded card with a title line and a free body — every tile is one.
 *  HOME1: a null [title] = no heading at all (the clock tile). */
internal open class TileCard(context: Context, title: String?) {
    private val density = context.resources.displayMetrics.density

    val root = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        setBackgroundResource(R.drawable.bg_tile)
        setPadding(dp(14), dp(10), dp(14), dp(12))
    }

    private fun dp(v: Int): Int = (v * density).toInt()
    val titleView: TextView? = title?.let { t -> textView(context, 12f, MUTED).apply { text = t } }
    val body = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }

    init {
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT,
        )
        lp.bottomMargin = context.dp(10)
        lp.topMargin = context.dp(10)
        root.layoutParams = lp
        titleView?.let { root.addView(it) }
        root.addView(body)
    }

    fun clearBody() = body.removeAllViews()

    fun add(text: String, sizeSp: Float, color: Int = Color.WHITE, bold: Boolean = false): TextView {
        val tv = textView(root.context, sizeSp, color, bold)
        tv.text = text
        body.addView(tv)
        return tv
    }

    companion object {
        fun textView(context: Context, sizeSp: Float, color: Int, bold: Boolean = false): TextView =
            TextView(context).apply {
                setTextColor(color)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, sizeSp)
                if (bold) setTypeface(null, Typeface.BOLD)
                maxLines = 2
            }
    }
}

/**
 * Big clock + date line (with the year) + the HOME1 status line
 * ("● hub: online · Riko"); [render] is called from the page loop (1 s
 * tick), [renderStatus] from the host's connection/persona listeners.
 * HOME1 (owner): no "Clock" heading — the face is obvious — and the old
 * Home page's hub/persona line lives here. Every line is single-line,
 * MATCH_PARENT wide and ellipsized; the status line also has a FIXED
 * height, so a status/persona change only invalidates (never relayouts
 * the pager — the MA3 ViewPager2 relayout trap).
 */
internal class ClockTile(
    private val context: Context,
    /** A6b: half-width grid tiles use a smaller face than a full-width one. */
    timeSizeSp: Float = 46f,
) : TileCard(context, null) {
    internal val time = textView(context, timeSizeSp, Color.WHITE, bold = true)
    internal val date = textView(context, 14f, MUTED)
    internal val status = textView(context, 12f, MUTED)

    init {
        root.id = R.id.clockTile
        // HOME1: no heading any more — centre the face in the row-1 slot
        // instead of leaving the old title's gap at the top.
        root.gravity = Gravity.CENTER_VERTICAL
        time.id = R.id.clockTime
        date.id = R.id.clockDate
        status.id = R.id.clockStatus
        for (tv in listOf(time, date, status)) {
            tv.isSingleLine = true
            tv.maxLines = 1
            tv.ellipsize = android.text.TextUtils.TruncateAt.END
        }
        val full = { LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT) }
        body.addView(time, full())
        body.addView(date, full())
        // Fixed height = one measured line of the real glyph set (the dot
        // may come from a fallback font), so text swaps never relayout.
        status.text = SAMPLE_STATUS
        status.measure(
            View.MeasureSpec.makeMeasureSpec(0, View.MeasureSpec.UNSPECIFIED),
            View.MeasureSpec.makeMeasureSpec(0, View.MeasureSpec.UNSPECIFIED),
        )
        val statusLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, status.measuredHeight)
        statusLp.topMargin = context.dp(4)
        body.addView(status, statusLp)
        status.text = ""
    }

    /** 24-h clock per the device setting (DateFormat honours it). */
    fun render(timeText: CharSequence, dateText: CharSequence) {
        if (time.text.toString() != timeText.toString()) time.text = timeText
        if (date.text.toString() != dateText.toString()) date.text = dateText
    }

    /** HOME1: "● hub: online · Riko" — the persona name in the accent colour
     *  (as on the old Home page), the hub state muted. */
    fun renderStatus(line: String, persona: String) {
        val text: CharSequence = if (persona.isNotBlank() && line.endsWith(persona)) {
            android.text.SpannableString(line).apply {
                setSpan(
                    android.text.style.ForegroundColorSpan(ACCENT),
                    line.length - persona.length, line.length,
                    android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE,
                )
            }
        } else {
            line
        }
        if (status.text.toString() != line) status.text = text
    }

    private companion object {
        const val SAMPLE_STATUS = "\u25CF hub: online \u00B7 Riko Xg"
    }
}

/** Now-playing card: art, title/artist, prev/play-pause/next (A6 two layers). */
internal class NowPlayingTile(
    context: Context,
    private val onButton: (String) -> Unit,
    /** MA3: the output button (null = no button, e.g. older callers). */
    private val onOutput: ((View) -> Unit)? = null,
) : TileCard(context, context.getString(R.string.dash_now_playing)) {
    private val art = ImageView(context).apply {
        setImageResource(R.drawable.ic_tile_music)
        scaleType = ImageView.ScaleType.CENTER_CROP
    }
    private val title = textView(context, 15f, Color.WHITE).apply {
        ellipsize = android.text.TextUtils.TruncateAt.END
    }
    private val artist = textView(context, 12f, MUTED).apply {
        ellipsize = android.text.TextUtils.TruncateAt.END
        maxLines = 1
    }
    private val playPause: AppCompatImageButton

    /** MA3: opens the Music Assistant output picker (always enabled). */
    val outputButton: AppCompatImageButton?

    /** Transport buttons only (enabled/disabled with the source). */
    private val transport = mutableListOf<View>()

    /**
     * Transport button side for a row [avail] px wide holding [n] buttons:
     * 56 dp, shrinking to no less than 48 dp (shared by the controls row and
     * the DB2 height budget of the art row).
     */
    private fun buttonSide(avail: Int, n: Int = transport.size + (if (outputButton != null) 1 else 0)): Int {
        val k = n.coerceAtLeast(1)
        val gap = root.context.dp(4)
        return ((avail - gap * k) / k).coerceIn(root.context.dp(48), root.context.dp(56))
    }

    /**
     * Transport row (+ the MA3 output button at its far end). Buttons are
     * 56 dp, shrinking to no less than 48 dp when a narrow (phone) tile
     * can't fit four — never clipped.
     */
    private val controls = object : LinearLayout(context) {
        override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
            val avail = MeasureSpec.getSize(widthMeasureSpec)
            if (MeasureSpec.getMode(widthMeasureSpec) != MeasureSpec.UNSPECIFIED && avail > 0) {
                val buttons = (0 until childCount).map { getChildAt(it) }.filter { it is AppCompatImageButton }
                val side = buttonSide(avail, buttons.size)
                for (b in buttons) {
                    val lp = b.layoutParams as LayoutParams
                    if (lp.width != side) {
                        lp.width = side
                        lp.height = side
                    }
                }
            }
            super.onMeasure(widthMeasureSpec, heightMeasureSpec)
        }
    }.apply { orientation = LinearLayout.HORIZONTAL }

    // DB2 progress fields: declared BEFORE `init` (Kotlin runs initializers
    // in declaration order; init adds the bar to the body).
    /** DB2: thin song progress bar under the controls (tests read it). */
    internal val progressBar = SongProgressBar(context)

    /** DB2: the position anchor the bar follows (null = hidden). */
    internal var progressClock: LyricClock? = null
        private set

    /** DB2: page visible + attached — the 1 s tick may run. */
    private var progressRunning = false

    /** DB2: bar refreshes done by the tick (tests: proves it runs/stops). */
    internal var progressTicks = 0
        private set

    private val progressHandler = android.os.Handler(android.os.Looper.getMainLooper())
    private val progressTick = Runnable {
        progressTicks++
        drawProgress()
    }

    /**
     * DB2: follow [clock] (position + duration, extrapolated while it
     * plays); null or an unknown duration hides the bar. Cheap by design:
     * at most one pending postDelayed (1 s) while visible and playing, and
     * the bar only invalidates when its filled pixel width changes.
     */
    var lastArtUrl: String = ""

    /** The bitmap the art view shows now (null = placeholder). */
    var shownBitmap: Bitmap? = null
        private set

    init {
        // A6c: the grid reaches the dots row now, so the art/controls scale
        // up into the freed height (was 48 dp on the half-height A6b tile).
        val artMax = context.dp(72)
        val gapMax = context.dp(12)
        val artLp = LinearLayout.LayoutParams(artMax, artMax)
        artLp.marginEnd = gapMax
        // MA2c (phone portrait review): a narrow tile (half of a ~250 dp
        // column) left the 72 dp art + gap no width at all for the title.
        // The art takes at most 40 % of the row, so the text always shows.
        val top = object : LinearLayout(context) {
            override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
                val avail = MeasureSpec.getSize(widthMeasureSpec)
                if (MeasureSpec.getMode(widthMeasureSpec) != MeasureSpec.UNSPECIFIED && avail > 0) {
                    var side = minOf(artMax, (avail * 0.4f).toInt())
                    // DB2: the art also gives way in HEIGHT, so the transport
                    // row and the progress bar below it always fit a short
                    // tile (the Show's real 960x480 screen) instead of being
                    // clipped at the tile's bottom edge. The body hands this
                    // row everything left under the tile title (AT_MOST).
                    val hAvail = MeasureSpec.getSize(heightMeasureSpec)
                    if (MeasureSpec.getMode(heightMeasureSpec) != MeasureSpec.UNSPECIFIED && hAvail > 0) {
                        val reserve = buttonSide(avail) + context.dp(2) +
                            SongProgressBar.heightPx(context) + context.dp(BAR_GAP_DP)
                        side = minOf(side, (hAvail - reserve).coerceAtLeast(context.dp(24)))
                    }
                    val gap = minOf(gapMax, avail / 20)
                    if (artLp.width != side || artLp.marginEnd != gap) {
                        artLp.width = side
                        artLp.height = side
                        artLp.marginEnd = gap
                    }
                }
                super.onMeasure(widthMeasureSpec, heightMeasureSpec)
            }
        }.apply { orientation = LinearLayout.HORIZONTAL }
        top.addView(art, artLp)
        val texts = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        texts.addView(title)
        texts.addView(artist)
        top.addView(texts)
        body.addView(top)

        fun mkButton(icon: Int, cd: Int, button: String): AppCompatImageButton =
            AppCompatImageButton(context).apply {
                setImageResource(icon)
                contentDescription = context.getString(cd)
                setBackgroundColor(Color.TRANSPARENT)
                setOnClickListener { onButton(button) }
            }
        playPause = mkButton(R.drawable.ic_tile_play, R.string.cd_play_pause, "play_pause")
        val prev = mkButton(R.drawable.ic_tile_prev, R.string.cd_prev, "prev")
        val next = mkButton(R.drawable.ic_tile_next, R.string.cd_next, "next")
        for (b in listOf(prev, playPause, next)) {
            // A6b device review: 48 dp minimum touch target; A6c scales the
            // row up to 56 dp now that the tile owns the freed bottom band.
            val lp = LinearLayout.LayoutParams(context.dp(56), context.dp(56))
            lp.topMargin = context.dp(2)
            lp.marginEnd = context.dp(4)
            controls.addView(b, lp)
            transport += b
        }
        outputButton = onOutput?.let { open ->
            // MA3: spacer pushes the output button to the row's far end, set
            // apart from the transport so a slow tap can't hit the wrong one.
            controls.addView(View(context), LinearLayout.LayoutParams(0, 1, 1f))
            AppCompatImageButton(context).apply {
                setImageResource(R.drawable.ic_tile_output)
                contentDescription = context.getString(R.string.cd_output)
                setBackgroundResource(R.drawable.bg_chip)
                setOnClickListener { open(it) }
                controls.addView(
                    this,
                    LinearLayout.LayoutParams(context.dp(56), context.dp(56)).apply { topMargin = context.dp(2) },
                )
            }
        }
        body.addView(controls)
        // DB2: the song progress bar, just below the transport row, across
        // the tile's full inner width. Fixed height, always in the layout
        // (hidden = draws nothing), so updating it never measures anything.
        val barLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, SongProgressBar.heightPx(context))
        barLp.topMargin = context.dp(BAR_GAP_DP)
        body.addView(progressBar, barLp)
    }

    fun setProgressClock(clock: LyricClock?) {
        progressClock = clock?.takeIf { it.durationMs > 0 }
        drawProgress()
    }

    fun setProgressRunning(on: Boolean) {
        if (on == progressRunning) return
        progressRunning = on
        drawProgress()
    }

    private fun drawProgress() {
        progressHandler.removeCallbacks(progressTick)
        val c = progressClock
        val now = android.os.SystemClock.elapsedRealtime()
        progressBar.setFraction(c?.fractionAt(now))
        if (c != null && c.playing && progressRunning) progressHandler.postDelayed(progressTick, PROGRESS_TICK_MS)
    }

    fun render(now: NowPlaying) {
        title.text = now.title.ifBlank { "—" }
        // MA2c: the in-app player sends the album too; it rides the small line.
        // MA3: music on ANOTHER Music Assistant player says where it plays.
        val where = if (now.source == NowSource.MA && now.playerName.isNotBlank()) {
            root.context.getString(R.string.output_on, now.playerName)
        } else {
            ""
        }
        artist.text = listOf(now.artist, now.album, where).filter { it.isNotBlank() }.joinToString(" · ")
        playPause.setImageResource(if (now.playing) R.drawable.ic_tile_pause else R.drawable.ic_tile_play)
        val enabled = now.source != NowSource.NONE
        for (b in transport) b.isEnabled = enabled
    }

    /**
     * A6b idle state (nothing playing): music-note placeholder (already the
     * art's default drawable — never an error glyph), plain 'Nothing playing'
     * and, when the hub knows one, the device name on the small line.
     */
    fun renderIdle(idleDevice: String = "") {
        title.text = root.context.getString(R.string.dash_nothing_playing)
        artist.text = idleDevice
        setArt(null)
        setProgressClock(null)
        for (b in transport) b.isEnabled = false
    }

    fun renderMessage(text: String) {
        title.text = text
        artist.text = ""
        setProgressClock(null)
        for (b in transport) b.isEnabled = false
    }

    fun setArt(bitmap: Bitmap?) {
        shownBitmap = bitmap
        if (bitmap != null) art.setImageBitmap(bitmap) else art.setImageResource(R.drawable.ic_tile_music)
    }
}

/** DB2: gap between the transport row and the progress bar. */
internal const val BAR_GAP_DP = 4

/** DB2: the now-playing bar's refresh period (at most once a second). */
internal const val PROGRESS_TICK_MS = 1_000L

/**
 * DB2: a thin song progress bar — accent fill on a muted track, FIXED
 * height ([HEIGHT_DP]) and the width its parent gives it. [setFraction]
 * null hides it (draws nothing; the slot stays, so nothing relayouts) and
 * only invalidates when the filled pixel width actually changes — never a
 * requestLayout, never an accessibility event.
 */
internal class SongProgressBar(context: Context) : View(context) {
    private val trackPaint = android.graphics.Paint().apply { color = TRACK }
    private val fillPaint = android.graphics.Paint().apply { color = ACCENT }

    /** 0..1, or -1 = hidden. */
    var fraction: Float = -1f
        private set

    /** Invalidations caused by [setFraction] (tests). */
    var redraws = 0
        private set

    init {
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    fun setFraction(f: Float?) {
        val v = f?.coerceIn(0f, 1f) ?: -1f
        val w = width.coerceAtLeast(1)
        val oldPx = if (fraction < 0) -1 else (fraction * w).toInt()
        val newPx = if (v < 0) -1 else (v * w).toInt()
        fraction = v
        if (oldPx != newPx) {
            redraws++
            invalidate()
        }
    }

    val shown: Boolean get() = fraction >= 0f

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        setMeasuredDimension(
            getDefaultSize(suggestedMinimumWidth, widthMeasureSpec),
            heightPx(context),
        )
    }

    override fun onDraw(canvas: android.graphics.Canvas) {
        if (fraction < 0) return
        val w = width.toFloat()
        val h = height.toFloat()
        val r = h / 2f
        canvas.drawRoundRect(0f, 0f, w, h, r, r, trackPaint)
        if (fraction > 0f) canvas.drawRoundRect(0f, 0f, (w * fraction).coerceAtLeast(h), h, r, r, fillPaint)
    }

    companion object {
        const val HEIGHT_DP = 3
        private val TRACK = Color.parseColor("#33FFFFFF")
        fun heightPx(context: Context): Int = context.dp(HEIGHT_DP).coerceAtLeast(2)
    }
}

/** One Home Assistant tile (built fresh whenever the entity data changes). */
internal class HaTileView(
    context: Context,
    tile: HaTile,
    onAction: (String, String) -> Unit,
    pictureBytes: ByteArray?,
) : TileCard(context, tile.name.ifBlank { tile.entityId }) {

    init {
        root.alpha = if (tile.enabled) 1f else 0.45f
        when (tile) {
            is HaTile.Toggle -> {
                val row = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
                val state = textView(context, 15f, Color.WHITE).apply {
                    text = tile.stateText
                    maxLines = 1
                    layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                }
                row.addView(state)
                row.addView(
                    Switch(context).apply {
                        // A6b: 48 dp touch target minimum.
                        minWidth = context.dp(64)
                        minHeight = context.dp(48)
                        isChecked = tile.on
                        isEnabled = tile.enabled
                        setOnCheckedChangeListener { _, on ->
                            if (tile.enabled) onAction(tile.entityId, if (on) "turn_on" else "turn_off")
                        }
                    },
                )
                body.addView(row)
            }

            is HaTile.Run -> addButton(context, tile, R.string.dash_action_run, "turn_on", onAction)

            is HaTile.Sensor -> {
                add(tile.value, 24f, bold = true)
                if (tile.value != tile.stateText) add(tile.stateText, 12f, MUTED)
            }

            is HaTile.Climate -> {
                add("${tile.current} → ${tile.target}", 22f, bold = true)
                add(tile.stateText, 12f, MUTED)
            }

            is HaTile.Cover -> {
                add(tile.stateText + (tile.position?.let { " · $it%" } ?: ""), 16f, bold = true)
                val row = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
                fun chip(label: Int, action: String): TextView =
                    TextView(context).apply {
                        text = context.getString(label)
                        setTextColor(if (tile.enabled) Color.WHITE else MUTED)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                        setBackgroundResource(R.drawable.bg_chip)
                        gravity = Gravity.CENTER
                        minHeight = context.dp(48) // A6b touch target minimum
                        setPadding(context.dp(12), context.dp(6), context.dp(12), context.dp(6))
                        isEnabled = tile.enabled
                        setOnClickListener { if (tile.enabled) onAction(tile.entityId, action) }
                    }
                val lp = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT,
                )
                lp.marginEnd = context.dp(8)
                row.addView(chip(R.string.dash_action_open, "open_cover"), lp)
                row.addView(chip(R.string.dash_action_close, "close_cover"), lp)
                row.addView(chip(R.string.dash_action_stop, "stop_cover"), lp)
                body.addView(row)
            }

            is HaTile.Media -> {
                if (pictureBytes != null) {
                    decodeSampled(pictureBytes, context.dp(96))?.let { bytes ->
                        val img = ImageView(context).apply { setImageBitmap(bytes) }
                        val lp = LinearLayout.LayoutParams(
                            LinearLayout.LayoutParams.MATCH_PARENT, context.dp(96),
                        )
                        lp.bottomMargin = context.dp(6)
                        body.addView(img, lp)
                    }
                }
                add(tile.title, 14f, bold = true)
                if (tile.artist.isNotBlank()) add(tile.artist, 12f, MUTED)
                val row = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
                fun mk(icon: Int, cd: Int, action: String): AppCompatImageButton =
                    AppCompatImageButton(context).apply {
                        setImageResource(icon)
                        contentDescription = context.getString(cd)
                        setBackgroundColor(Color.TRANSPARENT)
                        isEnabled = tile.enabled
                        setOnClickListener { if (tile.enabled) onAction(tile.entityId, action) }
                    }
                val lp = LinearLayout.LayoutParams(context.dp(48), context.dp(48))
                lp.marginEnd = context.dp(4)
                row.addView(mk(R.drawable.ic_tile_prev, R.string.cd_prev, "media_previous_track"), lp)
                row.addView(
                    mk(
                        if (tile.playing) R.drawable.ic_tile_pause else R.drawable.ic_tile_play,
                        R.string.cd_play_pause,
                        "media_play_pause",
                    ),
                    lp,
                )
                row.addView(mk(R.drawable.ic_tile_next, R.string.cd_next, "media_next_track"), lp)
                body.addView(row)
            }

            is HaTile.Weather -> {
                add(tile.temperature, 24f, bold = true)
                add("humidity ${tile.humidity}", 12f, MUTED)
            }

            is HaTile.Other -> add(tile.stateText, 16f, bold = true)
        }
    }

    private fun addButton(
        context: Context,
        tile: HaTile,
        label: Int,
        action: String,
        onAction: (String, String) -> Unit,
    ) {
        val tv = TextView(context).apply {
            text = context.getString(label)
            setTextColor(if (tile.enabled) Color.WHITE else MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setBackgroundResource(R.drawable.bg_chip)
            gravity = Gravity.CENTER
            minHeight = context.dp(48) // A6b touch target minimum
            setPadding(context.dp(14), context.dp(8), context.dp(14), context.dp(8))
            isEnabled = tile.enabled
            setOnClickListener { if (tile.enabled) onAction(tile.entityId, action) }
        }
        body.addView(tv)
    }
}

/** Stand-alone note card (pin hint / offline / error on the HA section). */
internal class NoteTile(context: Context, title: String, text: String) : TileCard(context, title) {
    init {
        // A6b: when given a weighted (tall) slot, centre the note in it.
        root.gravity = Gravity.CENTER_VERTICAL
        add(text, 14f, MUTED)
    }
}

/**
 * Downsample decoder so tile artwork never blows the 1 GB RAM budget.
 * [rgb565] (MA3 covers/art: opaque photos) halves the pixels' memory; HA
 * pictures keep ARGB since entity icons may be transparent PNGs.
 */
internal fun decodeSampled(bytes: ByteArray, maxPx: Int, rgb565: Boolean = false): Bitmap? = try {
    val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
    BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
    var sample = 1
    while (bounds.outWidth / sample > maxPx || bounds.outHeight / sample > maxPx) sample *= 2
    BitmapFactory.decodeByteArray(
        bytes, 0, bytes.size,
        BitmapFactory.Options().apply {
            inSampleSize = sample
            if (rgb565) inPreferredConfig = Bitmap.Config.RGB_565
        },
    )
} catch (e: Exception) {
    null
}

internal fun View.gone() {
    visibility = View.GONE
}
