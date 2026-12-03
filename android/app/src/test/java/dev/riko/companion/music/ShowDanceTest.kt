package dev.riko.companion.music

import android.content.Context
import android.os.Looper
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import dev.riko.companion.avatar.AvatarPane
import dev.riko.companion.avatar.ViewerServer
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.KeyValueStore
import dev.riko.companion.hub.HubClient
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.net.HttpURLConnection
import java.net.URL

/**
 * MA6b (docs/MUSIC_ASSISTANT.md "MA6", docs/DANCE.md): the Show's avatar
 * dances exactly while the in-app Music Assistant player PLAYS. The verdict
 * follows [InAppNowPlaying] (play → on; pause / stop / disconnect / player
 * gone → off), the settings switch off means never, BPM is clamped 70–160,
 * and the pane hands the page the desktop's own `dance:state` command over
 * the real viewer socket (also re-sent when a page comes up) and serves the
 * live readout at GET /dance-state.
 */
@RunWith(RobolectricTestRunner::class)
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class ShowDanceTest {

    private val ctx: Context get() = ApplicationProvider.getApplicationContext()
    private var server: ViewerServer? = null

    @After
    fun tearDown() {
        server?.stop()
    }

    private class Rig(enabled: Boolean = true, bpm: Int = 112) {
        val store = InAppNowPlaying { 0L }
        var enabled = enabled
        var bpm = bpm
        val seen = mutableListOf<ShowDance.Verdict>()
        val dance = ShowDance(store, { this.enabled }, { this.bpm }) { seen += it }
        val on: Boolean get() = seen.last().on
    }

    @Test
    fun `dance follows the in-app player - play on, pause off, play on, stop off`() {
        val r = Rig()
        r.dance.attach()
        assertFalse("nothing connected yet", r.on)
        r.store.setConnected(true)
        r.store.setTrack("Song", "Artist", "Album")
        assertFalse("connected but not playing", r.on)
        r.store.setPlaying(true)
        assertTrue(r.on)
        assertEquals(112, r.seen.last().bpm)
        r.store.setPlaying(false)
        assertFalse("pause fades her out", r.on)
        assertEquals("not playing", r.seen.last().reason)
        r.store.setPlaying(true)
        assertTrue(r.on)
        r.store.setStopped()
        assertFalse("stop", r.on)
    }

    @Test
    fun `dance stops when the connection drops or the player is cleared`() {
        val r = Rig()
        r.dance.attach()
        r.store.setConnected(true)
        r.store.setPlaying(true)
        assertTrue(r.on)
        r.store.setDisconnected()
        assertFalse("disconnect", r.on)
        assertEquals("player offline", r.seen.last().reason)
        r.store.setConnected(true)
        r.store.setPlaying(true)
        assertTrue(r.on)
        r.store.clear() // player disabled in Settings
        assertFalse(r.on)
    }

    @Test
    fun `verdict is emitted only on change and track changes keep her dancing`() {
        val r = Rig()
        r.dance.attach()
        r.store.setConnected(true)
        r.store.setPlaying(true)
        val n = r.seen.size
        r.store.setTrack("Next song", "Other", "Album 2")
        r.store.setPlaying(true)
        assertEquals("no extra emits while she keeps dancing", n, r.seen.size)
        r.dance.evaluate(force = true)
        assertEquals(n + 1, r.seen.size)
        r.dance.detach()
        r.store.setPlaying(false)
        assertTrue("detached: no more verdicts", r.seen.last().on)
    }

    @Test
    fun `switch off means never, switching back on dances again`() {
        val r = Rig(enabled = false)
        r.dance.attach()
        r.store.setConnected(true)
        r.store.setPlaying(true)
        assertFalse(r.on)
        assertEquals("switch off", r.seen.last().reason)
        r.enabled = true
        r.dance.evaluate()
        assertTrue(r.on)
        r.enabled = false
        r.dance.evaluate()
        assertFalse(r.on)
    }

    @Test
    fun `bpm is clamped 70 to 160 in the verdict and in the setting`() {
        val playing = InAppNowPlaying.Snapshot(connected = true, playing = true)
        assertEquals(160, ShowDance.decide(playing, true, 400).bpm)
        assertEquals(70, ShowDance.decide(playing, true, 10).bpm)
        assertEquals(128, ShowDance.decide(playing, true, 128).bpm)
        val s = AppSettings(KeyValueStore.MapStore())
        assertTrue("default on", s.danceOn)
        assertEquals(112, s.danceBpm)
        s.danceBpm = 500
        assertEquals(160, s.danceBpm)
        s.danceBpm = 1
        assertEquals(70, s.danceBpm)
        val raw = KeyValueStore.MapStore().apply { putInt(AppSettings.KEY_DANCE_BPM, 999) }
        assertEquals("a stored out-of-range value reads clamped", 160, AppSettings(raw).danceBpm)
        assertEquals(
            "dance:state {\"on\":true,\"bpm\":128}",
            ShowDance.decide(playing, true, 128).command(),
        )
    }

    // ── the pane → page seam over the real viewer socket ──

    private fun pane(): Pair<AvatarPane, ViewerServer> {
        val views = AvatarPane.Views(
            FrameLayout(ctx), FrameLayout(ctx), TextView(ctx), ImageView(ctx), FrameLayout(ctx),
        )
        val p = AvatarPane(ctx, views, object : AvatarPane.Bridge {
            override fun hubConfigured() = true
            override fun hub(): HubClient = HubClient("") { "" }
            override fun onBodyChanged(actions: List<String>, expressions: List<String>) {}
            override fun onSayFromPage(text: String) {}
        })
        val s = ViewerServer(p).also { it.start() }
        server = s
        return p to s
    }

    private fun req(s: ViewerServer, method: String, path: String, body: String? = null): String {
        val conn = URL("http://127.0.0.1:${s.port}$path").openConnection() as HttpURLConnection
        conn.requestMethod = method
        conn.setRequestProperty("Connection", "close")
        conn.setRequestProperty("Cookie", "rtk=${s.token}")
        conn.connectTimeout = 5_000
        conn.readTimeout = 10_000
        if (body != null) {
            conn.setRequestProperty("Content-Type", "application/json")
            conn.doOutput = true
            conn.outputStream.use { it.write(body.toByteArray()) }
        }
        assertEquals(200, conn.responseCode)
        return conn.inputStream.use { String(it.readBytes()) }
    }

    private fun commands(s: ViewerServer): List<String> {
        val ev = JSONObject(req(s, "GET", "/next")).getJSONArray("events")
        return (0 until ev.length()).map { ev.getJSONObject(it) }
            .filter { it.optString("type") == "command" }.map { it.getString("cmd") }
    }

    @Test
    fun `pane sends the page the desktop dance command and serves the live readout`() {
        val (p, s) = pane()
        p.attachForTest(AvatarPane.State.LIVE, s)
        p.setDance(ShowDance.Verdict(true, 112, "playing"))
        assertEquals(listOf("dance:state {\"on\":true,\"bpm\":112}"), commands(s))
        p.setDance(ShowDance.Verdict(false, 112, "not playing"))
        assertEquals(listOf("dance:state {\"on\":false,\"bpm\":112}"), commands(s))

        req(s, "POST", "/control/dance-state", """{"on":false,"status":"idle","w":0.4,"move":"sway","busy":""}""")
        val st = JSONObject(req(s, "GET", "/dance-state"))
        assertEquals("sway", st.getJSONObject("page").getString("move"))
        assertFalse(st.getJSONObject("verdict").getBoolean("on"))
        assertEquals("not playing", st.getJSONObject("verdict").getString("reason"))
        assertTrue(st.getDouble("updated") > 0)
    }

    @Test
    fun `a page that comes up mid-song learns the current verdict`() {
        val (p, s) = pane()
        p.attachForTest(AvatarPane.State.LOADING, s)
        p.setDance(ShowDance.Verdict(true, 120, "playing"))
        commands(s) // the loading page drained it (or nobody listened)
        // first poll of the (re)loaded page: LOADING → LIVE re-sends the verdict
        commands(s)
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals(AvatarPane.State.LIVE, p.state)
        assertEquals(listOf("dance:state {\"on\":true,\"bpm\":120}"), commands(s))
    }
}
