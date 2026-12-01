package dev.riko.companion.music

import android.content.Context
import android.media.AudioManager
import android.view.KeyEvent

/**
 * T2 media-button fallback for docs/ANDROID.md "Music on the Show": when the
 * notification listener (MediaWatch) is NOT granted — or its MediaController
 * is stale — `AudioManager.dispatchMediaKeyEvent` still reaches the active
 * media session (play/pause/next/previous/volume) with no permission at all.
 * Media buttons ride the same route a headset remote takes.
 */
object MediaKeys {

    /** Dashboard/tile action name → media key code; null for unknown actions. */
    fun keyFor(action: String): Int? = when (action) {
        "play" -> KeyEvent.KEYCODE_MEDIA_PLAY
        "pause" -> KeyEvent.KEYCODE_MEDIA_PAUSE
        "play_pause" -> KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE
        "next" -> KeyEvent.KEYCODE_MEDIA_NEXT
        "prev", "previous" -> KeyEvent.KEYCODE_MEDIA_PREVIOUS
        "volume_up" -> KeyEvent.KEYCODE_VOLUME_UP
        "volume_down" -> KeyEvent.KEYCODE_VOLUME_DOWN
        else -> null
    }

    /** Dispatch one media key (down+up) to the active session. Never throws. */
    fun dispatch(context: Context, action: String): Boolean {
        val code = keyFor(action) ?: return false
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            ?: return false
        return try {
            am.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, code))
            am.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_UP, code))
            true
        } catch (e: Exception) {
            false
        }
    }
}
