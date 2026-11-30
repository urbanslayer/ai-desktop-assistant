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
import dev.riko.companion.listen.WakeWordStore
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
            // A2: every mode runs as itself — no more fallback note.
            fun labelFor(raw: String): String = when (raw) {
                AppSettings.MODE_ALWAYS -> getString(R.string.mode_always)
                AppSettings.MODE_WAKE_WORD -> getString(R.string.mode_wake)
                else -> getString(R.string.mode_ptt)
            }

            summary = labelFor(s.listenMode)
            setOnPreferenceChangeListener { _, value ->
                s.listenMode = value as String
                summary = labelFor(s.listenMode)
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

        findPreference<androidx.preference.SwitchPreference>("name_gate_any_persona")?.apply {
            isChecked = s.nameGateAnyPersona
            setOnPreferenceChangeListener { _, value ->
                s.nameGateAnyPersona = value as Boolean
                true
            }
        }

        // A7: openWakeWord sensitivity (detector threshold; applied when the
        // listen controller is next rebuilt — same as the VAD numbers).
        // A7b: this is the FALLBACK base; heads that ship wakeword.threshold
        // use theirs + the slider offset below.
        findPreference<androidx.preference.EditTextPreference>("wake_word_threshold")?.apply {
            text = s.wakeThreshold.toString()
            setOnBindEditTextListener {
                it.inputType = android.text.InputType.TYPE_CLASS_NUMBER or
                    android.text.InputType.TYPE_NUMBER_FLAG_DECIMAL
            }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).toFloatOrNull() ?: return@setOnPreferenceChangeListener false
                if (v < 0.2f || v > 0.9f) return@setOnPreferenceChangeListener false
                s.wakeThreshold = v
                summary = s.wakeThreshold.toString()
                true
            }
        }

        // A7b: sensitivity slider = offset [-0.2, +0.2] around each head's
        // trained threshold (raw seekbar 0..40 -> (v-20)/100).
        findPreference<androidx.preference.SeekBarPreference>("wake_word_sensitivity")?.apply {
            value = (s.wakeSensitivity * 100).toInt() + 20
            summary = getString(
                R.string.pref_wake_sensitivity_summary,
                "%+.2f".format(s.wakeSensitivity),
            )
            setOnPreferenceChangeListener { _, value ->
                s.wakeSensitivity = ((value as Int) - 20) / 100f
                summary = getString(
                    R.string.pref_wake_sensitivity_summary,
                    "%+.2f".format(s.wakeSensitivity),
                )
                true
            }
        }

        // A7e: opt-in wake-clip store (see WakeClipStore). The summary says
        // plainly that clips stay on the device — no automatic upload.
        findPreference<androidx.preference.SwitchPreference>("wake_save_clips")?.apply {
            fun labelFor(on: Boolean): String = getString(
                if (on) R.string.pref_wake_save_clips_on_summary
                else R.string.pref_wake_save_clips_summary,
            )
            isChecked = s.wakeSaveClips
            summary = labelFor(s.wakeSaveClips)
            setOnPreferenceChangeListener { _, value ->
                s.wakeSaveClips = value as Boolean
                summary = labelFor(s.wakeSaveClips)
                true
            }
        }

        findPreference<androidx.preference.EditTextPreference>("vad_threshold")?.apply {
            text = s.vadThreshold.toString()
            summary = s.vadThreshold.toString()
            setOnBindEditTextListener {
                it.inputType = android.text.InputType.TYPE_CLASS_NUMBER or
                    android.text.InputType.TYPE_NUMBER_FLAG_DECIMAL
            }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).toFloatOrNull() ?: return@setOnPreferenceChangeListener false
                if (v < 0.2f || v > 0.9f) return@setOnPreferenceChangeListener false
                s.vadThreshold = v
                summary = s.vadThreshold.toString()
                true
            }
        }

        findPreference<androidx.preference.EditTextPreference>("vad_silence_ms")?.apply {
            text = s.vadSilenceMs.toString()
            summary = s.vadSilenceMs.toString()
            setOnBindEditTextListener {
                it.inputType = android.text.InputType.TYPE_CLASS_NUMBER
            }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).toIntOrNull() ?: return@setOnPreferenceChangeListener false
                s.vadSilenceMs = v
                summary = s.vadSilenceMs.toString()
                true
            }
        }
    }

    override fun onResume() {
        super.onResume()
        refreshWakeStatus()
    }

    /**
     * A7: per persona, show whether the on-device openWakeWord head is the
     * active gate or we fall back to the text name gate. A head is "active"
     * only when the hub advertises one for the persona AND it is cached; any
     * other state (no advertisement, hub 404, not synced yet) → text gate.
     */
    private fun refreshWakeStatus() {
        val pref = findPreference<Preference>("wake_word_status") ?: return
        val app = requireContext().applicationContext
        val hub = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }
        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val store = WakeWordStore(java.io.File(app.filesDir, "wakeword"))
            val cached = runCatching { store.heads() }.getOrDefault(emptyMap())
            val lines: List<String> = if (!hub.configured) emptyList() else
                runCatching { hub.personas() }.getOrDefault(emptyList()).map { p ->
                    val w = p.wakeword
                    when {
                        w == null -> "${p.name}: ${app.getString(R.string.wake_gate_text)}"
                        cached.containsKey(p.id) ->
                            "${p.name}: ${app.getString(R.string.wake_gate_head, w.phrase)}"
                        else ->
                            "${p.name}: ${app.getString(R.string.wake_gate_pending, w.phrase)}"
                    }
                }
            withContext(Dispatchers.Main) {
                pref.summary = if (lines.isEmpty()) {
                    app.getString(R.string.wake_gate_none)
                } else {
                    lines.joinToString("\n")
                }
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

        // UX1: one reply bubble. The switch only flips the store — the
        // routing (page vs native vs none) is decided per line at show time.
        findPreference<androidx.preference.SwitchPreference>("speech_bubble")?.apply {
            isChecked = s.speechBubble
            setOnPreferenceChangeListener { _, value ->
                s.speechBubble = value as Boolean
                true
            }
        }
    }
}
