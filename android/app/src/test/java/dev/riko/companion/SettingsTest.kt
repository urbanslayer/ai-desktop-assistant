package dev.riko.companion

import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.ClientId
import dev.riko.companion.core.KeyValueStore
import dev.riko.companion.core.PinHash
import dev.riko.companion.core.SecureStore
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Settings defaults, clamping and the PIN/client-id rules (docs/ANDROID.md A1). */
class SettingsTest {

    private fun settings() = AppSettings(KeyValueStore.MapStore())

    @Test
    fun `defaults match the contract`() {
        val s = settings()
        assertEquals("", s.hubUrl) // BLANK on purpose — no LAN address ships
        assertEquals("Echo Show", s.deviceName)
        assertEquals("", s.asrUrl)
        assertEquals(AppSettings.MODE_PUSH_TO_TALK, s.listenMode)
        assertEquals(12, s.followUpSeconds) // mirrors character_config listen.follow_up_seconds
        assertEquals(AppSettings.AVATAR_LEFT, s.avatarSide)
        assertEquals(32, s.avatarWidthPct) // avatar_width_pct default
        assertTrue(s.speechBubble) // UX1: reply text ON by default
        assertTrue(s.keepScreenOn)
        assertTrue(s.showOverLock)
        assertEquals("", s.pinHash)
    }

    @Test
    fun `speech bubble switch persists both ways`() {
        val s = settings()
        s.speechBubble = false
        assertFalse(s.speechBubble)
        s.speechBubble = true
        assertTrue(s.speechBubble)
    }

    @Test
    fun `hub url is trimmed of trailing slashes`() {
        val s = settings()
        s.hubUrl = "  http://192.0.2.51:8002/// "
        assertEquals("http://192.0.2.51:8002", s.hubUrl)
    }

    @Test
    fun `values are clamped`() {
        val s = settings()
        s.avatarWidthPct = 200
        assertEquals(AppSettings.MAX_AVATAR_WIDTH_PCT, s.avatarWidthPct)
        s.avatarWidthPct = 2
        assertEquals(AppSettings.MIN_AVATAR_WIDTH_PCT, s.avatarWidthPct)
        s.followUpSeconds = -5
        assertEquals(0, s.followUpSeconds)   // 0 = window disabled (name_gate rule)
        s.avatarSide = "sideways"
        assertEquals(AppSettings.AVATAR_LEFT, s.avatarSide)
        s.deviceName = "   "
        assertEquals("Echo Show", s.deviceName)
    }

    @Test
    fun `pin hash round-trips, salts differ, garbage fails`() {
        val h = PinHash.hash("4821")
        assertTrue(h.startsWith("v1\$120000\$"))
        assertTrue(PinHash.verify("4821", h))
        assertFalse(PinHash.verify("4822", h))
        assertFalse(PinHash.verify("", h))
        assertNotEquals(h, PinHash.hash("4821")) // fresh salt every hash
        assertFalse(PinHash.verify("x", ""))
        assertFalse(PinHash.verify("x", "garbage"))
        assertFalse(PinHash.verify("x", "v2\$1\$AAA\$AAA"))
    }

    @Test
    fun `client id is android-8hex and stable`() {
        val s = settings()
        val id = ClientId.ensure(s)
        assertTrue(id, Regex("^android-[0-9a-f]{8}$").matches(id))
        assertEquals(id, ClientId.ensure(s)) // persisted, not re-minted
        s.clientId = "desktop-1" // foreign/garbage → replaced once
        val id2 = ClientId.ensure(s)
        assertTrue(Regex("^android-[0-9a-f]{8}$").matches(id2))
    }

    @Test
    fun `secure store holds the keys via the same seam`() {
        val store = KeyValueStore.MapStore()
        val secure = SecureStore(store)
        assertFalse(secure.hubKeySet())
        secure.hubKey = "k-123"
        assertTrue(secure.hubKeySet())
        assertEquals("k-123", secure.hubKey)
        secure.hubKey = ""
        assertFalse(secure.hubKeySet())
    }
}
