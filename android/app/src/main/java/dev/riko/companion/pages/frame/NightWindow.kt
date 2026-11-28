package dev.riko.companion.pages.frame

/**
 * Night-hours window (ported from PhotoFrame's FrameActivity.asleep(), pure).
 * A window that starts after it ends wraps past midnight (23 → 07 blanks at
 * 23:30 and at 03:00, but not at 12:00). Start == end means "never".
 */
object NightWindow {
    fun inWindow(enabled: Boolean, startHour: Int, endHour: Int, hourOfDay: Int): Boolean {
        if (!enabled) return false
        val start = startHour.coerceIn(0, 23)
        val end = endHour.coerceIn(0, 23)
        val hour = hourOfDay.coerceIn(0, 23)
        if (start == end) return false
        return if (start < end) hour in start until end else hour >= start || hour < end
    }
}
