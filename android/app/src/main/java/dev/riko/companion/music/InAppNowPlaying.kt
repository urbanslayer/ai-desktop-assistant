package dev.riko.companion.music

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.SystemClock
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
 *
 * MA2d: the cover's lifetime follows the TRACK, not the stream. Music
 * Assistant pauses with a player-only `stream/end` and resumes with a new
 * player `stream/start` WITHOUT re-sending the image (captured on the Show),
 * so stream boundaries, pause/resume, an artwork-cleared message and brief
 * reconnects keep the bitmap. It is replaced when new art arrives and
 * dropped only when the track identity (title/artist/album) changes and no
 * new art came within [ART_GRACE_MS] of that change, when the server stops
 * with no track, or on [clear] (player stopped/disabled).
 *
 * [now] is a monotonic millisecond clock (injectable for tests).
 */
class InAppNowPlaying(private val now: () -> Long = { SystemClock.elapsedRealtime() }) {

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

    /**
     * DB1 (docs/DASHBOARD.md): the playback position for the strip's lyrics,
     * as an ANCHOR: [positionMs] was the position at [atMs] on [now]'s clock;
     * extrapolate while [Snapshot.playing]. Kept OUT of [Snapshot] on
     * purpose: the server sends progress with every metadata message, and a
     * snapshot change re-renders the whole now-playing tile; the strip
     * listens to [addProgressListener] instead (no per-message tile work).
     */
    data class Progress(val positionMs: Long, val durationMs: Long, val atMs: Long, val speed: Int = 1000) {
        /** Position on [now]'s clock; frozen while not [playing]. */
        fun positionAt(nowMs: Long, playing: Boolean): Long {
            val p = if (playing) positionMs + (nowMs - atMs).coerceAtLeast(0L) * speed / 1000 else positionMs
            return if (durationMs > 0) p.coerceIn(0L, durationMs) else p.coerceAtLeast(0L)
        }
    }

    @Volatile
    var progress: Progress? = null
        private set

    private val progressListeners = CopyOnWriteArrayList<() -> Unit>()

    fun addProgressListener(listener: () -> Unit) {
        progressListeners += listener
    }

    fun removeProgressListener(listener: () -> Unit) {
        progressListeners -= listener
    }

    /** Main thread: a fresh position anchor from the server's metadata. */
    fun setProgress(positionMs: Long, durationMs: Long, speed: Int = 1000) {
        progress = Progress(positionMs.coerceAtLeast(0L), durationMs.coerceAtLeast(0L), now(), speed)
        for (l in progressListeners) l()
    }

    /** The current clock reading (the anchor clock for [Progress.atMs]). */
    fun clockMs(): Long = now()

    /**
     * DB2: when (on [now]'s clock) the player last stopped PLAYING (pause,
     * stop, queue end, disconnect); -1 while playing or before it ever
     * played. The strip holds a paused lyric line only for a while after
     * this. Written by [update] on the main thread.
     */
    @Volatile
    var idleSinceMs: Long = -1L
        private set

    /**
     * When the current [Snapshot.art] arrived; [Long.MIN_VALUE] after an
     * artwork-cleared message, so the kept bitmap never survives the next
     * track change. Main thread only, like every writer.
     */
    private var artAt: Long = Long.MIN_VALUE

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

    /**
     * The connection ended (it may come back in a moment): the source is
     * offline and not playing, but the track and its cover are kept, so a
     * reconnect within the same track shows them again at once.
     */
    fun setDisconnected() {
        update(snapshot.copy(connected = false, playing = false))
    }

    /**
     * Metadata from the server. A different track identity drops the
     * current cover unless it arrived within [ART_GRACE_MS] (the server may
     * send the new track's image just before its metadata). An all-blank
     * track (queue cleared, metadata role gone) always drops it.
     */
    fun setTrack(title: String, artist: String, album: String) {
        val cur = snapshot
        val changed = cur.title != title || cur.artist != artist || cur.album != album
        var art = cur.art
        if (changed && art != null) {
            val blank = title.isEmpty() && artist.isEmpty() && album.isEmpty()
            val fresh = artAt != Long.MIN_VALUE && now() - artAt <= ART_GRACE_MS
            if (blank || !fresh) art = null
        }
        update(cur.copy(title = title, artist = artist, album = album, art = art))
    }

    fun setPlaying(playing: Boolean) {
        update(snapshot.copy(playing = playing))
    }

    /**
     * The server's playback state went to `stopped`: with no track left the
     * cover goes too; a stop that still names a track keeps it (the next
     * metadata decides).
     */
    fun setStopped() {
        val cur = snapshot
        val blank = cur.title.isEmpty() && cur.artist.isEmpty() && cur.album.isEmpty()
        update(cur.copy(playing = false, art = if (blank) null else cur.art))
    }

    /** New artwork for the current (or just-starting) track; null = undecodable, ignored. */
    fun setArt(art: Bitmap?) {
        if (art == null) return
        artAt = now()
        update(snapshot.copy(art = art))
    }

    /**
     * The server cleared the artwork (artwork stream ended or an empty
     * image). MA2d: the cover stays while the track is the same; it is only
     * marked stale, so the next track change drops it unless new art comes.
     */
    fun artworkCleared() {
        artAt = Long.MIN_VALUE
    }

    /** Disconnect / player stopped: forget everything, art included. */
    fun clear() {
        artAt = Long.MIN_VALUE
        progress = null
        update(Snapshot())
    }

    private fun update(next: Snapshot) {
        // Bitmap equality is identity, so a new decode is always a change.
        if (next == snapshot) return
        val prev = snapshot
        if (next.playing) {
            idleSinceMs = -1L
        } else if (prev.playing) {
            idleSinceMs = now()
        }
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
         * MA2d: how recent the cover must be to survive a track-identity
         * change (art and metadata for a new track are scheduled to the same
         * play moment, so they land within a few hundred ms of each other).
         */
        const val ART_GRACE_MS = 5_000L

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
