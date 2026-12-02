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
 * STORED values, edits write AppSettings, the default-service picker offers
 * Music Assistant / Spotify, and nothing TIDAL-app specific is left.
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
        Riko.settings.musicDefault = ""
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
                val def = f.findPreference<ListPreference>("music_default")!!
                assertEquals("Music Assistant (TIDAL)", def.summary)
                assertEquals(listOf("Music Assistant (TIDAL)", "Spotify"), def.entries.map { it.toString() })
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
                assertEquals("Spotify", f.findPreference<ListPreference>("music_default")!!.summary)
                f.findPreference<ListPreference>("music_default")!!.callChangeListener("tidal")
                assertEquals("tidal", Riko.settings.musicDefault)
                assertEquals("Music Assistant (TIDAL)", f.findPreference<ListPreference>("music_default")!!.summary)
            }
        }
    }
}

/** The same section on a phone in portrait (minSdk-26 phones run the app too). */
@Config(qualifiers = "w360dp-h640dp-port-xhdpi")
class MusicSettingsPortraitTest : MusicSettingsTest()
