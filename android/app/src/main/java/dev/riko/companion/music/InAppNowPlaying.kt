package dev.riko.companion.music

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import java.util.concurrent.CopyOnWriteArrayList

/**
 * MA2c (docs/MUSIC_ASSISTANT.md): what the in-app Music Assistant (Sendspin)
 * player is playing, for the dashboard's now-playing tile. The player has no
 * MediaSession, so the generic MediaWatch layer never sees it; this store is
 * its only window to the UI.
 *
 * Threading: [snapshot] is an immutable value behind a volatile field, safe to
 * read from any thread (the dashboard reads it on IO and main). Writers
 * ([SendspinPlayer]) call the mutators on the MAIN thread only, so listeners
 * always run on main, once per real change (no per-frame or per-poll calls).
 *
 * Memory (1 GB Show, ~77 MB heap): only the CURRENT artwork is held, decoded
 * by [decodeArtwork] straight to a tile-sized RGB_565 bitmap. The server's
 * raw image bytes are never stored here or anywhere else.
 */
class InAppNowPlaying {

    data class Snapshot(
        /** A server connection is up (the player is a live source at all). */
        val connected: Boolean = false,
        val title: String = "",
        val artist: String = "",
        val album: String = "",
        /** From the server's group playback state (`playing` vs anything else). */
        val playing: Boolean = false,
        /** Current track artwork, tile-sized; null = none (placeholder). */
        val art: Bitmap? = null,
    )

    @Volatile
    var snapshot: Snapshot = Snapshot()
        private set

    private val listeners = CopyOnWriteArrayList<() -> Unit>()

    /** [listener] runs on the main thread after every change. */
    fun addListener(listener: () -> Unit) {
        listeners += listener
    }

    fun removeListener(listener: () -> Unit) {
        listeners -= listener
    }

    // ── writers (main thread) ───────────────────────────────

    fun setConnected(connected: Boolean) {
        update(if (connected) snapshot.copy(connected = true) else Snapshot())
    }

    fun setTrack(title: String, artist: String, album: String) {
        update(snapshot.copy(title = title, artist = artist, album = album))
    }

    fun setPlaying(playing: Boolean) {
        update(snapshot.copy(playing = playing))
    }

    fun setArt(art: Bitmap?) {
        update(snapshot.copy(art = art))
    }

    /** Disconnect / player stopped: forget everything, art included. */
    fun clear() {
        update(Snapshot())
    }

    private fun update(next: Snapshot) {
        // Bitmap equality is identity, so a new decode is always a change.
        if (next == snapshot) return
        snapshot = next
        for (l in listeners) l()
    }

    companion object {
        /** The process-wide store the dashboard reads (like LocalDuck.shared). */
        val shared = InAppNowPlaying()

        /**
         * Longest edge the artwork is decoded to. The tile's art slot is
         * 72 dp (88 px at the Show's 195 dpi, 144 px on an xhdpi phone):
         * decoding stops at the first power-of-two sample at or above this.
         */
        const val ART_MAX_PX = 160

        /**
         * Server artwork bytes → a small RGB_565 bitmap, or null when the
         * bytes don't decode. Two passes (bounds, then sampled), never a
         * full-size decode; the caller drops [bytes] right after this.
         */
        fun decodeArtwork(bytes: ByteArray, maxPx: Int = ART_MAX_PX): Bitmap? = try {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0) {
                null
            } else {
                val opts = BitmapFactory.Options().apply {
                    inSampleSize = sampleSizeFor(bounds.outWidth, bounds.outHeight, maxPx)
                    inPreferredConfig = Bitmap.Config.RGB_565
                }
                BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
            }
        } catch (e: Exception) {
            null
        } catch (e: OutOfMemoryError) {
            null
        }

        /**
         * Largest power-of-two sample that keeps the longest edge >= [maxPx]
         * (so the tile never upscales): the decode's longest edge lands in
         * [maxPx, 2*maxPx), or stays as is when the image is already small.
         */
        fun sampleSizeFor(width: Int, height: Int, maxPx: Int): Int {
            var sample = 1
            val longest = maxOf(width, height)
            while (longest / (sample * 2) >= maxPx) sample *= 2
            return sample
        }
    }
}
