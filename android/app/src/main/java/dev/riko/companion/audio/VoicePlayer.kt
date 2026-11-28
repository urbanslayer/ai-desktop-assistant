package dev.riko.companion.audio

import android.content.Context
import android.media.MediaPlayer
import java.io.File
import java.security.MessageDigest

/**
 * Plays the hub's speech clips through STREAM_MUSIC (docs/ANDROID.md echo
 * rule) and caches the bytes by URL, exactly like the desktop: the first
 * fetch of an audio URL synthesises hub-side, every later one is a file read.
 */
class VoicePlayer(private val context: Context) {
    private var player: MediaPlayer? = null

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
        try {
            player = MediaPlayer().apply {
                setAudioStreamType(android.media.AudioManager.STREAM_MUSIC)
                setDataSource(file.absolutePath)
                setOnCompletionListener { releaseQuiet(); onFinished?.invoke() }
                setOnErrorListener { _, _, _ -> releaseQuiet(); onFinished?.invoke(); true }
                prepare()
                start()
            }
        } catch (e: Exception) {
            releaseQuiet()
            onFinished?.invoke() // a clip that cannot play is still a finished line
        }
    }

    val isSpeaking: Boolean get() = player?.isPlaying == true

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
        if (wasPlaying && notify) onFinished?.invoke() // 'stopped' counts as line end
    }

    private fun releaseQuiet() {
        try {
            player?.release()
        } catch (e: Exception) { /* ignore */ }
        player = null
    }
}
