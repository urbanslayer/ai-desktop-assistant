package dev.riko.companion.pages.dashboard

import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.PopupWindow
import android.widget.ScrollView
import android.widget.TextView
import dev.riko.companion.R
import dev.riko.companion.hub.MaPlayer

/**
 * MA3 output picker (docs/MUSIC_ASSISTANT.md "MA3 Android"): a popup over
 * the now-playing tile listing the Music Assistant players — name, state,
 * a tick on the one playing this music now. Picking another calls
 * [onPick] (the page then asks the hub to transfer the queue).
 *
 * It stays inside the tile's column horizontally (never over the avatar
 * pane) and inside the dashboard page vertically; the list scrolls inside
 * the popup when there are many players. Non-focusable, dismissed by an
 * outside touch, so the kiosk's immersive mode is never disturbed.
 */
internal class OutputPicker(
    private val anchor: View,
    private val bounds: View,
    private val onPick: (MaPlayer) -> Unit,
) {
    private val ctx: Context = anchor.context
    private val list = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }

    /** The rows on show (tests read names/ticks from here). */
    internal val rows = mutableListOf<Row>()

    internal data class Row(val player: MaPlayer, val view: View, val current: Boolean)

    private val scroller = object : ScrollView(ctx) {
        override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
            val cap = maxListHeight()
            super.onMeasure(widthMeasureSpec, MeasureSpec.makeMeasureSpec(cap, MeasureSpec.AT_MOST))
        }
    }

    private val message = TextView(ctx).apply {
        setTextColor(Color.parseColor("#CCFFFFFF"))
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
        minHeight = ctx.dp(56)
        gravity = Gravity.CENTER_VERTICAL
    }

    private val content = LinearLayout(ctx).apply {
        orientation = LinearLayout.VERTICAL
        setBackgroundResource(R.drawable.bg_popup)
        val p = ctx.dp(12)
        setPadding(p, ctx.dp(8), p, p)
        addView(
            TextView(ctx).apply {
                text = ctx.getString(R.string.output_title)
                setTextColor(Color.parseColor("#99FFFFFF"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            },
        )
        addView(message)
        scroller.addView(list)
        addView(scroller)
    }

    val popup = PopupWindow(content, ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, false).apply {
        isOutsideTouchable = true
        isTouchable = true
        // A background is what lets an outside touch dismiss a non-focusable popup.
        setBackgroundDrawable(android.graphics.drawable.ColorDrawable(Color.TRANSPARENT))
        elevation = ctx.dp(8).toFloat()
    }

    val isShowing: Boolean get() = popup.isShowing

    /** Window-coordinate room from the tile's top to the page bottom. */
    private fun maxListHeight(): Int {
        val a = IntArray(2).also { anchor.getLocationInWindow(it) }
        val b = IntArray(2).also { bounds.getLocationInWindow(it) }
        val room = b[1] + bounds.height - a[1] - ctx.dp(8 + 12 + 24 + 8) // paddings + title
        return room.coerceAtLeast(ctx.dp(64))
    }

    fun show() {
        popup.width = anchor.width.coerceAtLeast(ctx.dp(220))
        if (!popup.isShowing) popup.showAsDropDown(anchor, 0, -anchor.height, Gravity.TOP or Gravity.START)
        anchor.removeCallbacks(autoDismiss)
        anchor.postDelayed(autoDismiss, AUTO_DISMISS_MS)
    }

    fun showMessage(text: String) {
        rows.clear()
        list.removeAllViews()
        message.text = text
        message.visibility = View.VISIBLE
        refreshSize()
    }

    fun showPlayers(players: List<MaPlayer>, currentId: String) {
        rows.clear()
        list.removeAllViews()
        if (players.isEmpty()) {
            showMessage(ctx.getString(R.string.output_none))
            return
        }
        message.visibility = View.GONE
        for (p in players) {
            val current = p.entityId == currentId
            val row = LinearLayout(ctx).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = ctx.dp(56) // ≥ 48 dp target on the slow panel
                setBackgroundResource(R.drawable.bg_chip)
                setPadding(ctx.dp(12), ctx.dp(4), ctx.dp(12), ctx.dp(4))
                isClickable = true
                isEnabled = p.usable
                alpha = if (p.usable) 1f else 0.45f
                contentDescription = p.name
                setOnClickListener { if (p.usable) onPick(p) }
            }
            val texts = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }
            texts.addView(
                TextView(ctx).apply {
                    text = p.name
                    setTextColor(Color.WHITE)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                    if (current) setTypeface(null, Typeface.BOLD)
                    maxLines = 1
                    ellipsize = android.text.TextUtils.TruncateAt.END
                },
            )
            texts.addView(
                TextView(ctx).apply {
                    text = stateLabel(p)
                    setTextColor(Color.parseColor("#99FFFFFF"))
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    maxLines = 1
                    ellipsize = android.text.TextUtils.TruncateAt.END
                },
            )
            row.addView(texts, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            row.addView(
                TextView(ctx).apply {
                    text = if (current) "✓" else ""
                    setTextColor(Color.parseColor("#FF5CC8FF"))
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
                    gravity = Gravity.CENTER
                },
                LinearLayout.LayoutParams(ctx.dp(32), ViewGroup.LayoutParams.WRAP_CONTENT),
            )
            val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            lp.topMargin = ctx.dp(6)
            list.addView(row, lp)
            rows += Row(p, row, current)
        }
        refreshSize()
    }

    private fun stateLabel(p: MaPlayer): String {
        val what = listOf(p.title, p.artist).filter { it.isNotBlank() }.joinToString(" · ")
        return if (what.isNotEmpty() && (p.playing || p.paused)) "${p.state} — $what" else p.state.ifBlank { "—" }
    }

    private fun refreshSize() {
        if (popup.isShowing) popup.update(anchor, 0, -anchor.height, popup.width, ViewGroup.LayoutParams.WRAP_CONTENT)
    }

    fun dismiss() {
        anchor.removeCallbacks(autoDismiss)
        if (popup.isShowing) popup.dismiss()
    }

    private val autoDismiss = Runnable { dismiss() }

    companion object {
        /** A forgotten popup closes itself (the kiosk is unattended). */
        const val AUTO_DISMISS_MS = 30_000L
    }
}
