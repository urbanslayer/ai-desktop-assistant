package dev.riko.companion.settings

import android.os.Bundle
import androidx.preference.ListPreference
import androidx.preference.PreferenceFragmentCompat
import androidx.preference.SwitchPreferenceCompat
import dev.riko.companion.R
import dev.riko.companion.Riko

/**
 * A5 "Presence" settings (docs/ANDROID.md): the camera on/off (off also
 * releases the camera and keeps the dashboard), the away countdown (a
 * 1-minute option exists so the behaviour can be watched live), the wake
 * greet cooldown, detector sensitivity and the debug line. Night hours are
 * deliberately NOT duplicated here — presence reuses the photo frame's
 * frame_night_* window (row points at the Photo frame section).
 */
class PresenceFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_presence, rootKey)
        val s = Riko.settings

        findPreference<SwitchPreferenceCompat>("presence_camera_on")?.apply {
            isChecked = s.presenceCameraOn
            setOnPreferenceChangeListener { _, value ->
                s.presenceCameraOn = value as Boolean
                true
            }
        }

        findPreference<ListPreference>("presence_away_minutes")?.apply {
            value = s.presenceAwayMinutes.toString()
            summary = entry
            setOnPreferenceChangeListener { pref, value ->
                s.presenceAwayMinutes = (value as String).toIntOrNull()
                    ?: Riko.settings.presenceAwayMinutes
                (pref as ListPreference).summary =
                    pref.entries[pref.entryValues.indexOf(value)]
                true
            }
        }

        findPreference<ListPreference>("presence_greet_cooldown_minutes")?.apply {
            value = s.presenceGreetCooldownMinutes.toString()
            summary = entry
            setOnPreferenceChangeListener { pref, value ->
                s.presenceGreetCooldownMinutes = (value as String).toIntOrNull()
                    ?: Riko.settings.presenceGreetCooldownMinutes
                (pref as ListPreference).summary =
                    pref.entries[pref.entryValues.indexOf(value)]
                true
            }
        }

        findPreference<ListPreference>("presence_sensitivity")?.apply {
            value = s.presenceSensitivity.toString()
            summary = entry
            setOnPreferenceChangeListener { pref, value ->
                s.presenceSensitivity = (value as String).toFloatOrNull()
                    ?: Riko.settings.presenceSensitivity
                (pref as ListPreference).summary =
                    pref.entries[pref.entryValues.indexOf(value)]
                true
            }
        }

        findPreference<SwitchPreferenceCompat>("presence_debug_line")?.apply {
            isChecked = s.presenceDebugLine
            setOnPreferenceChangeListener { _, value ->
                s.presenceDebugLine = value as Boolean
                true
            }
        }
    }
}
