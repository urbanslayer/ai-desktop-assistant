package dev.riko.companion.settings

import androidx.preference.EditTextPreference

/**
 * A4: same pattern as ConnectionFragment's hub-key row for values that live
 * in [dev.riko.companion.core.SecureStore] instead of plain prefs: the row
 * summary shows only "set" / "not set" — the value itself is never rendered
 * (passwords must never appear in plain prefs or on screen in clear text
 * here; kiosk is a shared screen).
 */
internal fun bindStoredSecret(
    pref: EditTextPreference?,
    isSet: Boolean,
    setLabel: String,
    unsetLabel: String,
    save: (String) -> Unit,
) {
    pref?.apply {
        text = "" // never pre-fill with the stored secret
        summary = if (isSet) setLabel else unsetLabel
        setOnBindEditTextListener {
            it.inputType = android.text.InputType.TYPE_CLASS_TEXT or
                android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        setOnPreferenceChangeListener { _, value ->
            val v = (value as String).trim()
            save(v)
            summary = if (v.isNotEmpty()) setLabel else unsetLabel
            true
        }
    }
}
