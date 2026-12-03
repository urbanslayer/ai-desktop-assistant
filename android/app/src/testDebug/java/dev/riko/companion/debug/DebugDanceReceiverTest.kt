package dev.riko.companion.debug

import android.content.Context
import android.content.Intent
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.KioskActivity
import org.junit.Assert.assertNull
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** MA6b debug seam: without a live kiosk the dance inject is a logged no-op. */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class DebugDanceReceiverTest {

    @Test
    fun `no live kiosk - inject is dropped without a crash`() {
        val ctx: Context = ApplicationProvider.getApplicationContext()
        assertNull(KioskActivity.live)
        DebugDanceReceiver().onReceive(ctx, Intent().putExtra("on", true))
        DebugDanceReceiver().onReceive(ctx, Intent().putExtra("on", "real"))
        DebugDanceReceiver().onReceive(ctx, Intent())
    }
}
