package dev.riko.companion.music

import android.graphics.Bitmap
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/**
 * MA2d (docs/MUSIC_ASSISTANT.md): the now-playing cover follows the TRACK,
 * not the stream. Replays the message order captured from Music Assistant on
 * the Show (2026-12-03), as SendspinPlayer feeds it into the store:
 *
 *   pause : server/state paused → stream/end roles=[player]
 *           (no artwork stream end, no artwork-cleared) → server/activate
 *           activities=[]
 *   resume: server/activate activities=[PLAYBACK] → stream/start (player
 *           only, NO artwork re-sent) → server/state playing
 *
 * Stream boundaries never touch the store any more (SendspinPlayer's
 * onStreamEnd/onStreamStart), so the replay is the store calls in order.
 */
@RunWith(RobolectricTestRunner::class)
class InAppNowPlayingArtLifetimeTest {

    private var clock = 1_000_000L
    private val store = InAppNowPlaying { clock }

    private fun bmp(): Bitmap = Bitmap.createBitmap(4, 4, Bitmap.Config.RGB_565)

    private fun playingTrack(title: String = "Let Me Be With You"): Bitmap {
        store.setConnected(true)
        store.setTrack(title, "ROUND TABLE", "APRIL")
        val art = bmp()
        store.setArt(art)
        store.setPlaying(true)
        return art
    }

    @Test
    fun `pause then resume keeps the cover and the title`() {
        val art = playingTrack()
        clock += 60_000
        // pause: state paused; stream/end (player) is not a store event
        store.setPlaying(false)
        assertSame(art, store.snapshot.art)
        assertEquals("Let Me Be With You", store.snapshot.title)
        assertEquals("ROUND TABLE", store.snapshot.artist)
        clock += 5_000
        // resume: stream/start without artwork; metadata repeats, state playing
        store.setTrack("Let Me Be With You", "ROUND TABLE", "APRIL")
        store.setPlaying(true)
        assertSame(art, store.snapshot.art)
        assertTrue(store.snapshot.playing)
    }

    @Test
    fun `an artwork-cleared on pause keeps the cover for the same track`() {
        val art = playingTrack()
        clock += 30_000
        store.setPlaying(false)
        store.artworkCleared() // a stream/end that also ends the artwork stream
        assertSame(art, store.snapshot.art)
        clock += 4_000
        store.setTrack("Let Me Be With You", "ROUND TABLE", "APRIL")
        store.setPlaying(true)
        assertSame(art, store.snapshot.art)
    }

    @Test
    fun `track change swaps the cover in either message order`() {
        val old = playingTrack()
        clock += 200_000
        // metadata first, then the new image
        store.setTrack("Next", "Artist", "Album")
        assertNull("old cover must not show under the new title", store.snapshot.art)
        val second = bmp()
        clock += 300
        store.setArt(second)
        assertSame(second, store.snapshot.art)
        assertFalse(old === store.snapshot.art)

        clock += 200_000
        // image first, then metadata within the grace
        val third = bmp()
        store.setArt(third)
        clock += 400
        store.setTrack("Third", "Artist", "Album")
        assertSame(third, store.snapshot.art)
        assertEquals("Third", store.snapshot.title)
    }

    @Test
    fun `track change with no new art drops the old cover`() {
        playingTrack()
        clock += InAppNowPlaying.ART_GRACE_MS + 1
        store.setTrack("No art here", "Someone", "")
        assertNull(store.snapshot.art)
    }

    @Test
    fun `artwork-cleared then track change drops the cover even within the grace`() {
        playingTrack()
        clock += 100
        store.artworkCleared()
        store.setTrack("Other", "X", "Y")
        assertNull(store.snapshot.art)
    }

    @Test
    fun `stop with the queue cleared drops the cover`() {
        playingTrack()
        clock += 1_000
        store.setStopped()
        // a stop that still names the track keeps it until metadata says otherwise
        assertTrue(store.snapshot.art != null)
        assertFalse(store.snapshot.playing)
        store.setTrack("", "", "") // queue cleared: metadata gone
        assertNull(store.snapshot.art)
        store.setStopped()
        assertNull(store.snapshot.art)
    }

    @Test
    fun `stopped state with no track clears the cover`() {
        store.setConnected(true)
        store.setArt(bmp()) // art before any metadata
        store.setStopped()
        assertNull(store.snapshot.art)
    }

    @Test
    fun `player stopped or disabled clears everything`() {
        playingTrack()
        store.clear()
        assertEquals(InAppNowPlaying.Snapshot(), store.snapshot)
    }

    @Test
    fun `reconnect within the same track keeps the cover`() {
        val art = playingTrack()
        clock += 90_000
        store.setDisconnected()
        assertFalse(store.snapshot.connected)
        assertFalse(store.snapshot.playing)
        assertSame(art, store.snapshot.art)
        clock += 15_000
        store.setConnected(true)
        store.setTrack("Let Me Be With You", "ROUND TABLE", "APRIL")
        store.setPlaying(true)
        assertSame(art, store.snapshot.art)
        assertTrue(store.snapshot.connected)
    }

    @Test
    fun `reconnect onto a different track without art drops the cover`() {
        playingTrack()
        clock += 90_000
        store.setDisconnected()
        clock += 15_000
        store.setConnected(true)
        store.setTrack("Elsewhere", "Other", "")
        assertNull(store.snapshot.art)
    }
}
