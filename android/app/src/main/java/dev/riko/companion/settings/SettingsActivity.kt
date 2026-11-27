package dev.riko.companion.settings

import android.os.Bundle
import androidx.appcompat.app.AppCompatActivity
import androidx.preference.PreferenceFragmentCompat
import dev.riko.companion.R
import dev.riko.companion.databinding.ActivitySettingsBinding

/**
 * The Settings host. Reached from the kiosk only via the gear or the 1.5 s
 * clock long-press — behind the PIN when one is set (KioskActivity gates it).
 */
class SettingsActivity : AppCompatActivity() {
    private lateinit var binding: ActivitySettingsBinding

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivitySettingsBinding.inflate(layoutInflater)
        setContentView(binding.root)
        setSupportActionBar(binding.toolbar)
        supportActionBar?.setDisplayHomeAsUpEnabled(true)
        binding.toolbar.setNavigationOnClickListener {
            if (!supportFragmentManager.popBackStackImmediate()) finish()
        }
        if (savedInstanceState == null) {
            supportFragmentManager.beginTransaction()
                .replace(R.id.settingsContainer, SettingsRootFragment())
                .commit()
        }
    }

    fun openSection(spec: SectionSpec) {
        supportFragmentManager.beginTransaction()
            .replace(R.id.settingsContainer, spec.factory())
            .addToBackStack(spec.id)
            .commit()
        binding.toolbar.title = getString(spec.titleRes)
    }

    override fun onBackPressed() {
        if (!supportFragmentManager.popBackStackImmediate()) {
            super.onBackPressed()
            return
        }
        binding.toolbar.title = getString(R.string.settings_title)
    }
}

/** Root list: one row per registry section. */
class SettingsRootFragment : PreferenceFragmentCompat() {
    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        val ctx = requireContext()
        val screen = preferenceManager.createPreferenceScreen(ctx)
        SettingsRegistry.sections.forEach { spec ->
            val pref = androidx.preference.Preference(ctx).apply {
                key = "section_" + spec.id
                title = getString(spec.titleRes)
                summary = getString(spec.summaryRes)
                isPersistent = false
                setOnPreferenceClickListener {
                    (activity as? SettingsActivity)?.openSection(spec)
                    true
                }
            }
            screen.addPreference(pref)
        }
        preferenceScreen = screen
    }
}
