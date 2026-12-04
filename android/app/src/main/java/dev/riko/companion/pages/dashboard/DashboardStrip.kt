package dev.riko.companion.pages.dashboard

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.animation.LinearInterpolator
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import dev.riko.companion.R
import dev.riko.companion.hub.LyricLine
import dev.riko.companion.hub.Timer

/**
 * Round DB1 (docs/DASHBOARD.md): the dashboard's full-width INFO STRIP —
 * running/ringing timers as chips at its left, and one lane for the rest:
 * synced lyrics while music plays, else a headlines ticker, else
 * "No timers".
 *
 * Cheap on the 1 GB Show by construction:
 *  - the row has a FIXED height (TileLayout.STRIP_DP) and every text view in
 *    it has a fixed size and one line, so changing a lyric line, a chip's
 *    countdown or the ticker's position never changes a measured size — no
 *    requestLayout per lyric swap or per animation frame (the MA3 pager
 *    relayout trap);
 *  - the marquee is ONE TextView ([TickerText]) moved by ONE ValueAnimator,
 *    stepped at [MARQUEE_FPS] so it redraws at most 30 times a second; the
 *    step is a draw-time canvas offset, not translationX (device finding:
 *    View.setTranslationX notifies accessibility on every change, so a
 *    translationX marquee kept `uiautomator dump` from ever reaching idle —
 *    "could not get idle state" — and would cost an a11y event per step
 *    with any accessibility service on). Like translationX it never
 *    measures or lays out anything;
 *  - lyric lines swap from ONE postDelayed scheduled to the next timestamp
 *    (re-synced when a new position arrives, nothing scheduled while paused);
 *  - [setRunning] false (page hidden / detached) cancels the animator and
 *    the lyric callback: nothing runs off-screen.
 */
