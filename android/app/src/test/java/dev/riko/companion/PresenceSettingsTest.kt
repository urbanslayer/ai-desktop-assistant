package dev.riko.companion

import android.content.pm.PackageManager
import androidx.preference.ListPreference
import androidx.preference.SwitchPreferenceCompat
import dev.riko.companion.core.AppSettings
import dev.riko.companion.presence.CameraPort
import dev.riko.companion.presence.PresenceAnalyzer
import dev.riko.companion.presence.PresenceManager
import dev.riko.companion.presence.PresenceState
import dev.riko.companion.presence.RikoChip
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import java.nio.ByteBuffer

/**
 * A5 settings contract (docs/ANDROID.md): the Presence section binds the
 * STORED values (camera on/off, away_minutes with the 1-minute option,
 * greet cooldown, sensitivity, debug line) and edits write straight back —
 * same seam as the A4 frame section. Also keeps a small end-to-end seam:
 * the PresenceManager effect→sink contract the activity implements (wake
 * greets only via the cooldown, night wakes silently).
 */
@RunWith(RobolectricTestRunner::class)
class PresenceSettingsTest {

    private val app: android.content.Context
        get() = androidx.test.core.app.ApplicationProvider.getApplicationContext()

    private fun openPresence(): androidx.preference.PreferenceFragmentCompat {
        Riko.init(app)
        val activity = Robolectric.buildActivity(SettingsActivity::class.java).setup().get()
        activity.openSection(SettingsRegistry.sections.first { it.id == "presence" })
        activity.supportFragmentManager.executePendingTransactions()
        return activity.supportFragmentManager
            .findFragmentById(R.id.settingsContainer) as androidx.preference.PreferenceFragmentCompat
    }

    @Test
    fun `presence rows show stored values`() {
        Riko.init(app)
        Riko.settings.presenceCameraOn = false
        Riko.settings.presenceAwayMinutes = 1 // the live-watch minimum exists
        Riko.settings.presenceGreetCooldownMinutes = 15
        Riko.settings.presenceSensitivity = 0.7f
        Riko.settings.presenceDebugLine = true

        val f = openPresence()
        assertFalse(f.findPreference<SwitchPreferenceCompat>("presence_camera_on")!!.isChecked)
        assertEquals("1 minute", f.findPreference<ListPreference>("presence_away_minutes")!!.summary)
        assertEquals("15 minutes", f.findPreference<ListPreference>("presence_greet_cooldown_minutes")!!.summary)
        assertEquals("High", f.findPreference<ListPreference>("presence_sensitivity")!!.summary)
        assertTrue(f.findPreference<SwitchPreferenceCompat>("presence_debug_line")!!.isChecked)

        // defaults are the docs' contract (5 / 60 / 23-07 shared window)
        val fresh = AppSettings(dev.riko.companion.core.KeyValueStore.MapStore())
        assertEquals(5, fresh.presenceAwayMinutes)
        assertEquals(60, fresh.presenceGreetCooldownMinutes)
        assertTrue(fresh.presenceCameraOn)

        Riko.settings.presenceCameraOn = true
        Riko.settings.presenceAwayMinutes = 5
        Riko.settings.presenceGreetCooldownMinutes = 60
        Riko.settings.presenceSensitivity = 0.5f
        Riko.settings.presenceDebugLine = false
    }

    @Test
    fun `row edits write through to settings`() {
        val f = openPresence()
        val away = f.findPreference<ListPreference>("presence_away_minutes")!!
        assertTrue(away.callChangeListener("2"))
        assertEquals(2, Riko.settings.presenceAwayMinutes)
        val cam = f.findPreference<SwitchPreferenceCompat>("presence_camera_on")!!
        assertTrue(cam.callChangeListener(false))
        assertFalse(Riko.settings.presenceCameraOn)
        Riko.settings.presenceCameraOn = true
        Riko.settings.presenceAwayMinutes = 5
    }

    /** A quiet fake port: records only, never a real camera. */
    private class QuietPort : CameraPort {
        val events = mutableListOf<String>()
        override fun available() = true
        override fun running() = events.count { it == "open" } > events.count { it == "close" }
        override fun start(
            onFrame: (Int, Int, Int, ByteBuffer) -> Unit,
            onStatus: (String) -> Unit,
        ): Boolean {
            events += "open"
            return true
        }

        override fun stop() {
            events += "close"
        }
    }

    private class Sink : PresenceManager.Listener {
        val effects = mutableListOf<PresenceState.Effect>()
        override fun onEffects(effects: List<PresenceState.Effect>) {
            this.effects += effects
        }

        override fun onChip(chip: RikoChip) = Unit
        override fun onDebugLine(line: String?) = Unit
        override fun onPresenceLog(line: String) = Unit
    }

    @Test
    fun `manager wake path matches the effect sink the activity uses`() {
        Riko.init(app)
        Riko.settings.presenceAwayMinutes = 1
        Riko.settings.presenceGreetCooldownMinutes = 60
        Riko.settings.presenceLastGreetingMs = 0L
        var now = 10_000_000L
        val port = QuietPort()
        val sink = Sink()
        val m = PresenceManager(
            Riko.settings, Riko.frame, port, PresenceAnalyzer(clock = { now }),
            clock = { now },
            hour = { 12 },
            permission = { PackageManager.PERMISSION_GRANTED },
            mainPost = { it() },
            listener = sink,
        )
        m.onActivityResume()
        m.onTick()
        m.noteGreeting() // startup greeting happened (activity: onGreetingShown)
        repeat(65) { now += 1_000; m.onTick() }
        assertEquals(PresenceState.State.AWAY, m.state.state)
        sink.effects.clear()
        m.onTouch() // activity: dispatchTouchEvent → onTouch
        // The activity's onEffects path: IdleScreen(false) + Wake(greet=false
        // while the startup greeting is inside the cooldown).
        assertEquals(true, sink.effects.contains(PresenceState.Effect.IdleScreen(false)))
        assertEquals(listOf(false), sink.effects.filterIsInstance<PresenceState.Effect.Wake>().map { it.greet })
        Riko.settings.presenceLastGreetingMs = 0L
    }
}
