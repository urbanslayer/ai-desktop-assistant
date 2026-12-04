package dev.riko.companion.settings

import android.os.Bundle
import androidx.appcompat.app.AlertDialog
import androidx.preference.EditTextPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import androidx.preference.SwitchPreference
import dev.riko.companion.BuildConfig
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.ClientId
import dev.riko.companion.core.PinHash
import dev.riko.companion.kiosk.KioskAdminReceiver
import dev.riko.companion.kiosk.KioskLockdown

/**
 * Kiosk switches behind the PIN (the activity that opened us already gated
 * it): screen-on, show-over-lock, device-owner status, lockdown toggle,
 * screen-pin fallback, settings PIN itself, and a door to Android settings.
 */
class KioskFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_kiosk, rootKey)
        val s = Riko.settings

        findPreference<SwitchPreference>("keep_screen_on")?.apply {
            isChecked = s.keepScreenOn
            setOnPreferenceChangeListener { _, value ->
                s.keepScreenOn = value as Boolean
                true
            }
        }

        findPreference<SwitchPreference>("show_over_lock")?.apply {
            isChecked = s.showOverLock
            setOnPreferenceChangeListener { _, value ->
                s.showOverLock = value as Boolean
                true
            }
        }

        // UI2: Screen orientation. Unset = the device-appropriate default
        // (landscape on the Show's naturally-landscape panel, auto on
        // phones); picking a value stores it and re-applies it live.
        findPreference<androidx.preference.ListPreference>("screen_orientation")?.apply {
            value = dev.riko.companion.core.ScreenOrientation.resolve(requireContext())
            setOnPreferenceChangeListener { _, value ->
                s.screenOrientation = value as String
                (activity as? android.app.Activity)?.let {
                    dev.riko.companion.core.ScreenOrientation.applyTo(it)
                }
                true
            }
        }

        findPreference<Preference>("device_owner_status")?.summary =
            if (KioskLockdown.isDeviceOwner(requireContext())) {
                getString(R.string.device_owner_yes)
            } else {
                getString(R.string.device_owner_no)
            }

        // MEM1: kiosk recovery after a system kill (see kiosk.KioskRecovery)
        findPreference<SwitchPreference>("kiosk_recovery_on")?.apply {
            isChecked = s.kioskRecoveryOn
            setOnPreferenceChangeListener { _, value ->
                s.kioskRecoveryOn = value as Boolean
                true
            }
        }

        // DIM1: "Dim screen after" + "Dim brightness". Summaries show the
        // STORED value (a static summary would mask it forever — owner rule):
        // "%s" lets ListPreference render the SELECTED entry, which is safe
        // even for the "N %" entries (an entry containing a literal '%' used
        // as the summary would itself be a format string and throw).
        // Edits reach the running kiosk live (no restart).
        findPreference<androidx.preference.ListPreference>("dim_after_minutes")?.apply {
            value = s.dimAfterMinutes.toString()
            summary = "%s"
            setOnPreferenceChangeListener { pref, value ->
                s.dimAfterMinutes = (value as String).toIntOrNull() ?: s.dimAfterMinutes
                pref.summary = "%s"
                dev.riko.companion.KioskActivity.live?.dimSettingsChanged()
                true
            }
        }
        findPreference<androidx.preference.ListPreference>("dim_brightness_pct")?.apply {
            value = s.dimBrightnessPct.toString()
            summary = "%s"
            setOnPreferenceChangeListener { pref, value ->
                s.dimBrightnessPct = (value as String).toIntOrNull() ?: s.dimBrightnessPct
                pref.summary = "%s"
                dev.riko.companion.KioskActivity.live?.dimSettingsChanged()
                true
            }
        }

        // MEM1: "Display over other apps" status + the system screen for it.
        // The owner grants it there himself; Riko never does it silently.
        findPreference<Preference>("overlay_status")?.apply {
            val granted = runCatching {
                android.provider.Settings.canDrawOverlays(requireContext())
            }.getOrDefault(false)
            summary = getString(
                if (granted) R.string.overlay_granted else R.string.overlay_not_granted,
            )
            setOnPreferenceClickListener {
                val intent = android.content.Intent(
                    android.provider.Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    android.net.Uri.parse("package:${requireContext().packageName}"),
                ).addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK)
                val ok = runCatching { startActivity(intent) }.isSuccess
                if (!ok) {
                    AlertDialog.Builder(requireContext())
                        .setMessage(R.string.overlay_screen_unavailable)
                        .setPositiveButton(android.R.string.ok, null)
                        .show()
                }
                true
            }
        }

        findPreference<SwitchPreference>("lockdown")?.apply {
            isEnabled = KioskLockdown.isDeviceOwner(requireContext())
            isChecked = KioskLockdown.isLocked(requireContext())
            setOnPreferenceChangeListener { _, value ->
                if (value as Boolean) KioskLockdown.enableLockdown(requireContext())
                else KioskLockdown.disableLockdown(requireContext())
                true
            }
        }

        findPreference<SwitchPreference>("screen_pin")?.apply {
            isChecked = KioskLockdown.isScreenPinActive(requireContext())
            setOnPreferenceChangeListener { _, value ->
                val act = requireActivity() as android.app.Activity
                if (value as Boolean) {
                    if (!KioskLockdown.isDeviceOwner(requireContext())) {
                        KioskLockdown.startScreenPin(act)
                    } else {
                        KioskLockdown.startLockTask(act)
                    }
                } else if (KioskLockdown.isDeviceOwner(requireContext())) {
                    KioskLockdown.stopLockTask(act)
                } else {
                    KioskLockdown.stopScreenPin(act)
                }
                true
            }
        }

        findPreference<EditTextPreference>("settings_pin")?.apply {
            text = ""
            summary = getString(
                if (s.pinHash.isEmpty()) R.string.pref_pin_summary_unset else R.string.pref_pin_summary_set,
            )
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).trim()
                s.pinHash = if (v.isEmpty()) "" else PinHash.hash(v)
                summary = getString(
                    if (s.pinHash.isEmpty()) R.string.pref_pin_summary_unset else R.string.pref_pin_summary_set,
                )
                false
            }
        }

        findPreference<Preference>("open_android_settings")?.setOnPreferenceClickListener {
            try {
                startActivity(
                    android.content.Intent(android.provider.Settings.ACTION_SETTINGS)
                        .addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK),
                )
            } catch (e: Exception) {
                AlertDialog.Builder(requireContext())
                    .setMessage(R.string.not_device_owner)
                    .setPositiveButton(android.R.string.ok, null)
                    .show()
            }
            true
        }
    }

    override fun onResume() {
        super.onResume()
        findPreference<SwitchPreference>("screen_pin")?.isChecked =
            KioskLockdown.isScreenPinActive(requireContext())
    }
}

/** Version + stable client id (the id the hub sees us as). */
class AboutFragment : PreferenceFragmentCompat() {
    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_about, rootKey)
        findPreference<Preference>("about_version")?.summary =
            "${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})"
        findPreference<Preference>("about_client_id")?.summary =
            ClientId.ensure(Riko.settings)
    }
}
