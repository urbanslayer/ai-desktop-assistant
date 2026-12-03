package dev.riko.companion.settings

import android.os.Bundle
import androidx.preference.ListPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import dev.riko.companion.R
import dev.riko.companion.Riko
import dev.riko.companion.media.MediaWatch
import dev.riko.companion.pages.dashboard.TileLayout

/**
 * A6 "Dashboard" settings (docs/ANDROID.md): how many swipeable dashboard
 * pages there are, which tile sits on which page and how often a VISIBLE
 * page re-reads its data. Defaults follow the spec: page 1 = clock + now
 * playing + the info strip (DB1), page 2 = Home Assistant. Also carries the
 * notification-listener status row — the grant itself is the owner's call.
 */
class DashboardFragment : PreferenceFragmentCompat() {

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        setPreferencesFromResource(R.xml.preferences_dashboard, rootKey)
        val s = Riko.settings

        fun bindPages(pref: ListPreference) {
            pref.value = s.dashboardPages.toString()
            pref.summary = pref.entry
            pref.setOnPreferenceChangeListener { p, value ->
                s.dashboardPages = (value as String).toIntOrNull() ?: s.dashboardPages
                (p as ListPreference).summary = p.entries[p.entryValues.indexOf(value)]
                // A page count drop re-clamps the tile choices; refresh rows.
                p.preferenceManager?.let { refreshTileRows() }
                true
            }
        }
        bindPages(findPreference<ListPreference>("dashboard_pages")!!)

        fun bindRefresh(pref: ListPreference) {
            pref.value = s.dashboardRefreshSeconds.toString()
            pref.summary = pref.entry
            pref.setOnPreferenceChangeListener { p, value ->
                s.dashboardRefreshSeconds = (value as String).toIntOrNull() ?: s.dashboardRefreshSeconds
                (p as ListPreference).summary = p.entries[p.entryValues.indexOf(value)]
                true
            }
        }
        bindRefresh(findPreference<ListPreference>("dashboard_refresh_seconds")!!)

        val layout = TileLayout.parse(s.dashboardTilePages, s.dashboardPages)
        for ((kind, key) in TILE_KEYS) {
            findPreference<ListPreference>(key)?.apply {
                value = layout.getValue(kind).toString()
                setOnPreferenceChangeListener { pref, value ->
                    val now = TileLayout.parse(s.dashboardTilePages, s.dashboardPages).toMutableMap()
                    (value as String).toIntOrNull()?.let { now[kind] = it }
                    s.dashboardTilePages = TileLayout.format(now)
                    (pref as ListPreference).value =
                        TileLayout.parse(s.dashboardTilePages, s.dashboardPages).getValue(kind).toString()
                    true
                }
            }
        }

        findPreference<Preference>("media_listener_status")?.apply {
            summary = if (MediaWatch.isGranted(requireContext())) {
                getString(R.string.listener_granted)
            } else {
                getString(R.string.listener_not_granted)
            }
            setOnPreferenceClickListener {
                MediaWatch.openAccessSettings(requireContext())
                true
            }
        }
    }

    private fun refreshTileRows() {
        val s = Riko.settings
        val layout = TileLayout.parse(s.dashboardTilePages, s.dashboardPages)
        for ((kind, key) in TILE_KEYS) {
            findPreference<ListPreference>(key)?.value = layout.getValue(kind).toString()
        }
    }

    companion object {
        private val TILE_KEYS = mapOf(
            TileLayout.CLOCK to "dash_page_clock",
            TileLayout.NOW_PLAYING to "dash_page_now_playing",
            TileLayout.STRIP to "dash_page_strip",
            TileLayout.HA to "dash_page_ha",
        )
    }
}
