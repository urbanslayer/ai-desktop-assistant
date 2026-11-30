package dev.riko.companion

import android.Manifest
import android.content.Context
import android.os.SystemClock
import android.view.MotionEvent
import android.widget.TextView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * A7d feedback (owner: PTT "didn't really respond … until i tried to refresh
 * the app"): a press while a turn is in flight must ANSWER with a chip (the
 * old code returned silently — pressed buttons vanished), and a busy flag
 * that never got its terminal (stuck page/clip) must self-heal via the
 * watchdog instead of killing the mic forever — the state only an app
 * refresh used to fix.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class BusyFeedbackTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()

    private fun touch(activity: KioskActivity, action: Int) {
        val mic = activity.findViewById<android.view.View>(R.id.micBtn)
        mic.dispatchTouchEvent(
            MotionEvent.obtain(SystemClock.uptimeMillis(), SystemClock.uptimeMillis(), action, 10f, 10f, 0),
        )
    }

    @Test
    fun `press while a turn is in flight answers with a chip, never silence`() {
        Riko.settings.hubUrl = ""
        shadowOf(ctx as android.app.Application).grantPermissions(Manifest.permission.RECORD_AUDIO)
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                activity.onBusy(true)                      // a turn is running
                touch(activity, MotionEvent.ACTION_DOWN)   // owner presses PTT
                val chip = activity.findViewById<TextView>(R.id.chip).text.toString()
                assertEquals("still thinking…", chip)
                touch(activity, MotionEvent.ACTION_UP)
            }
        }
    }

    @Test
    fun `stuck busy self-heals via the watchdog instead of needing a refresh`() {
        Riko.settings.hubUrl = ""
        shadowOf(ctx as android.app.Application).grantPermissions(Manifest.permission.RECORD_AUDIO)
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                activity.onBusy(true)
                // nothing ever posts the terminal — push the clock past the cap
                shadowOf(android.os.Looper.getMainLooper())
                    .idleFor(java.time.Duration.ofMillis(180_001))
                val chip = activity.findViewById<TextView>(R.id.chip).text.toString()
                assertEquals("no answer — reset", chip)
                // PTT works again right after the reset:
                touch(activity, MotionEvent.ACTION_DOWN)
                val chip2 = activity.findViewById<TextView>(R.id.chip).text.toString()
                assertTrue("mic should answer again: $chip2", chip2 != "no answer — reset")
                touch(activity, MotionEvent.ACTION_UP)
            }
        }
    }
}
