package dev.riko.companion.music

import android.graphics.Bitmap
import android.graphics.Color
import android.os.Looper
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.GraphicsMode
import java.io.ByteArrayOutputStream
import java.lang.ref.WeakReference

/**
 * MA2c (docs/MUSIC_ASSISTANT.md): the in-app player's now-playing store and
 * its artwork decode — tile-sized RGB_565, the raw bytes never retained,
 * one listener call per real change, everything cleared on disconnect.
 */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class InAppNowPlayingTest {

    private fun jpeg(w: Int, h: Int): ByteArray {
        val bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
        bmp.eraseColor(Color.rgb(200, 40, 90))
        return ByteArrayOutputStream().also { bmp.compress(Bitmap.CompressFormat.JPEG, 90, it) }.toByteArray()
    }

    @Test
    fun `artwork decodes downsampled to the tile size as RGB_565`() {
        val bmp = InAppNowPlaying.decodeArtwork(jpeg(1200, 1200))
        assertNotNull(bmp)
        val longest = maxOf(bmp!!.width, bmp.height)
        assertTrue("decode $longest px must be in [160, 320)", longest in InAppNowPlaying.ART_MAX_PX until 2 * InAppNowPlaying.ART_MAX_PX)
        assertEquals(Bitmap.Config.RGB_565, bmp.config)
        // ~150 px RGB_565 ≈ 45 KB, vs 5.8 MB for the full ARGB decode
        assertTrue("bitmap ${bmp.byteCount} B", bmp.byteCount < 220_000)
    }

    @Test
    fun `small artwork is never upscaled and garbage decodes to null`() {
        val bmp = InAppNowPlaying.decodeArtwork(jpeg(100, 60))!!
        assertEquals(100, bmp.width)
        assertEquals(60, bmp.height)
        assertNull(InAppNowPlaying.decodeArtwork(ByteArray(64) { it.toByte() }))
        assertNull(InAppNowPlaying.decodeArtwork(ByteArray(0)))
    }

    @Test
    fun `sample size lands the longest edge in max to 2x max`() {
        assertEquals(1, InAppNowPlaying.sampleSizeFor(300, 200, 160))
        assertEquals(4, InAppNowPlaying.sampleSizeFor(640, 640, 160))
        assertEquals(2, InAppNowPlaying.sampleSizeFor(639, 400, 160))
        assertEquals(4, InAppNowPlaying.sampleSizeFor(1000, 700, 160))
        assertEquals(16, InAppNowPlaying.sampleSizeFor(3000, 1500, 160))
    }

    @Test
    fun `the decode path keeps no reference to the artwork bytes`() {
        val store = InAppNowPlaying()
        var bytes: ByteArray? = jpeg(800, 800)
        val ref = WeakReference(bytes)
        store.setConnected(true)
        store.setArt(InAppNowPlaying.decodeArtwork(bytes!!))
        bytes = null
        var tries = 0
        while (ref.get() != null && tries++ < 50) {
            System.gc()
            System.runFinalization()
            Thread.sleep(10)
        }
        assertNull("artwork bytes are still reachable after the decode", ref.get())
        assertNotNull(store.snapshot.art)
        // and the snapshot type itself has nowhere to keep bytes
        val fields = InAppNowPlaying.Snapshot::class.java.declaredFields.map { it.type }
        assertFalse("Snapshot must not hold a ByteArray", ByteArray::class.java in fields)
        val storeFields = InAppNowPlaying::class.java.declaredFields.map { it.type }
        assertFalse("store must not hold a ByteArray", ByteArray::class.java in storeFields)
    }

    @Test
    fun `listeners fire once per real change and clear drops art and track`() {
        val store = InAppNowPlaying()
        var calls = 0
        val l = { calls++; Unit }
        store.addListener(l)
        store.setConnected(true)
        store.setTrack("Lion", "May'n", "")
        store.setTrack("Lion", "May'n", "") // same: no call
        store.setPlaying(true)
        store.setPlaying(true) // same: no call
        val art = InAppNowPlaying.decodeArtwork(jpeg(320, 320))
        store.setArt(art)
        assertEquals(4, calls)
        assertSame(art, store.snapshot.art)
        assertTrue(store.snapshot.playing)

        store.artworkCleared() // MA2d: same track keeps its cover
        store.setArt(null) // undecodable image: ignored
        assertSame(art, store.snapshot.art)
        assertEquals("Lion", store.snapshot.title)

        store.clear() // disconnect
        assertFalse(store.snapshot.connected)
        assertEquals("", store.snapshot.title)
        assertFalse(store.snapshot.playing)
        assertNull(store.snapshot.art)
        assertEquals(5, calls)

        store.removeListener(l)
        store.setConnected(true)
        assertEquals(5, calls)
    }

    @Test
    fun `setConnected false resets the whole snapshot`() {
        val store = InAppNowPlaying()
        store.setConnected(true)
        store.setTrack("a", "b", "c")
        store.setConnected(false)
        assertEquals(InAppNowPlaying.Snapshot(), store.snapshot)
        shadowIdle()
    }

    @Test
    fun `tile buttons map to Sendspin controller commands`() {
        assertEquals("pause", SendspinPlayer.controllerCommand("play_pause", playing = true))
        assertEquals("play", SendspinPlayer.controllerCommand("play_pause", playing = false))
        assertEquals("next", SendspinPlayer.controllerCommand("next", playing = true))
        assertEquals("previous", SendspinPlayer.controllerCommand("prev", playing = false))
        assertNull(SendspinPlayer.controllerCommand("seek", playing = true))
    }

    @Test
    fun `hello claims artwork in low-memory mode and state asks one tile-sized album channel`() {
        val hello = com.sendspindroid.sendspin.protocol.message.MessageBuilder.buildClientHello(
            deviceName = "Riko Show",
            bufferCapacity = 1000,
            manufacturer = "x",
            supportedFormats = emptyList(),
            lowMemoryMode = true,
            artworkRole = true,
        )
        assertTrue("artwork@v1 must be claimed: $hello", hello.contains("\"artwork@v1\""))
        val upstream = com.sendspindroid.sendspin.protocol.message.MessageBuilder.buildClientHello(
            deviceName = "Riko Show", bufferCapacity = 1000, manufacturer = "x",
            supportedFormats = emptyList(), lowMemoryMode = true,
        )
        assertFalse("upstream default unchanged", upstream.contains("\"artwork@v1\""))

        val state = org.json.JSONObject(
            com.sendspindroid.sendspin.protocol.message.MessageBuilder.buildPlayerState(
                volume = 50, muted = false, available = true,
                artworkRoleActive = true, artworkSizePx = InAppNowPlaying.ART_MAX_PX, artistArtwork = false,
            ),
        )
        val channels = state.getJSONObject("payload").getJSONObject("artwork").getJSONArray("channels")
        assertEquals(1, channels.length())
        assertEquals("album", channels.getJSONObject(0).getString("source"))
        assertEquals(InAppNowPlaying.ART_MAX_PX, channels.getJSONObject(0).getInt("width"))
    }

    private fun shadowIdle() = org.robolectric.Shadows.shadowOf(Looper.getMainLooper()).idle()
}
