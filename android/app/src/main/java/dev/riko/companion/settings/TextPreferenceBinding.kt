package dev.riko.companion.settings

import androidx.preference.EditTextPreference

/**
 * Binds a plain-text preference to the SAME store [AppSettings] uses
 * (`riko_prefs`): the row summary shows the STORED value, and the
 * example hint only while the value is blank. The edit dialog opens
 * pre-filled with the stored value.
 *
 * Owner bug this fixes: a static `android:summary` hint in the XML made the
 * Hub URL row show `http://192.0.2.51:8002` forever, even after the real URL
 * was saved (the value itself persisted fine in `riko_prefs`).
 *
 * After a change, the summary re-reads [display] — exactly what the store
 * now holds (normalised by AppSettings) — so the row can never drift from
 * reality again.
 */
internal fun bindStoredText(
    pref: EditTextPreference?,
    blankHint: String?,
    display: () -> String,
    save: (String) -> Unit,
) {
    pref?.apply {
        text = display()
        summary = display().ifBlank { blankHint ?: "" }
        setOnPreferenceChangeListener { _, value ->
            save(value as String)
            summary = display().ifBlank { blankHint ?: "" }
            true
        }
    }
}
