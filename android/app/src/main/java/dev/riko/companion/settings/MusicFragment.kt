package dev.riko.companion.settings

import android.os.Bundle
import androidx.preference.EditTextPreference
import androidx.preference.ListPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import androidx.preference.SwitchPreference
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.media.MediaWatch
import dev.riko.companion.music.AndroidClientTools

/**
 * Settings > Music. MA2 (docs/MUSIC_ASSISTANT.md): the in-app Music
 * Assistant player (on/off with its live status, player name, optional
 * server URL fallback, codec), then the default music service the hub hears
 * as registration prefs `music_default` (Music Assistant / Spotify), idle
 * music-app eviction (MEM1) and the media-listener status. Every summary is
 * the STORED value (docs/ANDROID.md UI rule), never a static hint.
 */
class MusicFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_music, rootKey)
        val s = Riko.settings

        findPreference<SwitchPreference>("ma_player_on")?.apply {
            isChecked = s.maPlayerOn
            summary = playerSummary()
            setOnPreferenceChangeListener { p, value ->
                s.maPlayerOn = value as Boolean
                Riko.applyMusicPlayer()
                p.summary = playerSummary()
                refreshMusicDefault()
                true
            }
        }

        bindStoredText(
            findPreference<EditTextPreference>("ma_player_name"),
            blankHint = null,
            display = { s.maPlayerName },
            save = {
                s.maPlayerName = it
                Riko.applyMusicPlayer()
                findPreference<Preference>("ma_player_on")?.summary = playerSummary()
            },
        )

        bindStoredText(
            findPreference<EditTextPreference>("ma_server_url"),
            blankHint = getString(R.string.pref_ma_server_blank),
            display = { s.maServerUrl },
            save = {
                s.maServerUrl = it
                Riko.applyMusicPlayer()
                findPreference<Preference>("ma_player_on")?.summary = playerSummary()
            },
        )

        findPreference<ListPreference>("ma_codec")?.apply {
            value = s.maCodec
            summary = entry
            setOnPreferenceChangeListener { p, value ->
                s.maCodec = value as String
                (p as ListPreference).apply {
                    this.value = s.maCodec
                    summary = entry
                }
                Riko.applyMusicPlayer()
                false // value already set from the store above
            }
        }

        refreshMusicDefault()
        findPreference<ListPreference>("music_default")?.setOnPreferenceChangeListener { _, value ->
            s.musicDefault = value as String
            refreshMusicDefault()
            false
        }

        // MEM1: idle music app eviction (default ON, see music.IdlePlayerReaper)
        findPreference<SwitchPreference>("music_close_idle")?.apply {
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

    override fun onResume() {
        super.onResume()
        if (Riko.musicPlayerAllowed) {
            Riko.sendspin.statusListener = { _ ->
                view?.post { findPreference<Preference>("ma_player_on")?.summary = playerSummary() }
            }
        }
        findPreference<Preference>("ma_player_on")?.summary = playerSummary()
    }

    override fun onPause() {
        if (Riko.musicPlayerAllowed) Riko.sendspin.statusListener = null
        super.onPause()
    }

    /** The shown default is the EFFECTIVE one (what the hub receives). */
    private fun refreshMusicDefault() {
        val s = Riko.settings
        findPreference<ListPreference>("music_default")?.apply {
            value = AndroidClientTools.effectiveMusicDefault(s.musicDefault, s.maPlayerOn)
            summary = entry
        }
    }

    private fun playerSummary(): String {
        val s = Riko.settings
        if (!s.maPlayerOn) return getString(R.string.pref_ma_player_off)
        val live = if (Riko.musicPlayerAllowed) Riko.sendspin.status else ""
        val playing = if (Riko.musicPlayerAllowed) Riko.sendspin.nowPlaying else ""
        return getString(R.string.pref_ma_player_on_fmt, s.maPlayerName) +
            (if (live.isNotEmpty()) "\n$live" else "") +
            (if (playing.isNotEmpty()) "\n♪ $playing" else "")
    }
}
