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
        stop()
        try {
            player = MediaPlayer().apply {
                setAudioStreamType(android.media.AudioManager.STREAM_MUSIC)
                setDataSource(file.absolutePath)
                setOnCompletionListener { releaseQuiet() }
                setOnErrorListener { _, _, _ -> releaseQuiet(); true }
                prepare()
                start()
            }
        } catch (e: Exception) {
            releaseQuiet()
        }
    }

    val isSpeaking: Boolean get() = player?.isPlaying == true

    fun stop() {
        player?.let {
            try {
                if (it.isPlaying) it.stop()
            } catch (e: Exception) { /* ignore */ }
            it.release()
        }
        player = null
    }

    private fun releaseQuiet() {
        try {
            player?.release()
        } catch (e: Exception) { /* ignore */ }
        player = null
    }
}
