package dev.riko.companion.pages

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.view.MotionEvent
import android.view.View
import dev.riko.companion.R

/**
 * The 1.5 s long-press → Settings gesture (docs/ANDROID.md: a slow touch
 * panel shouldn't open Settings on an accidental hold). It lived on the old
 * Home page's clock; HOME1 moved it to the dashboard clock tile.
 */
object LongPress {
    const val MS = 1_500L

    /**
     * A press that survives [MS] fires [action] (and swallows the gesture);
     * anything shorter is not a long-press at all. A swipe that the pager
     * intercepts arrives here as ACTION_CANCEL and cancels the timer, so the
     * tile never blocks paging.
     */
    fun install(view: View, action: () -> Unit) {
        val handler = Handler(Looper.getMainLooper())
        var fired = false
        val fire = Runnable {
            fired = true
            action()
        }
        view.isLongClickable = true
        view.setOnTouchListener { v, event ->
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    fired = false
                    handler.removeCallbacks(fire)
                    handler.postDelayed(fire, MS)
                    v.performClick() // accessibility: announce the press
                    false
                }

                MotionEvent.ACTION_UP,
                MotionEvent.ACTION_CANCEL,
                -> {
                    handler.removeCallbacks(fire)
                    fired // a completed long-press consumes the gesture
                }

                else -> false
            }
        }
        // Accessibility services long-click through the node (no touch
        // stream): route that to the same action and name it.
        androidx.core.view.ViewCompat.replaceAccessibilityAction(
            view,
            androidx.core.view.accessibility.AccessibilityNodeInfoCompat.AccessibilityActionCompat.ACTION_LONG_CLICK,
            view.context.getString(R.string.cd_settings),
        ) { _, _ ->
            action()
            true
        }
    }
}

/**
 * HOME1: the hub-connection + persona status line (wording of the old Home
 * page: "hub: online", "hub: offline", "Hub key is wrong", "hub: —").
 */
object HubStatus {
    fun connectionLabel(context: Context, state: String): String = when (state) {
        "online" -> context.getString(R.string.conn_online)
        "offline" -> context.getString(R.string.conn_offline)
        "unauthorized" -> context.getString(R.string.conn_unauthorized)
        else -> context.getString(R.string.conn_unknown)
    }

    /** "● hub: online · Riko" (persona omitted while still unknown). */
    fun line(context: Context, state: String, persona: String): String {
        val conn = "\u25CF " + connectionLabel(context, state)
        return if (persona.isBlank()) conn else "$conn \u00B7 $persona"
    }
}
