package dev.riko.companion.settings

import android.os.Bundle
import androidx.appcompat.app.AlertDialog
import androidx.lifecycle.lifecycleScope
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.AppSettings
import dev.riko.companion.hub.HubClient
import dev.riko.companion.listen.ListenMode
import dev.riko.companion.listen.ListenPolicy
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Active persona: current state, list from the hub, POST /api/active. */
class PersonaFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_persona, rootKey)
        findPreference<Preference>("persona_active")?.setOnPreferenceClickListener {
            loadAndPick()
            true
        }
    }

    override fun onResume() {
        super.onResume()
        refreshSummary()
    }

    private fun refreshSummary() {
        val pref = findPreference<Preference>("persona_active") ?: return
        val hub = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }
        if (!hub.configured) {
            pref.summary = getString(R.string.persona_no_hub)
            return
        }
        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val line = runCatching { hub.state().active.name }.getOrNull()
            withContext(Dispatchers.Main) {
                pref.summary = line ?: getString(R.string.persona_no_hub)
            }
        }
    }

    private fun loadAndPick() {
        val hub = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }
        if (!hub.configured) return
        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val result: Result<Pair<List<dev.riko.companion.hub.Persona>, String>> =
                runCatching { hub.personas() to hub.state().active.id }
            withContext(Dispatchers.Main) {
                result.onSuccess { pair ->
                    val list = pair.first
                    val activeId = pair.second
                    val names = list.map { p -> p.name }.toTypedArray()
                    AlertDialog.Builder(requireContext())
                        .setTitle(R.string.persona_pick_title)
                        .setSingleChoiceItems(names, list.indexOfFirst { p -> p.id == activeId }) { dialog, which ->
                            dialog.dismiss()
                            val p = list[which]
                            if (p.id == activeId) return@setSingleChoiceItems
                            viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
                                runCatching { hub.setActive(p.id) }
                                withContext(Dispatchers.Main) {
                                    refreshSummary()
                                }
                            }
                        }
                        .setNegativeButton(android.R.string.cancel, null)
                        .show()
                }
            }
        }
    }
}

/**
 * Listen mode + the A2 seams (name aliases, follow-up window are stored now
 * so A2 can implement continuous listening on top of them).
 */
class VoiceFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_voice, rootKey)
        val s = Riko.settings

        findPreference<androidx.preference.ListPreference>("listen_mode")?.apply {
            entries = arrayOf(
                getString(R.string.mode_ptt),
                getString(R.string.mode_always),
                getString(R.string.mode_wake),
            )
            entryValues = arrayOf(
                AppSettings.MODE_PUSH_TO_TALK, AppSettings.MODE_ALWAYS, AppSettings.MODE_WAKE_WORD,
            )
            value = s.listenMode
            fun noteFor(raw: String): String =
                if (ListenPolicy.effectiveMode(raw) != ListenPolicy.fromSetting(raw)) {
                    getString(R.string.mode_fallback_note)
                } else {
                    ""
                }

            summary = noteFor(s.listenMode)
            setOnPreferenceChangeListener { _, value ->
                val raw = value as String
                s.listenMode = raw
                summary = noteFor(raw)
                true
            }
        }

        findPreference<androidx.preference.EditTextPreference>("name_aliases")?.apply {
            text = s.nameAliases
            summary = s.nameAliases.ifBlank { getString(R.string.pref_name_aliases_summary) }
            setOnPreferenceChangeListener { _, value ->
                s.nameAliases = (value as String).trim()
                // Show what the store now holds; hint only while blank.
                summary = s.nameAliases.ifBlank { getString(R.string.pref_name_aliases_summary) }
                true
            }
        }

        findPreference<androidx.preference.EditTextPreference>("follow_up_seconds")?.apply {
            text = s.followUpSeconds.toString()
            summary = s.followUpSeconds.toString()
            setOnBindEditTextListener {
                it.inputType = android.text.InputType.TYPE_CLASS_NUMBER
            }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).toIntOrNull() ?: return@setOnPreferenceChangeListener false
                s.followUpSeconds = v.coerceIn(0, 120)
                summary = s.followUpSeconds.toString()
                true
            }
        }
    }
}

/** Avatar pane placement + width (A3 renders into this exact pane). */
class AvatarFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_avatar, rootKey)
        val s = Riko.settings

        findPreference<androidx.preference.Preference>("avatar_status")?.summary =
            s.avatarStatus.ifEmpty { getString(R.string.pref_avatar_status_live) }

        findPreference<androidx.preference.ListPreference>("avatar_side")?.apply {
            entryValues = arrayOf(
                AppSettings.AVATAR_LEFT, AppSettings.AVATAR_RIGHT, AppSettings.AVATAR_OFF,
            )
            entries = arrayOf(
                getString(R.string.avatar_left),
                getString(R.string.avatar_right),
                getString(R.string.avatar_off),
            )
            value = s.avatarSide
            setOnPreferenceChangeListener { _, value ->
                s.avatarSide = value as String
                true
            }
        }

        findPreference<androidx.preference.EditTextPreference>("avatar_width")?.apply {
            text = s.avatarWidthPct.toString()
            summary = s.avatarWidthPct.toString()
            setOnBindEditTextListener {
                it.inputType = android.text.InputType.TYPE_CLASS_NUMBER
            }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).toIntOrNull() ?: return@setOnPreferenceChangeListener false
                s.avatarWidthPct = v.coerceIn(10, 90)
                summary = s.avatarWidthPct.toString()
                true
            }
        }
    }
}
