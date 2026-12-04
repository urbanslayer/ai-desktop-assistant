package dev.riko.companion

import android.content.Context
import android.content.DialogInterface
import android.content.Intent
import android.os.Looper
import android.widget.EditText
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.preference.EditTextPreference
import androidx.preference.Preference
import androidx.preference.PreferenceFragmentCompat
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.hub.HubErrorKind
import dev.riko.companion.hub.HubException
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * Owner bug (live Echo Show 5): after the real hub URL was typed in, the
 * Hub URL row STILL showed the example hint `http://192.0.2.51:8002` — the
 * value was saved correctly in `riko_prefs`, but the row used the static
 * `android:summary` hint from the XML and never showed the stored value.
 *
 * Contract tested here (docs/ANDROID.md):
 *  - every plain-text row shows the STORED value, the hint only while blank;
 *  - the edit dialog opens pre-filled with the stored value;
 *  - editing through the preference writes the SAME store AppSettings reads
 *    (`riko_prefs`);
 *  - key rows say only Set / Not set — never the value or its length;
 *  - a 401 from the hub says plainly "Hub key is wrong" everywhere.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class SettingsSummaryTest {

    private val app: Context
        get() = ApplicationProvider.getApplicationContext()

    /** Open one Settings section and return its attached fragment. */
    private fun openSection(
        activity: SettingsActivity,
        sectionId: String,
    ): PreferenceFragmentCompat {
        val spec = SettingsRegistry.sections.first { it.id == sectionId }
        activity.openSection(spec)
        activity.supportFragmentManager.executePendingTransactions()
        val fragment = activity.supportFragmentManager
            .findFragmentById(R.id.settingsContainer) as PreferenceFragmentCompat
        assertNotNull("section $sectionId did not attach", fragment)
        // Laying out binds the preference rows; without it performClick()
        // never reaches the fragment's dialog path.
        forceLayout(activity)
        return fragment
    }

    private fun editDialog(
        fragment: PreferenceFragmentCompat,
        pref: Preference,
    ): AlertDialog {
        pref.performClick()
        // androidx 1.2.1 shows preference dialogs on the PARENT manager.
        fragment.parentFragmentManager.executePendingTransactions()
        val dialogFragment = fragment.parentFragmentManager
            .findFragmentByTag("androidx.preference.PreferenceFragment.DIALOG")
        assertNotNull("clicking $pref.key did not open the edit dialog", dialogFragment)
        val dialog = (dialogFragment as androidx.fragment.app.DialogFragment).dialog
        assertNotNull("edit dialog for ${pref.key} not shown", dialog)
        return dialog as AlertDialog
    }

    private fun acceptDialog(fragment: PreferenceFragmentCompat, dialog: AlertDialog, text: String) {
        dialog.findViewById<EditText>(android.R.id.edit)!!.setText(text)
        dialog.getButton(DialogInterface.BUTTON_POSITIVE).performClick()
        // AlertDialog button clicks post their handler to the main looper,
        // and DialogFragment transactions are async — flush both.
        shadowOf(Looper.getMainLooper()).idle()
        fragment.parentFragmentManager.executePendingTransactions()
    }

    /** Robolectric does not lay out windows on its own — drive it manually. */
    private fun forceLayout(activity: android.app.Activity) {
        val dm = activity.resources.displayMetrics
        val specW = android.view.View.MeasureSpec.makeMeasureSpec(
            dm.widthPixels, android.view.View.MeasureSpec.EXACTLY,
        )
        val specH = android.view.View.MeasureSpec.makeMeasureSpec(
            dm.heightPixels, android.view.View.MeasureSpec.EXACTLY,
        )
        val decor = activity.window.decorView
        decor.measure(specW, specH)
        decor.layout(0, 0, dm.widthPixels, dm.heightPixels)
        shadowOf(Looper.getMainLooper()).idle()
    }

    @Test
    fun storedUrlsAreShownAsSummaries_notTheExampleHint() {
        Riko.settings.hubUrl = "http://hub.example-net.test:8002"
        Riko.settings.asrUrl = "http://asr.example-net.test:8001/v1"
        Riko.settings.vocabulary = "Riko, Rika"
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val f = openSection(activity, "connection")
                assertEquals(
                    "hub_url row must show the SAVED url, not the hint",
                    "http://hub.example-net.test:8002",
                    f.findPreference<EditTextPreference>("hub_url")!!.summary,
                )
                assertFalse(
                    "the 192.0.2.51 example must not show while a url is stored",
                    f.findPreference<EditTextPreference>("hub_url")!!
                        .summary.toString().contains("192.0.2.51"),
                )
                assertEquals(
                    "http://asr.example-net.test:8001/v1",
                    f.findPreference<EditTextPreference>("asr_url")!!.summary,
                )
                assertEquals(
                    "Riko, Rika",
                    f.findPreference<EditTextPreference>("vocabulary")!!.summary,
                )
                assertEquals(
                    "Echo Show",
                    f.findPreference<EditTextPreference>("device_name")!!.summary,
                )
            }
        }
    }

    @Test
    fun blankUrlsShowTheExampleHintAsSummary() {
        Riko.settings.hubUrl = ""
        Riko.settings.asrUrl = ""
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val f = openSection(activity, "connection")
                assertEquals(
                    "http://192.0.2.51:8002",
                    f.findPreference<EditTextPreference>("hub_url")!!.summary,
                )
                assertEquals(
                    "http://192.0.2.51:8001/v1",
                    f.findPreference<EditTextPreference>("asr_url")!!.summary,
                )
            }
        }
    }

    @Test
    fun editDialogOpensPrefilledWithStoredUrl_andBlankShowsEmpty() {
        Riko.settings.hubUrl = "http://prefill.example-net.test:8002"
        Riko.settings.asrUrl = ""
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val f = openSection(activity, "connection")
                val hubDialog = editDialog(f, f.findPreference<EditTextPreference>("hub_url")!!)
                val hubEdit = hubDialog.findViewById<EditText>(android.R.id.edit)!!
                assertEquals(
                    "dialog must open pre-filled with the stored url",
                    "http://prefill.example-net.test:8002", hubEdit.text.toString(),
                )
                hubDialog.dismiss()
                shadowOf(Looper.getMainLooper()).idle()
                f.parentFragmentManager.executePendingTransactions()
                val asrEdit = editDialog(f, f.findPreference<EditTextPreference>("asr_url")!!)
                    .findViewById<EditText>(android.R.id.edit)!!
                assertEquals("blank value → empty dialog", "", asrEdit.text.toString())
            }
        }
    }

    @Test
    fun editingThroughThePreferenceWritesRikoPrefs_andAppSettingsReadsItBack() {
        Riko.settings.hubUrl = ""
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val f = openSection(activity, "connection")
                val pref = f.findPreference<EditTextPreference>("hub_url")!!
                val dialog = editDialog(f, pref)
                acceptDialog(f, dialog, "  http://written.example-net.test:9000/  ")

                // The SAME SharedPreferences file the app (and the owner's
                // `adb shell run-as … cat shared_prefs/riko_prefs.xml`) reads.
                val raw = app.getSharedPreferences("riko_prefs", Context.MODE_PRIVATE)
                    .getString("hub_url", "")
                assertEquals(
                    "edit must land in riko_prefs, normalised by AppSettings",
                    "http://written.example-net.test:9000", raw,
                )
                assertEquals(raw, Riko.settings.hubUrl)
                assertEquals(
                    "row summary must flip from the hint to the saved value",
                    "http://written.example-net.test:9000", pref.summary,
                )
            }
        }
    }

    @Test
    fun voiceAndAvatarRowsShowStoredValues_notStaticText() {
        Riko.settings.nameAliases = "Rika, Reeko"
        Riko.settings.followUpSeconds = 20
        Riko.settings.avatarWidthPct = 40
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val voice = openSection(activity, "voice")
                assertEquals(
                    "Rika, Reeko",
                    voice.findPreference<EditTextPreference>("name_aliases")!!.summary,
                )
                assertEquals(
                    "20",
                    voice.findPreference<EditTextPreference>("follow_up_seconds")!!.summary,
                )
                val avatar = openSection(activity, "avatar")
                assertEquals(
                    "40",
                    avatar.findPreference<EditTextPreference>("avatar_width")!!.summary,
                )
            }
        }
    }

    @Test
    fun keyRowsShowOnlySetOrNotSet_neverTheValueOrItsLength() {
        Riko.settings.hubUrl = ""
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                val secret = "hunter2-super-secret-key"
                val f = openSection(activity, "connection")
                assertEquals("Not set", f.findPreference<EditTextPreference>("hub_key")!!.summary)
                assertEquals("Not set", f.findPreference<EditTextPreference>("asr_key")!!.summary)

                Riko.secure.hubKey = secret

                // Re-enter the section so bindSecret runs against the new state.
                activity.onBackPressed()
                activity.supportFragmentManager.executePendingTransactions()
                val f2 = openSection(activity, "connection")
                val hubKey = f2.findPreference<EditTextPreference>("hub_key")!!.summary.toString()
                assertEquals("Set", hubKey)
                assertFalse("summary must never contain the key", hubKey.contains(secret))
                assertFalse("summary must never contain the key length", hubKey.contains("24"))
                assertEquals("Not set", f2.findPreference<EditTextPreference>("asr_key")!!.summary)
            }
        }
    }

    @Test
    fun hub401_saysHubKeyIsWrongOnClockTileChipAndConnectionTest() {
        assertEquals("Hub key is wrong", HubException(HubErrorKind.UNAUTHORIZED, 401, "Unauthorized").chipText())

        // HOME1: the clock tile's status line (was the Home page's).
        Riko.settings.hubUrl = ""
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                forceLayout(activity)
                activity.onConnection("unauthorized")
                val status = activity.findViewById<TextView>(R.id.clockStatus).text.toString()
                assertTrue(
                    "clock tile must say it plainly: $status",
                    status.startsWith("\u25CF Hub key is wrong"),
                )
            }
        }

        // Settings > Connection > Test connection against a hub that 401s.
        val server = MockWebServer()
        server.enqueue(MockResponse().setResponseCode(401).setBody("""{"detail":"Unauthorized"}"""))
        server.start()
        try {
            Riko.settings.hubUrl = server.url("/").toString().trimEnd('/')
            ActivityScenario.launch<SettingsActivity>(
                Intent(app, SettingsActivity::class.java),
            ).use { scenario ->
                scenario.onActivity { activity ->
                    val f = openSection(activity, "connection")
                    val test = f.findPreference<Preference>("test_connection")!!
                    test.performClick()
                    val running = app.getString(R.string.test_running)
                    val deadline = System.currentTimeMillis() + 15_000
                    var summary = test.summary?.toString().orEmpty()
                    while (summary == running && System.currentTimeMillis() < deadline) {
                        shadowOf(Looper.getMainLooper()).idle()
                        Thread.sleep(25)
                        summary = test.summary?.toString().orEmpty()
                    }
                    assertTrue(
                        "test result must say 'Hub key is wrong', was: $summary",
                        summary.contains("Hub key is wrong"),
                    )
                    assertFalse(
                        "must not leak the raw server detail",
                        summary.contains("Unauthorized"),
                    )
                }
            }
        } finally {
            server.shutdown()
        }
    }
}
