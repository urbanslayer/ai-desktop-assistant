package dev.riko.companion.music

import dev.riko.companion.audio.Focus
import dev.riko.companion.audio.FocusGuard
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.KeyValueStore
import dev.riko.companion.core.SecureStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * MA2 (docs/MUSIC_ASSISTANT.md) pure pieces of the Music Assistant player:
 * local duck refcount + restore, FocusGuard → duck wiring, volume law,
 * server-URL fallback parsing, registration fields, and the Sendspin host's
 * persisted identity (its public key IS the MA player id).
 */
class MusicAssistantPlayerTest {

    private class Recorder {
        val events = mutableListOf<Boolean>()
    }

    private fun duck(): Pair<LocalDuck, Recorder> {
        val d = LocalDuck()
        val r = Recorder()
        d.listener = { r.events += it }
        return d to r
    }

    @Test
    fun `duck - first clip ducks, last end restores, overlapping clips keep one duck`() {
        val (d, r) = duck()
        d.acquire()
        d.acquire()
        assertTrue(d.ducked)
        d.release()
        assertTrue("still one clip open", d.ducked)
        d.release()
        assertFalse(d.ducked)
        assertEquals(listOf(true, false), r.events)
    }

    @Test
    fun `duck - a stray end never goes negative and never re-ducks`() {
        val (d, r) = duck()
        d.release()
        d.acquire()
        d.release()
        d.release()
        assertFalse(d.ducked)
        assertEquals(listOf(true, false), r.events)
    }

    @Test
    fun `duck - persona switch reset restores even when the clip end never arrives`() {
        val (d, r) = duck()
        d.acquire()
        d.reset()
        assertFalse(d.ducked)
        d.release() // the old clip's late end: ignored
        d.reset() // nothing held: no second restore
        assertEquals(listOf(true, false), r.events)
    }

    @Test
    fun `focus guard drives the local duck exactly once per clip run`() {
        val (d, r) = duck()
        var requests = 0
        var abandons = 0
        val focus = object : Focus {
            override fun requestDuck(): Boolean { requests++; return true }
            override fun abandonDuck() { abandons++ }
        }
        val g = FocusGuard(focus, d)
        g.onClipStart()
        g.onClipStart() // replace while speaking
        g.onClipEnd()
        assertTrue(d.ducked)
        g.onClipEnd()
        assertFalse(d.ducked)
        g.onClipEnd() // extra terminal (stopped after ended)
        assertEquals(listOf(true, false), r.events)
        assertEquals(1, requests)
        assertEquals(1, abandons)
    }

    @Test
    fun `gain follows server volume and ducks to the system duck level`() {
        assertEquals(1f, SendspinPlayer.gainFor(100, false), 1e-6f)
        assertEquals(0f, SendspinPlayer.gainFor(0, false), 1e-6f)
        assertEquals(0.0225f, SendspinPlayer.gainFor(15, false), 1e-6f)
        assertEquals(0.2f, SendspinPlayer.gainFor(100, true), 1e-6f)
        assertEquals(0.25f * LocalDuck.DUCK_GAIN, SendspinPlayer.gainFor(50, true), 1e-6f)
        assertEquals(1f, SendspinPlayer.gainFor(400, false), 1e-6f)
    }

    @Test
    fun `server url fallback parsing`() {
        assertNull(SendspinPlayer.parseServerUrl(""))
        assertNull(SendspinPlayer.parseServerUrl("   "))
        assertEquals("192.0.2.10:8927" to "/sendspin", SendspinPlayer.parseServerUrl("ws://192.0.2.10:8927/sendspin"))
        assertEquals("192.0.2.10:8927" to "/sendspin", SendspinPlayer.parseServerUrl("192.0.2.10"))
        assertEquals("ma.example.com:9000" to "/x", SendspinPlayer.parseServerUrl("http://ma.example.com:9000/x"))
        assertEquals("ma.example.com:8927" to "/sendspin", SendspinPlayer.parseServerUrl("wss://ma.example.com/"))
        assertNull(SendspinPlayer.parseServerUrl("ws://host:notaport/sendspin"))
        assertNull(SendspinPlayer.parseServerUrl("ws://host:70000"))
    }

