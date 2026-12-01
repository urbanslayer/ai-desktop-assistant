package dev.riko.companion

import android.content.pm.ActivityInfo
import android.content.res.Configuration
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.core.ScreenOrientation
import dev.riko.companion.settings.SettingsActivity
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * UI2 orientation policy (owner incident 1 Dec: the Show flipped to portrait
 * under KioskActivity when system auto-rotate came back ON outside the app).
 * Default = LANDSCAPE on naturally-landscape panels (Echo Show 5), AUTO on
 * phones; an explicit Settings > Kiosk choice overrides it. Both the kiosk
 * and the Settings host apply it as `requestedOrientation`.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-195dpi")
class OrientationPolicyTest {

    @Before
    fun setUp() {
        Riko.settings.hubUrl = ""
        Riko.settings.pinHash = ""
        Riko.settings.screenOrientation = "" // unset → device default
    }

    @After
    fun tearDown() {
        Riko.settings.screenOrientation = ""
        setNaturalOrientation(Configuration.ORIENTATION_PORTRAIT)
    }

    private fun setNaturalOrientation(value: Int) {
        // Robolectric 4.12: the natural orientation lives on the default
        // DisplayConfig.
        org.robolectric.shadows.ShadowDisplayManager.setNaturallyPortrait(
            android.view.Display.DEFAULT_DISPLAY,
            value == Configuration.ORIENTATION_PORTRAIT,
        )
    }

    private fun launchKiosk(): KioskActivity =
        Robolectric.buildActivity(KioskActivity::class.java).setup().get()

    // Activity.getRequestedOrientation() is API 30 (the module compiles
    // below that) and ShadowActivity's accessor is protected — reflect.
    private fun requestedOrientationOf(activity: android.app.Activity): Int =
        android.app.Activity::class.java
            .getDeclaredMethod("getRequestedOrientation")
            .invoke(activity) as Int

    @Test
    fun `default on a naturally-landscape panel is sensor-landscape`() {
        setNaturalOrientation(Configuration.ORIENTATION_LANDSCAPE)
        val activity = launchKiosk()
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE,
            requestedOrientationOf(activity),
        )
        // Re-asserted on every start (the ROM cannot spin the kiosk away).
        activity.setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED)
        ScreenOrientation.applyTo(activity)
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE,
            requestedOrientationOf(activity),
        )
    }

    @Test
    fun `default on a naturally-portrait phone is auto (unspecified)`() {
        setNaturalOrientation(Configuration.ORIENTATION_PORTRAIT)
        val activity = launchKiosk()
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED,
            requestedOrientationOf(activity),
        )
    }

    @Test
    fun `explicit choices override the device default`() {
        setNaturalOrientation(Configuration.ORIENTATION_LANDSCAPE)
        Riko.settings.screenOrientation = "portrait"
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_PORTRAIT,
            requestedOrientationOf(launchKiosk()),
        )
        Riko.settings.screenOrientation = "auto"
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED,
            requestedOrientationOf(launchKiosk()),
        )
        Riko.settings.screenOrientation = "landscape"
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE,
            requestedOrientationOf(launchKiosk()),
        )
    }

    @Test
    fun `junk stored values fall back to the device default`() {
        setNaturalOrientation(Configuration.ORIENTATION_LANDSCAPE)
        Riko.settings.screenOrientation = "sideways" // setter normalises to ""
        assertEquals("", Riko.settings.screenOrientation)
        val activity = launchKiosk() // visual context (Application has no display)
        assertEquals(ScreenOrientation.LANDSCAPE, ScreenOrientation.resolve(activity))
    }

    @Test
    fun `settings host follows the same policy`() {
        setNaturalOrientation(Configuration.ORIENTATION_LANDSCAPE)
        val settings = Robolectric.buildActivity(SettingsActivity::class.java)
            .setup().get()
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE,
            requestedOrientationOf(settings),
        )
    }

    @Test
    fun `resolve picks landscape on landscape panels and auto on phones`() {
        val activity = launchKiosk() // visual context for the display lookup
        setNaturalOrientation(Configuration.ORIENTATION_LANDSCAPE)
        assertEquals(ScreenOrientation.LANDSCAPE, ScreenOrientation.resolve(activity))
        setNaturalOrientation(Configuration.ORIENTATION_PORTRAIT)
        assertEquals(ScreenOrientation.AUTO, ScreenOrientation.resolve(activity))
    }
}
