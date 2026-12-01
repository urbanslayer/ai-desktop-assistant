package dev.riko.companion.settings

import android.os.Bundle
import androidx.preference.ListPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.media.MediaWatch
import dev.riko.companion.music.TidalHandoff

/**
 * T2 "Music" settings (docs/ANDROID.md round T2): which service she defaults
 * to when music is asked for WITHOUT naming one on this device, plus the
 * TIDAL app / media-listener status rows the hand-off depends on. The choice
 * travels to the hub as registration prefs `music_default` (docs/API.md).
 */
class MusicFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_music, rootKey)
        val s = Riko.settings
        val tidalInstalled = TidalHandoff.isInstalled(requireContext())

        findPreference<ListPreference>("music_default")?.apply {
            value = s.musicDefault
            summary = entry ?: getString(R.string.pref_music_default_summary)
            setOnPreferenceChangeListener { p, value ->
                s.musicDefault = (value as String)
                (p as ListPreference).apply {
                    this.value = s.musicDefault
                    summary = entry ?: getString(R.string.pref_music_default_summary)
                }
                true
            }
        }

        findPreference<Preference>("tidal_app_status")?.summary =
            if (tidalInstalled) getString(R.string.tidal_installed)
            else getString(R.string.tidal_not_installed)

        // MEM1: idle music app eviction (default ON, see music.IdlePlayerReaper)
        findPreference<androidx.preference.SwitchPreference>("music_close_idle")?.apply {
            isChecked = s.musicCloseIdle
            setOnPreferenceChangeListener { _, value ->
                s.musicCloseIdle = value as Boolean
                true
            }
        }

        findPreference<Preference>("media_listener_status")?.apply {
            summary = if (MediaWatch.isGranted(requireContext())) {
                getString(R.string.listener_granted)
            } else {
                getString(R.string.listener_not_granted)
            }
            setOnPreferenceClickListener {
                MediaWatch.openAccessSettings(requireContext())
                true
            }
        }

        findPreference<Preference>("music_now_playing_hint")?.summary =
            getString(R.string.pref_music_now_playing_summary)
    }
}