internal class InfoStrip(
    private val context: Context,
    private val onStop: (Timer) -> Unit,
    /** Monotonic clock for the lyrics anchor (tests inject the looper's). */
    private val elapsed: () -> Long = { SystemClock.elapsedRealtime() },
) {
    private fun dp(v: Int): Int = (v * context.resources.displayMetrics.density).toInt()
    private fun sp(v: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, v, context.resources.displayMetrics)

    private val handler = Handler(Looper.getMainLooper())

    val root = LinearLayout(context).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
        setBackgroundResource(R.drawable.bg_tile)
        setPadding(dp(10), dp(6), dp(12), dp(6))
    }

    /** Timer chips (left), sized once per timer set. */
    internal val chips = LinearLayout(context).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
    }

    /** The lane clips the ticker; the ticker alone is measured wider. */
    internal val lane = TickerLane(context)

    private val laneTextH = dp(26)
    private val nextTextH = dp(20)

    internal val lyricNow = fixedText(18f, Color.WHITE, bold = true)
    internal val lyricNext = fixedText(13f, MUTED_STRIP)
    internal val lyricsBox = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        gravity = Gravity.CENTER_VERTICAL
        addView(lyricNow, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, laneTextH))
        addView(lyricNext, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, nextTextH))
    }

    internal val ticker = TickerText(context).apply {
        setTextColor(Color.WHITE)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
        setSingleLine(true)
        maxLines = 1
        gravity = Gravity.CENTER_VERTICAL
        includeFontPadding = false
    }

    internal val empty = fixedText(14f, MUTED_STRIP)

    init {
        root.addView(
            chips,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.MATCH_PARENT),
        )
        val laneLp = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.MATCH_PARENT, 1f)
        root.addView(lane, laneLp)
        lane.addView(
            lyricsBox,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, laneTextH + nextTextH, Gravity.CENTER_VERTICAL,
            ),
        )
        lane.addView(
            ticker,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, laneTextH, Gravity.START or Gravity.CENTER_VERTICAL),
        )
        lane.ticker = ticker
        lane.addView(
            empty,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, laneTextH, Gravity.CENTER_VERTICAL),
        )
        empty.text = context.getString(R.string.dash_no_timers)
        lyricsBox.visibility = View.GONE
        ticker.visibility = View.GONE
        // A new ticker text = a new width: restart the marquee once laid out.
        ticker.addOnLayoutChangeListener { _, l, _, r, _, ol, _, or_, _ ->
            if (r - l != or_ - ol) restartMarquee()
        }
        lane.addOnLayoutChangeListener { _, l, _, r, _, ol, _, or_, _ ->
            if (r - l != or_ - ol) restartMarquee()
        }
    }

    private fun fixedText(sizeSp: Float, color: Int, bold: Boolean = false) = TextView(context).apply {
        setTextColor(color)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, sizeSp)
        if (bold) setTypeface(null, Typeface.BOLD)
        setSingleLine(true)
        maxLines = 1
        ellipsize = TextUtils.TruncateAt.END
        gravity = Gravity.CENTER_VERTICAL or Gravity.START
        includeFontPadding = false
    }

    // ── state ───────────────────────────────────────────────

    var mode: StripMode = StripMode.EMPTY
        private set

    /** Page visible AND attached: animations/schedules may run. */
    var running = false
        private set

    private var lines: List<LyricLine> = emptyList()
    private var clock: LyricClock? = null
    private var lyricsReady = false
    private var shownIdx = Int.MIN_VALUE
    private var tickerSource = ""
    private var emptyText = ""

    internal var marquee: ValueAnimator? = null
        private set

    /** The marquee's offset from → to (tests). */
    internal var marqueeRange: Pair<Float, Float>? = null
        private set

    /** Lyric swaps done (tests: proves the schedule fires). */
    internal var lyricSwaps = 0
        private set

    private val lyricTick = Runnable { syncLyrics() }

    // ── chips ───────────────────────────────────────────────

    private var chipSig = ""
    private val chipViews = mutableListOf<Pair<Timer?, TextView>>()

    /**
     * Running/ringing timers as chips: up to 3, or 2 + "+N" when more. A
     * chip's width is fixed from its label + a "88:88" template when the
     * timer SET changes, so the per-second countdown never relayouts.
     */
    fun setTimers(pending: List<Timer>, nowMs: Long) {
        val shown = if (pending.size > 3) pending.take(2) else pending
        val extra = pending.size - shown.size
        val sig = shown.joinToString("|") { "${it.id}:${timerLabel(it)}:${it.status}" } + "+$extra"
        if (sig != chipSig) {
            chipSig = sig
            chips.removeAllViews()
            chipViews.clear()
            for (t in shown) chipViews += t to addChip(chipText(t, nowMs), t)
            if (extra > 0) chipViews += null to addChip("+$extra", null)
        }
        for ((t, tv) in chipViews) {
            if (t == null) continue
            val text = chipText(t, nowMs)
            if (tv.text.toString() != text) tv.text = text
        }
    }

    private fun addChip(text: String, t: Timer?): TextView {
        val ringing = t?.status == "firing"
        val tv = TextView(context).apply {
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            if (ringing) setTypeface(null, Typeface.BOLD)
            setSingleLine(true)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            gravity = Gravity.CENTER
            includeFontPadding = false
            setPadding(dp(12), 0, dp(12), 0)
            setBackgroundResource(if (ringing) R.drawable.bg_chip_ring else R.drawable.bg_chip)
            this.text = text
            if (t != null) {
                contentDescription = context.getString(R.string.dash_strip_cd_timer, timerLabel(t))
                setOnClickListener { onStop(t) }
            }
        }
        // Fixed width: the label plus the widest countdown we print.
        val template = if (t == null) text else "${text.substringBeforeLast(' ')} 88:88"
        val w = tv.paint.measureText(template).toInt() + dp(24) + dp(2)
        val lp = LinearLayout.LayoutParams(w.coerceIn(dp(48), dp(180)), dp(48))
        lp.marginEnd = dp(8)
        chips.addView(tv, lp)
        return tv
    }

    // ── lane content ────────────────────────────────────────

    /**
     * Lyrics for the current track ([lines] empty/null = none) and the
     * position anchor. Same lines + a new clock only re-syncs the schedule.
     */
    fun setLyrics(newLines: List<LyricLine>?, newClock: LyricClock?) {
        val ready = !newLines.isNullOrEmpty() && newClock != null
        if (newLines !== lines && newLines != lines) {
            lines = newLines ?: emptyList()
            shownIdx = Int.MIN_VALUE
        }
        clock = newClock
        lyricsReady = ready
        applyMode()
        if (mode == StripMode.LYRICS) syncLyrics()
    }

    /** Ticker text (blank = no headlines) and the empty-lane wording. */
    fun setHeadlines(text: String, emptyLine: String) {
        if (emptyLine != emptyText) {
            emptyText = emptyLine
            empty.text = emptyLine
        }
        if (text != tickerSource) {
            tickerSource = text
            ticker.text = text
        }
        applyMode()
    }

    private fun applyMode() {
        val next = stripMode(lyricsReady, if (tickerSource.isBlank()) 0 else 1)
        if (next == mode && (lyricsBox.visibility == View.VISIBLE) == (next == StripMode.LYRICS)) return
        mode = next
        lyricsBox.visibility = if (next == StripMode.LYRICS) View.VISIBLE else View.GONE
        ticker.visibility = if (next == StripMode.HEADLINES) View.VISIBLE else View.GONE
        empty.visibility = if (next == StripMode.EMPTY) View.VISIBLE else View.GONE
        if (next != StripMode.LYRICS) handler.removeCallbacks(lyricTick)
        if (next == StripMode.HEADLINES) restartMarquee() else stopMarquee()
    }

    // ── running gate (page visible + attached) ──────────────

    fun setRunning(on: Boolean) {
        if (on == running) return
        running = on
        if (on) {
            if (mode == StripMode.HEADLINES) restartMarquee()
            if (mode == StripMode.LYRICS) syncLyrics()
        } else {
            stopMarquee()
            handler.removeCallbacks(lyricTick)
        }
    }

    // ── lyrics schedule ─────────────────────────────────────

    private fun syncLyrics() {
        handler.removeCallbacks(lyricTick)
        val c = clock ?: return
        if (mode != StripMode.LYRICS) return
        val pos = c.positionAt(elapsed())
        val idx = lyricIndexAt(lines, pos)
        if (idx != shownIdx) {
            shownIdx = idx
            val cur = lines.getOrNull(idx)?.line.orEmpty().ifBlank { NOTE }
            val nxt = lines.getOrNull(idx + 1)?.line.orEmpty()
            if (lyricNow.text.toString() != cur) lyricNow.text = cur
            if (lyricNext.text.toString() != nxt) lyricNext.text = nxt
            lyricSwaps++
        }
        // Paused holds the line: nothing scheduled until a new anchor.
        if (!running || !c.playing) return
        val wait = msUntilNextLine(lines, idx, pos) ?: return
        handler.postDelayed(lyricTick, wait + LYRIC_LATE_MS)
    }

    // ── marquee ─────────────────────────────────────────────

    private fun stopMarquee() {
        marquee?.cancel()
        marquee = null
    }

    private fun restartMarquee() {
        stopMarquee()
        if (!running || mode != StripMode.HEADLINES) return
        val laneW = lane.width
        val textW = ticker.width
        if (laneW <= 0 || textW <= 0) return // the layout listener retries
        if (!ValueAnimator.areAnimatorsEnabled()) {
            // Animations switched off system-wide (developer/accessibility
            // setting): show the start of the line, still.
            ticker.offsetX = 0f
            return
        }
        val distance = (laneW + textW).toFloat()
        val pxPerSec = sp(MARQUEE_SP_PER_S)
        val from = laneW.toFloat()
        val to = -textW.toFloat()
        marqueeRange = from to to
        val durationMs = (distance / pxPerSec * 1000f).toLong().coerceAtLeast(2_000L)
        // Stepped at MARQUEE_FPS, not every vsync: the offset only changes
        // (and the RenderThread only redraws the strip) on a step boundary.
        // Device A/B (DB1): a per-vsync marquee cost the RenderThread ~20 %
        // of a core on the Show, 30 steps/s ~12 %; an unchanged offset is a
        // no-op, so skipped frames draw nothing.
        val steps = (durationMs * MARQUEE_FPS / 1000L).coerceAtLeast(1L)
        var lastStep = -1L
        ticker.offsetX = from
        marquee = ValueAnimator.ofFloat(0f, 1f).apply {
            duration = durationMs
            interpolator = LinearInterpolator()
            repeatCount = ValueAnimator.INFINITE
            repeatMode = ValueAnimator.RESTART
            addUpdateListener { a ->
                val step = (a.animatedFraction * steps).toLong()
                if (step != lastStep) {
                    lastStep = step
                    ticker.offsetX = from + (to - from) * (step.toFloat() / steps)
                }
            }
            start()
        }
    }

    fun release() {
        setRunning(false)
    }

    /**
     * The ticker's one line, drawn shifted by [offsetX] (an invalidate, never
     * a layout and never an accessibility event).
     */
    internal class TickerText(context: Context) : androidx.appcompat.widget.AppCompatTextView(context) {
        var offsetX = 0f
            set(v) {
                if (v != field) {
                    field = v
                    invalidate()
                }
            }

        override fun onDraw(canvas: android.graphics.Canvas) {
            canvas.save()
            canvas.translate(offsetX, 0f)
            super.onDraw(canvas)
            canvas.restore()
        }
    }

    /**
     * The lane: a clipping FrameLayout that measures the ticker at its FULL
     * text width (UNSPECIFIED), everything else normally. Its own size is
     * fixed by the strip row, so the ticker's width never reaches the page.
     */
    internal class TickerLane(context: Context) : FrameLayout(context) {
        var ticker: View? = null

        init {
            clipChildren = true
            clipToPadding = true
        }

        override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
            super.onMeasure(widthMeasureSpec, heightMeasureSpec)
            val t = ticker ?: return
            if (t.visibility == View.GONE) return
            t.measure(
                MeasureSpec.makeMeasureSpec(0, MeasureSpec.UNSPECIFIED),
                MeasureSpec.makeMeasureSpec(t.layoutParams.height.coerceAtLeast(0), MeasureSpec.EXACTLY),
            )
        }
    }

    companion object {
        private val MUTED_STRIP = Color.parseColor("#99FFFFFF")
        private const val NOTE = "♪"

        /** Ticker speed: ~60 sp of text per second (readable at arm's length). */
        const val MARQUEE_SP_PER_S = 60f

        /** Marquee steps per second (the avatar page itself runs at 15–30). */
        const val MARQUEE_FPS = 30L

        /** Land just after the timestamp, never just before it. */
        const val LYRIC_LATE_MS = 15L
    }
}

/**
 * DB1 perf seam (debug builds drive it through the adb-only
 * DebugStripReceiver): force the strip's lane EMPTY (no chips, no ticker,
 * no lyrics) or onto a fixed HEADLINES ticker, so its cost can be measured
 * on the Show while the deployed hub has no headlines route yet. null =
 * the real data. Never set by release code.
 */
object StripDebug {
    const val EMPTY = "empty"
    const val HEADLINES = "headlines"

    @Volatile
    var force: String? = null

    /** DB2 (debug receiver only): a fake playing song for the now-playing
     *  tile's progress bar; null = the real source. */
    @Volatile
    var fakeProgress: LyricClock? = null

    val fakeHeadlines = dev.riko.companion.hub.Headlines(
        items = (1..12).map { dev.riko.companion.hub.Headline("Example News", "Debug headline number $it for the info strip ticker") },
        configured = true,
    )
}
