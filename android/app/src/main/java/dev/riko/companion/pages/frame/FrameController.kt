package dev.riko.companion.pages.frame

/**
 * A4 → A5 hook surface (docs/ANDROID.md Presence section): the frame page
 * exposes "show full screen as idle screen" and a night-blanking API; A5
 * presence owns WHEN they fire. KioskActivity installs the listeners once.
 *
 * - [frameVisible] is set by KioskActivity from page selection + activity
 *   lifecycle; the slideshow loop decodes ONLY while it is true (or the
 *   frame is the idle screen), satisfying "the frame page decodes nothing
 *   while not visible".
 * - [blanked] is the night-blanking state (PhotoFrame's sleep_* semantics).
 *   The screen is blacked but the app keeps running.
 */
object FrameController {

    @Volatile
    var frameVisible: Boolean = false

    /** A5: the frame is running as the fullscreen idle screen. */
    @Volatile
    var idleScreen: Boolean = false

    /** Night hours / presence blanking. The loop releases all bitmaps while set. */
    @Volatile
    var blanked: Boolean = false
        private set

    /** KioskActivity: blackout overlay + screen brightness off/on. */
    @Volatile
    var blankListener: ((Boolean) -> Unit)? = null

    /** KioskActivity: enter/leave the fullscreen idle layout (hide pane/strip). */
    @Volatile
    var idleListener: ((Boolean) -> Unit)? = null

    /** True when the slideshow may download/decode right now. */
    fun decodingAllowed(): Boolean = (frameVisible || idleScreen) && !blanked

    fun requestBlank(on: Boolean) {
        if (blanked == on) return
        blanked = on
        runCatching { blankListener?.invoke(on) }
    }

    fun applyIdleScreen(on: Boolean) {
        if (idleScreen == on) return
        idleScreen = on
        runCatching { idleListener?.invoke(on) }
    }

    /** Unit-test isolation between Robolectric classes. */
    fun resetForTest() {
        frameVisible = false
        idleScreen = false
        blanked = false
        blankListener = null
        idleListener = null
    }
}
