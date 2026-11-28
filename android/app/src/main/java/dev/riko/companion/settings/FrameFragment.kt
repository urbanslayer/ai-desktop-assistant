package dev.riko.companion.settings

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import androidx.activity.result.contract.ActivityResultContracts
import androidx.preference.EditTextPreference
import androidx.preference.ListPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import androidx.preference.SwitchPreferenceCompat
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.pages.frame.SmbBrowserActivity

/**
 * A4 "Photo frame" settings section: the owner's PhotoFrame settings,
 * rebuilt on the kiosk's preference patterns. Plain values through
 * [FrameSettings] (frame_* keys); both passwords through
 * [bindStoredSecret] into the Keystore-encrypted store — the value is never
 * shown or pre-filled, matching the hub-key row.
 */
class FrameFragment : PreferenceFragmentCompat() {

    private val pickTree = registerForActivityResult(
        ActivityResultContracts.OpenDocumentTree(),
    ) { uri: Uri? ->
        if (uri == null) return@registerForActivityResult
        runCatching {
            requireContext().contentResolver.takePersistableUriPermission(
                uri, Intent.FLAG_GRANT_READ_URI_PERMISSION,
            )
        }
        Riko.frame.localTreeUri = uri.toString()
        Riko.frame.sourceType = FrameSettings.SOURCE_LOCAL
        refreshSourceRow()
        refreshLocalFolderRow()
    }

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_frame, rootKey)
        val f = Riko.frame

        findPreference<ListPreference>("frame_source")?.apply {
            value = f.sourceType
            summary = entry
            setOnPreferenceChangeListener { _, value ->
                f.sourceType = value as String
                summary = entries[entryValues.indexOf(value)]
                true
            }
        }

        findPreference<Preference>("frame_local_pick")?.setOnPreferenceClickListener {
            runCatching { pickTree.launch(null) }
            true
        }

        bindStoredText(
            findPreference("frame_nc_share_url"),
            getString(R.string.pref_frame_nc_url_hint),
            display = { Riko.frame.ncUrl },
            save = { Riko.frame.ncUrl = it },
        )
        bindStoredSecret(
            findPreference("frame_nc_password"),
            isSet = Riko.secure.ncSharePasswordSet(),
            setLabel = getString(R.string.secret_set),
            unsetLabel = getString(R.string.secret_unset),
            save = { Riko.secure.ncSharePassword = it },
        )

        bindStoredText(
            findPreference("frame_smb_host"),
            getString(R.string.pref_frame_smb_host_hint),
            display = { Riko.frame.smbHost },
            save = { Riko.frame.smbHost = it },
        )
        bindStoredText(
            findPreference("frame_smb_share"),
            getString(R.string.pref_frame_smb_share_hint),
            display = { Riko.frame.smbShare },
            save = { Riko.frame.smbShare = it },
        )
        bindStoredText(
            findPreference("frame_smb_user"),
            "",
            display = { Riko.frame.smbUser },
            save = { Riko.frame.smbUser = it },
        )
        bindStoredSecret(
            findPreference("frame_smb_password"),
            isSet = Riko.secure.smbPasswordSet(),
            setLabel = getString(R.string.secret_set),
            unsetLabel = getString(R.string.secret_unset),
            save = { Riko.secure.smbPassword = it },
        )
        findPreference<Preference>("frame_smb_browse")?.setOnPreferenceClickListener {
            startActivity(Intent(requireContext(), SmbBrowserActivity::class.java))
            true
        }

        bindInt(
            "frame_interval",
            display = { Riko.frame.intervalSeconds },
            save = { Riko.frame.intervalSeconds = it },
            min = FrameSettings.MIN_INTERVAL_SECONDS,
            max = 86_400,
        )
        bindInt(
            "frame_refresh_minutes",
            display = { Riko.frame.refreshMinutes },
            save = { Riko.frame.refreshMinutes = it },
            min = 1,
            max = 24 * 60,
        )

        findPreference<SwitchPreferenceCompat>("frame_shuffle")?.apply {
            isChecked = f.shuffle
            setOnPreferenceChangeListener { _, v -> Riko.frame.shuffle = v as Boolean; true }
        }
        findPreference<SwitchPreferenceCompat>("frame_scale_fit")?.apply {
            isChecked = f.fit
            setOnPreferenceChangeListener { _, v -> Riko.frame.fit = v as Boolean; true }
        }
        findPreference<SwitchPreferenceCompat>("frame_scale_fit_mismatched_only")?.apply {
            isChecked = f.fitMismatchedOnly
            setOnPreferenceChangeListener { _, v -> Riko.frame.fitMismatchedOnly = v as Boolean; true }
        }
        findPreference<SwitchPreferenceCompat>("frame_night_enabled")?.apply {
            isChecked = f.nightEnabled
            setOnPreferenceChangeListener { _, v -> Riko.frame.nightEnabled = v as Boolean; true }
        }
        bindHour("frame_night_start_hour", get = { Riko.frame.nightStartHour }, save = { Riko.frame.nightStartHour = it })
        bindHour("frame_night_end_hour", get = { Riko.frame.nightEndHour }, save = { Riko.frame.nightEndHour = it })
    }

    override fun onResume() {
        super.onResume()
        refreshLocalFolderRow()
    }

    /** The SAF folder the frame reads (row summary = the folder's tail). */
    private fun refreshLocalFolderRow() {
        val tree = Riko.frame.localTreeUri
        val name = if (tree.isEmpty()) {
            getString(R.string.frame_local_none)
        } else {
            // tree://.../tree/primary:Pictures/RikoFrame → "Pictures/RikoFrame"
            Uri.parse(tree).lastPathSegment?.substringAfter(':')?.replace('/', ' ') ?: tree
        }
        findPreference<Preference>("frame_local_pick")?.summary = name
    }

    private fun refreshSourceRow() {
        findPreference<ListPreference>("frame_source")?.let { it.summary = it.entry }
    }

    private fun bindInt(
        key: String,
        display: () -> Int,
        save: (Int) -> Unit,
        min: Int,
        max: Int,
    ) {
        findPreference<EditTextPreference>(key)?.apply {
            text = display().toString()
            summary = display().toString()
            setOnBindEditTextListener { it.inputType = InputType.TYPE_CLASS_NUMBER }
            setOnPreferenceChangeListener { _, value ->
                val v = (value as String).trim().toIntOrNull() ?: return@setOnPreferenceChangeListener false
                if (v < min || v > max) return@setOnPreferenceChangeListener false
                save(v)
                summary = display().toString()
                true
            }
        }
    }

    private fun bindHour(key: String, get: () -> Int, save: (Int) -> Unit) {
        findPreference<ListPreference>(key)?.apply {
            value = get().toString()
            summary = entry
            setOnPreferenceChangeListener { _, value ->
                save((value as String).toInt())
                summary = entries[entryValues.indexOf(value)]
                true
            }
        }
    }
}
