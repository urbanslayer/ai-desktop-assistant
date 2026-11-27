package dev.riko.companion.settings

import android.os.Bundle
import androidx.lifecycle.lifecycleScope
import androidx.preference.EditTextPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.asr.AsrClient
import dev.riko.companion.hub.HubClient
import dev.riko.companion.hub.HubException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Hub / ASR endpoints, keys (write-only), extra vocabulary, device name. */
class ConnectionFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_connection, rootKey)
        val s = Riko.settings

        bindText("hub_url", s.hubUrl) { s.hubUrl = it.trim() }
        bindText("asr_url", s.asrUrl) { s.asrUrl = it.trim() }
        bindText("vocabulary", s.vocabulary) { s.vocabulary = it.trim() }
        bindText("device_name", s.deviceName) { if (it.isNotBlank()) s.deviceName = it.trim() }

        bindSecret("hub_key", Riko.secure.hubKeySet()) { Riko.secure.hubKey = it }
        bindSecret("asr_key", Riko.secure.asrKeySet()) { Riko.secure.asrKey = it }

        findPreference<Preference>("test_connection")?.setOnPreferenceClickListener {
            runTest()
            true
        }
    }

    private fun bindText(key: String, current: String, save: (String) -> Unit) {
        findPreference<EditTextPreference>(key)?.apply {
            text = current
            setOnPreferenceChangeListener { _, value ->
                save(value as String)
                true // we persist through AppSettings, not the prefs XML
            }
        }
    }

    /** Write-only secret: dialog shows empty, "blank = unchanged" (contract). */
    private fun bindSecret(key: String, isSet: Boolean, save: (String) -> Unit) {
        findPreference<EditTextPreference>(key)?.apply {
            text = ""
            summary = getString(
                if (isSet) R.string.pref_secret_set else R.string.pref_secret_unset,
            )
            setOnBindEditTextListener { it.inputType = android.text.InputType.TYPE_CLASS_TEXT }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).trim()
                if (v.isNotEmpty()) {
                    save(v)
                    summary = getString(R.string.pref_secret_set)
                }
                false // never store the value in the plain prefs XML
            }
        }
    }

    private fun runTest() {
        val pref = findPreference<Preference>("test_connection")
        pref?.summary = getString(R.string.test_running)
        val hub = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }
        val asr = AsrClient(Riko.settings.asrUrl) { Riko.secure.asrKey }
        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val hubLine = try {
                if (hub.health()) getString(R.string.test_hub_ok) else "hub answered not-ok"
            } catch (e: Exception) {
                getString(R.string.test_hub_fail).format(
                    (e as? HubException)?.chipText() ?: (e.message ?: "error"),
                )
            }
            val asrLine = try {
                when {
                    !asr.configured -> "ASR: not set"
                    asr.reachable() -> getString(R.string.test_asr_ok)
                    else -> "ASR: no answer"
                }
            } catch (e: Exception) {
                getString(R.string.test_asr_fail).format(
                    (e as? HubException)?.chipText() ?: (e.message ?: "error"),
                )
            }
            withContext(Dispatchers.Main) {
                pref?.summary = getString(R.string.test_result, hubLine, asrLine)
            }
        }
    }
}
