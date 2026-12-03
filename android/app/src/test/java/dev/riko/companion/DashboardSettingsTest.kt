package dev.riko.companion

import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.KeyValueStore
import dev.riko.companion.pages.dashboard.TileLayout
import dev.riko.companion.settings.DashboardFragment
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner

/**
 * A6 settings bindings (the frame/settings rule: rows show STORED values):
 * page count, refresh interval, per-tile page choices and the notification-
 * listener status row (granted/not granted + the exact adb grant command).
 */
@RunWith(RobolectricTestRunner::class)
class DashboardSettingsTest {

    private val app: android.app.Application
        get() = androidx.test.core.app.ApplicationProvider.getApplicationContext()

    @Test
    fun `stored defaults follow the spec`() {
        val s = AppSettings(KeyValueStore.MapStore())
        assertEquals(2, s.dashboardPages)
        assertEquals(10, s.dashboardRefreshSeconds)
        val layout = TileLayout.parse(s.dashboardTilePages, s.dashboardPages)
        assertEquals(listOf(TileLayout.CLOCK, TileLayout.NOW_PLAYING, TileLayout.STRIP), TileLayout.tilesForPage(layout, 1))
        assertEquals(listOf(TileLayout.HA), TileLayout.tilesForPage(layout, 2))
    }

    @Test
    fun `stored values are clamped to legal ranges`() {
        val s = AppSettings(KeyValueStore.MapStore())
        s.dashboardPages = 9
        assertEquals(3, s.dashboardPages)
        s.dashboardPages = 0
        assertEquals(1, s.dashboardPages)
        s.dashboardRefreshSeconds = 1
        assertEquals(AppSettings.MIN_DASHBOARD_REFRESH_S, s.dashboardRefreshSeconds)
    }

    @Test
    fun `dashboard section rows show stored values`() {
        Riko.init(app)
        Riko.settings.dashboardPages = 3
        Riko.settings.dashboardRefreshSeconds = 30
        // DB1: a pre-DB1 saved layout (timers=3) shows on the strip's row.
        Riko.settings.dashboardTilePages = "clock=2;now_playing=1;timers=3;ha=1"

        val activity = Robolectric.buildActivity(SettingsActivity::class.java).setup().get()
        activity.openSection(SettingsRegistry.sections.first { it.id == "dashboard" })
        activity.supportFragmentManager.executePendingTransactions()
        val fragment = activity.supportFragmentManager
            .findFragmentById(R.id.settingsContainer) as DashboardFragment

        val pages = fragment.findPreference<androidx.preference.ListPreference>("dashboard_pages")!!
        assertEquals("3", pages.value)
        val refresh = fragment.findPreference<androidx.preference.ListPreference>("dashboard_refresh_seconds")!!
        assertEquals("30", refresh.value)
        assertEquals("30 seconds", refresh.summary)

        assertEquals("2", fragment.findPreference<androidx.preference.ListPreference>("dash_page_clock")!!.value)
        assertEquals("1", fragment.findPreference<androidx.preference.ListPreference>("dash_page_now_playing")!!.value)
        assertEquals("3", fragment.findPreference<androidx.preference.ListPreference>("dash_page_strip")!!.value)
        assertEquals("1", fragment.findPreference<androidx.preference.ListPreference>("dash_page_ha")!!.value)

        // listener row: nothing grants it in a test process → not granted + adb cmd
        val listener = fragment.findPreference<androidx.preference.Preference>("media_listener_status")!!
        val summary = listener.summary.toString()
        assertTrue("expected not-granted wording, got: $summary", summary.startsWith("not granted"))
        assertTrue(
            "expected the exact grant command",
            summary.contains(
                "adb shell cmd notification allow_listener " +
                    "dev.riko.companion/dev.riko.companion.media.MediaWatch",
            ),
        )

        Riko.settings.dashboardPages = 2
        Riko.settings.dashboardRefreshSeconds = 10
        Riko.settings.dashboardTilePages = ""
    }
}