    @Test
    fun `registration - music_player while on, named Riko Show by default, never the persona`() {
        val s = AppSettings(KeyValueStore.MapStore())
        assertTrue(s.maPlayerOn)
        val mp = AndroidClientTools.musicPlayer(s)!!
        assertEquals("sendspin", mp.getString("kind"))
        assertEquals("Riko Show", mp.getString("name"))
        s.maPlayerName = "  Kitchen Show  "
        assertEquals("Kitchen Show", AndroidClientTools.musicPlayer(s)!!.getString("name"))
        s.maPlayerName = ""
        assertEquals("blank = the fixed default", "Riko Show", AndroidClientTools.musicPlayer(s)!!.getString("name"))
        s.maPlayerOn = false
        assertNull(AndroidClientTools.musicPlayer(s))
        assertTrue("no client tools since MA2", AndroidClientTools.tools().isEmpty())
    }

    @Test
    fun `music_default - always Music Assistant (wire tidal), player on or off`() {
        val s = AppSettings(KeyValueStore.MapStore())
        assertEquals("tidal", AndroidClientTools.prefs(s).getString("music_default"))
        s.maPlayerOn = false
        assertEquals("MA6b: no Spotify fallback", "tidal", AndroidClientTools.prefs(s).getString("music_default"))
    }

    @Test
    fun `music_default migration - a stored spotify choice is dropped silently`() {
        val store = KeyValueStore.MapStore()
        store.putString(AppSettings.KEY_MUSIC_DEFAULT, "spotify")
        val s = AppSettings(store)
        s.migrateMusicDefault()
        assertEquals("", store.getString(AppSettings.KEY_MUSIC_DEFAULT, ""))
        assertEquals("tidal", AndroidClientTools.prefs(s).getString("music_default"))
        s.migrateMusicDefault() // idempotent, nothing stored
        assertEquals("", store.getString(AppSettings.KEY_MUSIC_DEFAULT, ""))
    }

    @Test
    fun `codec setting - flac default, opus allowed, junk falls back`() {
        val s = AppSettings(KeyValueStore.MapStore())
        assertEquals("flac", s.maCodec)
        s.maCodec = "opus"
        assertEquals("opus", s.maCodec)
        s.maCodec = "mp3"
        assertEquals("flac", s.maCodec)
    }

    @Test
    fun `sendspin host - identity, pairing psk and trust records survive a restart`() {
        val secureKv = KeyValueStore.MapStore()
        val plain = KeyValueStore.MapStore()
        val settings = AppSettings(plain)
        val h1 = RikoSendspinHost(settings, SecureStore(secureKv), "0.1", delayStore = plain)
        val id1 = h1.clientIdentity().clientId
        assertEquals(43, id1.length)
        val cfg1 = h1.pairingConfigStore().load()
        assertTrue("guest access is what lets MA approve the Show unattended", cfg1.unpairedAccessEnabled)
        val psk = ByteArray(32) { (it * 7 + 1).toByte() }
        assertTrue(h1.trustStore().addRecord(psk, "server-1") is com.sendspindroid.sendspin.crypto.TrustStore.AddRecordResult.Ok)
        h1.setOutputDelayMs(25)

        val h2 = RikoSendspinHost(settings, SecureStore(secureKv), "0.1", delayStore = plain)
        assertEquals("same MA player id after a restart", id1, h2.clientIdentity().clientId)
        assertEquals(cfg1.pairingPskId, h2.pairingConfigStore().load().pairingPskId)
        assertEquals(listOf("server-1"), h2.trustStore().listRecords().map { it.serverId })
        assertEquals(25, h2.outputDelayMs())
        assertTrue(h2.lowMemoryMode)
        // MA2c: the tile's cover — artwork role on despite low-memory mode,
        // tile-sized, album channel only.
        assertTrue(h2.artworkRole)
        assertEquals(InAppNowPlaying.ART_MAX_PX, h2.artworkSizePx)
        assertFalse(h2.artistArtwork)

        val other = RikoSendspinHost(settings, SecureStore(KeyValueStore.MapStore()), "0.1")
        assertNotEquals(id1, other.clientIdentity().clientId)
        assertFalse("secrets never land in the plain store",
            listOf("sendspin_identity", "sendspin_pairing_psk", "sendspin_trust")
                .any { plain.getString(it, "").isNotEmpty() })
    }

    @Test
    fun `sendspin host - codec preference follows settings`() {
        val s = AppSettings(KeyValueStore.MapStore())
        val h = RikoSendspinHost(s, SecureStore(KeyValueStore.MapStore()), "0.1")
        assertEquals("flac", h.preferredCodec())
        s.maCodec = "opus"
        assertEquals("opus", h.preferredCodec())
    }
}
