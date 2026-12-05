package dev.riko.companion

import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import androidx.preference.ListPreference
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.core.AppSettings
import dev.riko.companion.pages.frame.FrameController
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.android.controller.ActivityController
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/**
 * DIM1 in the REAL KioskActivity (docs/ANDROID.md "Round DIM1"): the window
 * brightness drops to the dim level only after the full idle window, a touch
 * wakes it AND is consumed (a dashboard click listener does NOT fire), a
 * voiced timer turn wakes it, reply/voice lines never reset the timer, and
 * the night blank wins over the dim and hands the dim state back when it
 * ends. The owner's setup (camera presence OFF) is what makes this dimmer
 * the only thing that ever dims his Show, so the tests run with
 * `presence_camera_on = false` too.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w788dp-h394dp-land-195dpi")
class ScreenDimTest {

    private val looper get() = shadowOf(Looper.getMainLooper())
    private val app: android.content.Context
        get() = androidx.test.core.app.ApplicationProvider.getApplicationContext()

    private val none: Float
        get() = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE

    /**
     * Effective kiosk brightness (DIM1b): the dim override rides the 1x1
     * panel window, NOT the activity window — reading
     * `window.attributes.screenBrightness` here would hide regressions
     * (see `the dim rides the panel window and never touches`).
     */
    private fun brightness(a: KioskActivity): Float = a.kioskBrightness()

    private fun launch(afterMinutes: Int = 10): ActivityController<KioskActivity> {
        Riko.init(app)
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.avatarSide = "left"
        Riko.settings.avatarWidthPct = 32
        Riko.settings.dashboardPages = 2
        Riko.settings.dashboardTilePages = ""
        Riko.settings.presenceCameraOn = false // the owner's setup
        Riko.settings.dimAfterMinutes = afterMinutes
        Riko.settings.dimBrightnessPct = 3
        val c = Robolectric.buildActivity(KioskActivity::class.java).setup().visible()
        layout(c.get())
        return c
    }

    private fun layout(activity: KioskActivity) {
        val dm = activity.resources.displayMetrics
        activity.window.decorView.measure(
            View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY),
        )
        activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
        looper.idle()
    }

    private fun idle(ms: Long) {
        var left = ms
        while (left > 0) {
            looper.idleFor(minOf(25L, left), TimeUnit.MILLISECONDS)
            left -= 25L
        }
    }

    /** The clock tile of the CURRENT dashboard page (see KioskHome1Test). */
    private fun clockTile(activity: KioskActivity): View? {
        val pager = activity.findViewById<ViewPager2>(R.id.pager)
        val rv = pager.getChildAt(0) as ViewGroup
        val loc = IntArray(2).also { pager.getLocationInWindow(it) }
        for (i in 0 until rv.childCount) {
            val c = rv.getChildAt(i)
            val l = IntArray(2).also { c.getLocationInWindow(it) }
            if (kotlin.math.abs(l[0] - loc[0]) <= 1) return c.findViewById(R.id.clockTile)
        }
        return null
    }

    /** DOWN at the view's center dispatched through the ACTIVITY (the real
     *  window path starts there) — UP optional, like a hold. */
    private fun tap(a: KioskActivity, v: View, up: Boolean = true) {
        val loc = IntArray(2).also { v.getLocationInWindow(it) }
        val x = loc[0] + v.width / 2f
        val y = loc[1] + v.height / 2f
        val down = SystemClock.uptimeMillis()
        fun ev(action: Int) =
            MotionEvent.obtain(down, SystemClock.uptimeMillis(), action, x, y, 0).also {
                a.dispatchTouchEvent(it)
                it.recycle()
            }
        ev(MotionEvent.ACTION_DOWN)
        looper.idle()
        if (up) {
            idle(80)
            ev(MotionEvent.ACTION_UP)
            looper.idle()
        }
    }

    @Test
    fun `the kiosk dims the window at the 10-minute mark and never before`() {
        val c = launch(afterMinutes = 10)
        val a = c.get()
        try {
            assertEquals(none, brightness(a), 0f)
            idle(9 * 60_000L + 50_000L)
            assertEquals("no dim before the threshold", none, brightness(a), 0f)
            idle(25_000L)
            assertEquals("dim at the 10-minute mark", 0.03f, brightness(a), 0f)
        } finally {
            a.finish()
        }
    }

    @Test
    fun `the touch that wakes a dimmed screen is consumed and restarts the timer`() {
        val c = launch(afterMinutes = 1)
        val a = c.get()
        try {
            val tile = clockTile(a)
            assertNotNull("dashboard 1 shows the clock tile", tile)
            var clicks = 0
            tile!!.isClickable = true
            tile.setOnClickListener { clicks++ }

            idle(70_000L)
            assertEquals(0.03f, brightness(a), 0f)

            // the wake tap: undims at once but does NOT press the tile
            tap(a, tile, up = false)
            assertEquals("touch undims", none, brightness(a), 0f)
            assertEquals("the wake touch must not press a tile", 0, clicks)

            // and a normal (undimmed) touch DOES reach the same tile
            // the SAME DOWN gesture (same dispatch path as the wake tap,
            // through the ACTIVITY = the real device path) now reaches the
            // tile: one press for one DOWN.
            val before = clicks
            tap(a, tile, up = false)
            assertEquals(
                "one undimmed DOWN presses the tile exactly once",
                1, clicks - before,
            )

            // the timer counts from that touch: still bright before the window
            idle(50_000L)
            assertEquals(none, brightness(a), 0f)
            idle(15_000L)
            assertEquals(0.03f, brightness(a), 0f)
        } finally {
            a.finish()
        }
    }

    @Test
    fun `music and reply audio never reset the timer and a voiced timer turn wakes`() {
        val c = launch(afterMinutes = 1)
        val a = c.get()
        try {
            idle(30_000L)
            // reply text + her voice playing: no dimmer input exists for this
            // (and the dimmer has no music API — see ScreenDimmerTest); it
            // must not keep the screen bright.
            a.onBubble("a reply while music plays")
            a.onBubbleVoiceStart()
            idle(20_000L)
            a.onBubbleVoiceEnd()
            idle(20_000L) // 70 s after the return, no interaction
            assertEquals("music/replies never hold the screen up", 0.03f, brightness(a), 0f)

            // a timer turn she voices wakes the screen (owner sees what rang)
            a.onTimerTurnVoiced()
            assertEquals(none, brightness(a), 0f)
            idle(50_000L)
            assertEquals(none, brightness(a), 0f)
            idle(15_000L)
            assertEquals("the timer turn restarted the timer", 0.03f, brightness(a), 0f)
        } finally {
            a.finish()
        }
    }

    @Test
    fun `night blank wins over the dim and the dim state re-applies after the blank`() {
        val c = launch(afterMinutes = 1)
        val a = c.get()
        try {
            FrameController.requestBlank(true)
            assertEquals("blank owns the brightness", 0f, brightness(a), 0f)
            idle(70_000L) // the dim timer fires UNDER the blank
            assertEquals("blank still wins", 0f, brightness(a), 0f)
            FrameController.requestBlank(false)
            assertEquals("the dim state re-applies when the blank ends", 0.03f, brightness(a), 0f)
            val tile = clockTile(a)!!
            tap(a, tile, up = false)
            assertEquals(none, brightness(a), 0f)
        } finally {
            FrameController.requestBlank(false)
            a.finish()
        }
    }

    @Test
    fun `the dim rides the panel window and never touches the main window`() {
        // DIM1b: on the owner's Show ROM a main-window relayout (the old
        // dim write) re-armed the system-bar touch catcher and the FIRST
        // tap after a dim was eaten by the system — the dim must be a pure
        // extra-window override so the focused window is never relaid out.
        val c = launch(afterMinutes = 1)
        val a = c.get()
        try {
            assertEquals("no panel before the dim", null, a.dimOverlay)
            assertEquals(none, a.window.attributes.screenBrightness, 0f)

            idle(70_000L)
            assertNotNull("the dim added the brightness panel", a.dimOverlay)
            assertEquals("the panel carries the dim", 0.03f, brightness(a), 0f)
            assertEquals(
                "the main window attributes stay untouched (no relayout)",
                none, a.window.attributes.screenBrightness, 0f,
            )

            // the FIRST touch after the dim undims (and stays consumed)
            val tile = clockTile(a)!!
            var clicks = 0
            tile.setOnClickListener { clicks++ }
            tap(a, tile, up = false)
            assertEquals("first touch undims", none, brightness(a), 0f)
            assertEquals("the wake touch is still consumed", 0, clicks)
            assertEquals(
                "undim never touches the main window",
                none, a.window.attributes.screenBrightness, 0f,
            )
            assertEquals("the panel parks hidden while undimmed", View.GONE, a.dimOverlay!!.visibility)
        } finally {
            a.finish()
        }
    }

    @Test
    fun `a brightness applied while the token is null hands off to the panel instead of latching the fallback`() {
        // DIM1c: on the device a night blank/dim can arrive while the
        // activity window is NOT attached yet (decorView.windowToken null).
        // addView would throw BadTokenException and the old code latched
        // the main-window fallback PERMANENTLY — re-arming the DIM1b eaten-
        // first-tap bug on the Show. The want must ride the main window
        // only until attach, then move to the panel (exactly one route).
        val c = launch(afterMinutes = 1)
        val a = c.get()
        try {
            a.panelTokenOverride = { null } // the un-attached window
            FrameController.requestBlank(true)
            assertEquals("no panel while the token is null", null, a.dimOverlay)
            assertEquals("the main window carries the want meanwhile", 0f, a.kioskBrightness(), 0f)
            assertEquals(0f, a.window.attributes.screenBrightness, 0f)

            a.panelTokenOverride = null // the window attaches; the post runs
            looper.idle()
            assertNotNull("attach hands the override to the panel", a.dimOverlay)
            assertEquals("the panel carries the want", 0f, a.kioskBrightness(), 0f)
            assertEquals(
                "the main window is reset to the system (one route carries it)",
                none, a.window.attributes.screenBrightness, 0f,
            )

            // the fallback was NOT latched: a later real dim rides the panel
            FrameController.requestBlank(false)
            assertEquals("undim parks the panel", none, a.kioskBrightness(), 0f)
            idle(70_000L)
            assertEquals("the next dim still rides the panel", 0.03f, a.kioskBrightness(), 0f)
            assertEquals(
                "no permanent fallback latch: the main window stays untouched",
                none, a.window.attributes.screenBrightness, 0f,
            )
        } finally {
            FrameController.requestBlank(false)
            a.finish()
        }
    }

    @Test
    fun `settings kiosk shows the dim rows with the stored values`() {
        Riko.init(app)
        val fresh = AppSettings(dev.riko.companion.core.KeyValueStore.MapStore())
        assertEquals(10, fresh.dimAfterMinutes) // the contract default
        assertEquals(3, fresh.dimBrightnessPct)

        val f = openKiosk()
        assertEquals("10 minutes", f.findPreference<ListPreference>("dim_after_minutes")!!.summary)
        assertEquals("3 %", f.findPreference<ListPreference>("dim_brightness_pct")!!.summary)
    }

    @Test
    fun `dim rows write through and the Off choice shows as stored`() {
        Riko.init(app)
        Riko.settings.dimAfterMinutes = 0 // stored Off
        val f = openKiosk()
        assertEquals("Off", f.findPreference<ListPreference>("dim_after_minutes")!!.summary)

        val after = f.findPreference<ListPreference>("dim_after_minutes")!!
        val level = f.findPreference<ListPreference>("dim_brightness_pct")!!
        assertTrue(after.callChangeListener("5"))
        assertEquals(5, Riko.settings.dimAfterMinutes)
        after.value = "5" // the framework commits the value once the listener okays it
        assertEquals("5 minutes", after.summary)
        assertTrue(level.callChangeListener("7"))
        assertEquals(7, Riko.settings.dimBrightnessPct)
        level.value = "7"
        assertEquals("7 %", level.summary)
        // and the kiosk (not running here) is asked to apply live without a crash
        Riko.settings.dimAfterMinutes = 10
        Riko.settings.dimBrightnessPct = 3
    }

    private fun openKiosk(): androidx.preference.PreferenceFragmentCompat {
        val activity = Robolectric.buildActivity(SettingsActivity::class.java).setup().get()
        activity.openSection(SettingsRegistry.sections.first { it.id == "kiosk" })
        activity.supportFragmentManager.executePendingTransactions()
        return activity.supportFragmentManager
            .findFragmentById(R.id.settingsContainer) as androidx.preference.PreferenceFragmentCompat
    }
}
