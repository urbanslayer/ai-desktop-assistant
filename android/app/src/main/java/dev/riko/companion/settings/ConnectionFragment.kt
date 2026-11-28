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
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Hub / ASR endpoints, keys (write-only), extra vocabulary, device name. */
class ConnectionFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_connection, rootKey)
        val s = Riko.settings

        // Plain-text rows read AND write the same riko_prefs store AppSettings
        // uses; the row shows the stored value, the example hint only while
        // blank (owner bug: a static XML summary showed the hint forever).
        bindStoredText(
            findPreference("hub_url"), getString(R.string.pref_hub_url_hint),
            display = { s.hubUrl }, save = { s.hubUrl = it.trim() },
        )
        bindStoredText(
            findPreference("asr_url"), getString(R.string.pref_asr_url_hint),
            display = { s.asrUrl }, save = { s.asrUrl = it.trim() },
        )
        bindStoredText(
            findPreference("vocabulary"), getString(R.string.pref_vocabulary_summary),
            display = { s.vocabulary }, save = { s.vocabulary = it.trim() },
        )
        bindStoredText(
            findPreference("device_name"), null,
            display = { s.deviceName }, save = { if (it.isNotBlank()) s.deviceName = it.trim() },
        )

        bindSecret("hub_key", Riko.secure.hubKeySet()) { Riko.secure.hubKey = it }
        bindSecret("asr_key", Riko.secure.asrKeySet()) { Riko.secure.asrKey = it }

        findPreference<Preference>("test_connection")?.setOnPreferenceClickListener {
            runTest()
            true
        }
    }

    /** Write-only secret: dialog shows empty, "blank = unchanged" (contract).
     *  The row only ever says Set / Not set — never the value or its length. */
    private fun bindSecret(key: String, isSet: Boolean, save: (String) -> Unit) {
        findPreference<EditTextPreference>(key)?.apply {
            text = ""
            summary = getString(
                if (isSet) R.string.pref_secret_set else R.string.pref_secret_unset,
            )
            dialogMessage = getString(R.string.pref_secret_dialog_hint)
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
                hubFailureLine(e)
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

    /** A 401 is never a mystery: say plainly that the hub key is wrong. */
    private fun hubFailureLine(e: Exception): String =
        if ((e as? HubException)?.kind == HubErrorKind.UNAUTHORIZED) {
            getString(R.string.hub_key_wrong)
        } else {
            getString(R.string.test_hub_fail).format(
                (e as? HubException)?.chipText() ?: (e.message ?: "error"),
            )
        }
}
