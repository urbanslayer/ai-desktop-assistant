package dev.riko.companion.audio

import android.content.Context
import android.media.MediaPlayer
import java.io.File
import java.security.MessageDigest

/**
 * Plays the hub's speech clips through STREAM_MUSIC (docs/ANDROID.md echo
 * rule) and caches the bytes by URL, exactly like the desktop: the first
 * fetch of an audio URL synthesises hub-side, every later one is a file read.
 *
 * A6: every real clip runs inside [guard] — a transient MAY_DUCK audio focus
 * so Android ducks whatever media app plays on the Show (docs/ANDROID.md
 * "Music on the Show"), released the moment the clip ends.
 */
class VoicePlayer(private val context: Context, focus: Focus? = null) {
    private var player: MediaPlayer? = null
    private val guard = FocusGuard(focus)

    /** MA2: one open focus/duck hold per started clip, closed on ANY
     *  terminal — including a stop of a clip that was not (yet) playing, so
     *  the Music Assistant player can never stay ducked. */
    private var clipOpen = false

    private fun openClip() {
        if (!clipOpen) {
            clipOpen = true
            guard.onClipStart()
        }
    }

    private fun closeClip() {
        if (clipOpen) {
            clipOpen = false
            guard.onClipEnd()
        }
    }

    /**
     * Fires once a clip reaches a terminal state — completion, error, or a
     * manual stop while it was actually playing (the bubble's hide timer
     * schedules off exactly these events, docs/ANDROID.md A3).
     */
    var onFinished: (() -> Unit)? = null

    private fun cacheFileFor(urlKey: String): File {
        val dir = File(context.cacheDir, "audio").apply { mkdirs() }
        val hash = MessageDigest.getInstance("SHA-256")
            .digest(urlKey.toByteArray()).joinToString("") { "%02x".format(it) }
            .take(24)
        return File(dir, "$hash.wav")
    }

    fun cached(urlKey: String): File? {
        val f = cacheFileFor(urlKey)
        return if (f.isFile && f.length() > 44) f else null
    }

    fun store(urlKey: String, bytes: ByteArray): File {
        val f = cacheFileFor(urlKey)
        f.writeBytes(bytes)
        return f
    }

    /** Stop anything playing, then speak this file. Off the UI thread it all is anyway. */
    fun play(file: File) {
        stop(notify = false) // a replace is not the old line "finishing"
        openClip() // A6: duck the playing media app while she talks
        try {
            player = MediaPlayer().apply {
                setAudioStreamType(android.media.AudioManager.STREAM_MUSIC)
                setDataSource(file.absolutePath)
                setOnCompletionListener { endClip() }
                setOnErrorListener { _, _, _ -> endClip(); true }
                prepare()
                start()
            }
        } catch (e: Exception) {
            releaseQuiet()
            closeClip()
            onFinished?.invoke() // a clip that cannot play is still a finished line
        }
    }

    /** One terminal for one started clip: release + give the focus back. */
    private fun endClip() {
        releaseQuiet()
        closeClip()
        onFinished?.invoke()
    }

    val isSpeaking: Boolean get() = clipOpen || player?.isPlaying == true

    fun stop(notify: Boolean = true) {
        var wasPlaying = false
        player?.let {
            try {
                wasPlaying = it.isPlaying
                if (wasPlaying) it.stop()
            } catch (e: Exception) { /* ignore */ }
            it.release()
        }
        player = null
        closeClip() // A6: focus back at the media app (MA2: also when not playing)
        if (wasPlaying && notify) onFinished?.invoke() // 'stopped' counts as line end
    }

    private fun releaseQuiet() {
        try {
            player?.release()
        } catch (e: Exception) { /* ignore */ }
        player = null
    }
}
