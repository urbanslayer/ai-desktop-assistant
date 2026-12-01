package dev.riko.companion.core

import android.app.Activity
import android.content.Context
import android.content.pm.ActivityInfo
import android.content.res.Configuration
import dev.riko.companion.Riko

/**
 * UI2 (owner incident 1 Dec): the Show flipped to portrait under
 * KioskActivity because system auto-rotate came back ON outside the app —
 * the kiosk never had an opinion about orientation, so the ROM's decided.
 * The app is now robust instead: Settings > Kiosk "Screen orientation"
 * (auto / landscape / portrait). Default: **landscape when the device's
 * natural orientation is landscape** (the Echo Show panel is 960x480
 * landscape — the layouts, the 96 dp reach maths and the reviewer's
 * geometry contracts are all built for it), **auto elsewhere** (phones may
 * be held either way). Applied via `requestedOrientation` by KioskActivity
 * and SettingsActivity so neither screen can be spun by the sensor.
 */
object ScreenOrientation {

    const val AUTO = "auto"
    const val LANDSCAPE = "landscape"
    const val PORTRAIT = "portrait"

    /** The panel's built-in orientation (not the current rotation). */
    fun naturalIsLandscape(ctx: Context): Boolean {
        val d = displayOf(ctx)
            ?: return ctx.resources.configuration.orientation ==
                Configuration.ORIENTATION_LANDSCAPE
        val natural = naturalOrientationApi30(d)
        return if (natural >= 0) {
            natural == Configuration.ORIENTATION_LANDSCAPE
        } else {
            naturalIsLandscapeLegacy(d)
        }
    }

    /**
     * `Display.getNaturalOrientation()` is API 30 and this module compiles
     * below that — reflect, and return -1 where it does not exist (the
     * rotation-based fallback below handles those devices).
     */
    private fun naturalOrientationApi30(d: android.view.Display): Int = try {
        d.javaClass.getMethod("getNaturalOrientation")
            .invoke(d) as Int
    } catch (e: Exception) {
        -1
    }

    @Suppress("DEPRECATION")
    private fun displayOf(ctx: Context): android.view.Display? = try {
        if (android.os.Build.VERSION.SDK_INT >= 30) {
            ctx.display
        } else {
            (ctx.getSystemService(Context.WINDOW_SERVICE) as? android.view.WindowManager)
                ?.defaultDisplay
        }
    } catch (e: Exception) {
        // Non-visual contexts (Application) have no display on API 30+.
        try {
            (ctx.getSystemService(Context.WINDOW_SERVICE) as? android.view.WindowManager)
                ?.defaultDisplay
        } catch (e2: Exception) {
            null
        }
    }

    /** Pre-R: undo the current rotation on the real display size. */
    @Suppress("DEPRECATION")
    private fun naturalIsLandscapeLegacy(d: android.view.Display): Boolean {
        val metrics = android.util.DisplayMetrics()
        d.getRealMetrics(metrics)
        val rotated = d.rotation == android.view.Surface.ROTATION_90 ||
            d.rotation == android.view.Surface.ROTATION_270
        val w = if (rotated) metrics.heightPixels else metrics.widthPixels
        val h = if (rotated) metrics.widthPixels else metrics.heightPixels
        return w >= h
    }

    /** Stored setting, or the device-appropriate default when unset (""). */
    fun resolve(ctx: Context): String = when (Riko.settings.screenOrientation) {
        LANDSCAPE, PORTRAIT, AUTO -> Riko.settings.screenOrientation
        else -> if (naturalIsLandscape(ctx)) LANDSCAPE else AUTO
    }

    /** AUTO follows the system, so it asks WindowManager for nothing. */
    fun requestedOrientation(mode: String): Int = when (mode) {
        LANDSCAPE -> ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
        PORTRAIT -> ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
        else -> ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
    }

    fun applyTo(activity: Activity) {
        // Explicit setter call: the property syntax needs the API 30 getter.
        @Suppress("DEPRECATION")
        activity.setRequestedOrientation(requestedOrientation(resolve(activity)))
    }
}
