package dev.riko.companion

import android.content.DialogInterface
import android.os.Looper
import android.widget.EditText
import androidx.appcompat.app.AlertDialog
import androidx.preference.EditTextPreference
import androidx.preference.ListPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import androidx.preference.SwitchPreference
import androidx.test.core.app.ActivityScenario
import dev.riko.companion.core.AppSettings
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * MA2 Settings > Music, launched for real on the Show's landscape screen
 * (and a phone portrait one below): the Music Assistant rows show their
 * STORED values, edits write AppSettings, nothing TIDAL-app specific is
 * left, MA6b removed the Spotify/default-service picker and added the dance
 * switch + tempo rows (stored values, BPM clamped 70–160).
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
open class MusicSettingsTest {

    @Before
    fun setUp() {
        Riko.settings.maPlayerOn = true
        Riko.settings.maPlayerName = ""
        Riko.settings.maServerUrl = ""
        Riko.settings.maCodec = "flac"
        Riko.settings.danceOn = true
        Riko.settings.danceBpm = AppSettings.DEFAULT_DANCE_BPM
    }

    @After
    fun tearDown() = setUp()

    private fun layout(activity: android.app.Activity) {
        val dm = activity.resources.displayMetrics
        val w = android.view.View.MeasureSpec.makeMeasureSpec(dm.widthPixels, android.view.View.MeasureSpec.EXACTLY)
        val h = android.view.View.MeasureSpec.makeMeasureSpec(dm.heightPixels, android.view.View.MeasureSpec.EXACTLY)
        activity.window.decorView.measure(w, h)
        activity.window.decorView.layout(0, 0, dm.widthPixels, dm.heightPixels)
        shadowOf(Looper.getMainLooper()).idle()
    }

    private fun openMusic(activity: SettingsActivity): PreferenceFragmentCompat {
        activity.openSection(SettingsRegistry.sections.first { it.id == "music" })
        activity.supportFragmentManager.executePendingTransactions()
        val f = activity.supportFragmentManager.findFragmentById(R.id.settingsContainer) as PreferenceFragmentCompat
        layout(activity)
        return f
    }

    private fun edit(f: PreferenceFragmentCompat, pref: Preference, text: String) {
        pref.performClick()
        f.parentFragmentManager.executePendingTransactions()
        val df = f.parentFragmentManager.findFragmentByTag("androidx.preference.PreferenceFragment.DIALOG")
            as androidx.fragment.app.DialogFragment
        val dialog = df.dialog as AlertDialog
        dialog.findViewById<EditText>(android.R.id.edit)!!.setText(text)
        dialog.getButton(DialogInterface.BUTTON_POSITIVE).performClick()
        shadowOf(Looper.getMainLooper()).idle()
        f.parentFragmentManager.executePendingTransactions()
    }

    @Test
    fun musicSectionShowsStoredPlayerValues_andNoTidalRow() {
        ActivityScenario.launch(SettingsActivity::class.java).use { sc ->
            sc.onActivity { a ->
                val f = openMusic(a)
                val on = f.findPreference<SwitchPreference>("ma_player_on")!!
                assertTrue(on.isChecked)
                assertTrue(on.summary.toString(), on.summary.toString().contains("Riko Show"))
                assertEquals("Riko Show", f.findPreference<EditTextPreference>("ma_player_name")!!.summary)
                assertTrue(
                    f.findPreference<EditTextPreference>("ma_server_url")!!.summary.toString()
                        .contains("mDNS"),
                )
                assertEquals("FLAC (lossless)", f.findPreference<ListPreference>("ma_codec")!!.summary)
                assertNull("MA6b: no default-service picker", f.findPreference<Preference>("music_default"))
                assertNoSpotifyChoice(f.preferenceScreen)
                val dance = f.findPreference<SwitchPreference>("dance_on")!!
                assertTrue(dance.isChecked)
                assertTrue(dance.summary.toString(), dance.summary.toString().startsWith("on"))
                assertEquals("112 BPM", f.findPreference<EditTextPreference>("dance_bpm")!!.summary)
                assertNull("TIDAL-app status row removed", f.findPreference<Preference>("tidal_app_status"))
                // the rows are really on screen (laid out, not just inflated)
                assertNotNull(f.listView)
                assertTrue(f.listView.childCount > 0)
            }
        }
    }

    @Test
    fun editingRowsWritesSettings_andSummariesFollowTheStore() {
        ActivityScenario.launch(SettingsActivity::class.java).use { sc ->
            sc.onActivity { a ->
                val f = openMusic(a)
                val name = f.findPreference<EditTextPreference>("ma_player_name")!!
                edit(f, name, "  Kitchen Show ")
                assertEquals("Kitchen Show", Riko.settings.maPlayerName)
                assertEquals("Kitchen Show", name.summary)
                val url = f.findPreference<EditTextPreference>("ma_server_url")!!
                edit(f, url, "ws://192.0.2.10:8927/sendspin")
                assertEquals("ws://192.0.2.10:8927/sendspin", Riko.settings.maServerUrl)
                assertEquals("ws://192.0.2.10:8927/sendspin", url.summary)
                val codec = f.findPreference<ListPreference>("ma_codec")!!
                codec.callChangeListener("opus")
                assertEquals("opus", Riko.settings.maCodec)
                assertEquals("Opus (smaller)", codec.summary)
                val on = f.findPreference<SwitchPreference>("ma_player_on")!!
                on.callChangeListener(false)
                assertFalse(Riko.settings.maPlayerOn)
                assertTrue(on.summary.toString().startsWith("off"))
                val dance = f.findPreference<SwitchPreference>("dance_on")!!
                dance.callChangeListener(false)
                assertFalse(Riko.settings.danceOn)
                assertTrue(dance.summary.toString().startsWith("off"))
                val bpm = f.findPreference<EditTextPreference>("dance_bpm")!!
                edit(f, bpm, "128")
                assertEquals(128, Riko.settings.danceBpm)
                assertEquals("128 BPM", bpm.summary)
                edit(f, bpm, "300")
                assertEquals("clamped", 160, Riko.settings.danceBpm)
                assertEquals("160 BPM", bpm.summary)
                assertEquals("dialog shows the stored value", "160", bpm.text)
                edit(f, bpm, "fast")
                assertEquals("junk keeps the stored value", 160, Riko.settings.danceBpm)
            }
        }
    }
}

/** No row, entry or summary on the Music screen offers Spotify playback. */
private fun assertNoSpotifyChoice(group: androidx.preference.PreferenceGroup) {
    for (i in 0 until group.preferenceCount) {
        val p = group.getPreference(i)
        if (p is androidx.preference.PreferenceGroup) assertNoSpotifyChoice(p)
        if (p is ListPreference) {
            assertFalse(p.key, p.entries.orEmpty().any { it.toString().contains("Spotify") })
        }
        assertFalse(p.key, p.title?.toString().orEmpty().contains("Spotify"))
    }
}

/** The same section on a phone in portrait (minSdk-26 phones run the app too). */
@Config(qualifiers = "w360dp-h640dp-port-xhdpi")
class MusicSettingsPortraitTest : MusicSettingsTest()
