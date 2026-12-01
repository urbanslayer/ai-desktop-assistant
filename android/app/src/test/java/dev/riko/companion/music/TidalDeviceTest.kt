package dev.riko.companion.music

import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.core.AppSettings
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf

/**
 * T2 device-side pieces that need a real Android runtime: the VIEW intent
 * shape handed to the TIDAL app, the "register only when installed" gate,
 * and the Settings > Music default persisted through AppSettings.
 */
@RunWith(RobolectricTestRunner::class)
class TidalDeviceTest {

    private lateinit var app: Context

    @Before
    fun setUp() {
        app = ApplicationProvider.getApplicationContext()
    }

    @After
    fun tearDown() {
        app.deleteSharedPreferences("riko_prefs")
    }

    private fun setTidalInstalled(on: Boolean) {
        val pm = app.packageManager
        if (on) {
            val info = PackageInfo().apply { packageName = TidalHandoff.TIDAL_PACKAGE }
            shadowOf(pm).installPackage(info)
        } else {
            shadowOf(pm).removePackage(TidalHandoff.TIDAL_PACKAGE)
        }
    }

    @Test
    fun `view intent targets the tidal app as a new task`() {
        val i = TidalHandoff.buildViewIntent("https://tidal.com/browse/track/42")
        assertEquals(Intent.ACTION_VIEW, i.action)
        assertEquals("https://tidal.com/browse/track/42", i.dataString)
        assertEquals(TidalHandoff.TIDAL_PACKAGE, i.`package`)
        assertTrue(i.flags and Intent.FLAG_ACTIVITY_NEW_TASK != 0)
    }

    @Test
    fun `tidal_play_local registers only while the tidal app is installed`() {
        setTidalInstalled(true)
        assertTrue(TidalHandoff.isInstalled(app))
        val tools = AndroidClientTools.tools(app)
        assertEquals(1, tools.size)
        assertEquals("tidal_play_local", tools[0].getString("name"))

        setTidalInstalled(false)
        assertTrue(!TidalHandoff.isInstalled(app))
        assertEquals(emptyList<Any>(), AndroidClientTools.tools(app))
    }

    @Test
    fun `registration prefs follow the stored setting and the install state`() {
        val settings = AppSettings(dev.riko.companion.core.KeyValueStore.MapStore())
        setTidalInstalled(true)
        assertEquals(
            "tidal",
            AndroidClientTools.prefs(settings, true).getString("music_default"),
        )
        settings.musicDefault = "spotify"
        assertEquals(
            "spotify",
            AndroidClientTools.prefs(settings, true).getString("music_default"),
        )
        assertEquals(
            "spotify",
            AndroidClientTools.prefs(settings, false).getString("music_default"),
        )
    }

    @Test
    fun `music settings section exists with the default picker`() {
        val section = dev.riko.companion.settings.SettingsRegistry.sections
            .first { it.id == "music" }
        assertEquals(dev.riko.companion.R.string.cat_music, section.titleRes)
        assertTrue(section.factory() is dev.riko.companion.settings.MusicFragment)
    }
}
