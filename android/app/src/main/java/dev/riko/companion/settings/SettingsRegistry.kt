package dev.riko.companion.settings

import androidx.preference.PreferenceFragmentCompat
import dev.riko.companion.R

/**
 * Settings sections work exactly like pages (docs/ANDROID.md Architecture):
 * one PreferenceFragmentCompat + one XML per section; a later round adds a
 * section by adding its own fragment + XML plus ONE registry line here.
 */
data class SectionSpec(
    val id: String,
    val titleRes: Int,
    val summaryRes: Int,
    val factory: () -> PreferenceFragmentCompat,
)

object SettingsRegistry {
    val sections: List<SectionSpec> = listOf(
        SectionSpec(
            "connection", R.string.cat_connection, R.string.pref_test_summary,
            { ConnectionFragment() },
        ),
        SectionSpec(
            "persona", R.string.cat_persona, R.string.pref_persona_title,
            { PersonaFragment() },
        ),
        SectionSpec(
            "voice", R.string.cat_voice, R.string.pref_listen_mode_title,
            { VoiceFragment() },
        ),
        SectionSpec(
            "avatar", R.string.cat_avatar, R.string.pref_avatar_side_title,
            { AvatarFragment() },
        ),
        SectionSpec(
            "frame", R.string.cat_frame, R.string.pref_frame_title,
            { FrameFragment() },
        ),
        SectionSpec(
            "presence", R.string.cat_presence, R.string.pref_presence_summary,
            { PresenceFragment() },
        ),
        SectionSpec(
            "dashboard", R.string.cat_dashboard, R.string.pref_dash_pages_title,
            { DashboardFragment() },
        ),
        SectionSpec(
            "music", R.string.cat_music, R.string.pref_music_section_summary,
            { MusicFragment() },
        ),
        SectionSpec(
            "kiosk", R.string.cat_kiosk, R.string.pref_keep_screen_on_title,
            { KioskFragment() },
        ),
        SectionSpec(
            "about", R.string.cat_about, R.string.pref_version_title,
            { AboutFragment() },
        ),
    )
}
