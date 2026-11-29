package dev.riko.companion.audio

import android.content.Context
import android.media.AudioManager

/**
 * A6 audio focus seam (docs/ANDROID.md "Music on the Show"): her voice clips
 * take a transient MAY_DUCK focus so Android ducks whatever media app is
 * playing on the Show, and give it back the moment the clip ends — no custom
 * ducking code (the desktop's MPRIS ducking has no Android twin).
 */
interface Focus {
    /** True when the system granted the duck focus. */
    fun requestDuck(): Boolean

    fun abandonDuck()
}

class MediaFocus(context: Context) : Focus {
    private val audio: AudioManager =
        context.getSystemService(Context.AUDIO_SERVICE) as AudioManager

    // Kept referenced for the API level we target (30): the legacy API still
    // works and needs no AudioFocusRequest ceremony.
    private val listener = AudioManager.OnAudioFocusChangeListener { }

    override fun requestDuck(): Boolean = try {
        @Suppress("DEPRECATION")
        audio.requestAudioFocus(
            listener, AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK,
        ) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED
    } catch (e: Exception) {
        false
    }

    override fun abandonDuck() {
        try {
            @Suppress("DEPRECATION")
            audio.abandonAudioFocus(listener)
        } catch (e: Exception) { /* nothing held */ }
    }
}

/**
 * Exactly-once focus pairing around one spoken clip (both the MediaPlayer
 * fallback and the avatar page's clip path route through this). A replace
 * (new clip while the old plays) keeps ONE request alive: the first start
 * requests, the last end releases — never an abandon in the middle of speech.
 */
class FocusGuard(private val focus: Focus?) {
    private var held = 0

    fun onClipStart() {
        if (held == 0) runCatching { focus?.requestDuck() }
        held++
    }

    fun onClipEnd() {
        if (held <= 0) return
        held--
        if (held == 0) runCatching { focus?.abandonDuck() }
    }

    val holding: Boolean get() = held > 0
}
