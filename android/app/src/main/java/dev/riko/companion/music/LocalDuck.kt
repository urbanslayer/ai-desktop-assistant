package dev.riko.companion.music

/**
 * MA2 ducking of Riko's OWN music output (docs/MUSIC_ASSISTANT.md round MA2
 * item 3). Her clips take a transient MAY_DUCK audio focus (audio.FocusGuard),
 * and Android ducks OTHER apps' players for it. The in-process Sendspin
 * player belongs to the same app as the focus holder, so the system never
 * ducks it: this refcount ducks it locally instead.
 *
 * Every clip start [acquire]s and every terminal (ended/error/stopped, in a
 * `finally` in the callers) [release]s; the first acquire ducks, the last
 * release restores. A persona switch calls [reset], which restores at once
 * even if a clip's end never arrives. Thread-safe; the listener is called
 * outside the lock with the new state and must post to its own thread.
 */
class LocalDuck {
    private val lock = Any()
    private var held = 0

    @Volatile
    var listener: ((ducked: Boolean) -> Unit)? = null

    val ducked: Boolean get() = synchronized(lock) { held > 0 }

    fun acquire() {
        val changed = synchronized(lock) { held++ == 0 }
        if (changed) notify(true)
    }

    fun release() {
        val changed = synchronized(lock) {
            if (held <= 0) return
            --held == 0
        }
        if (changed) notify(false)
    }

    /** Persona switch / player teardown: restore now, forget open clips. */
    fun reset() {
        val changed = synchronized(lock) {
            val was = held > 0
            held = 0
            was
        }
        if (changed) notify(false)
    }

    private fun notify(ducked: Boolean) {
        runCatching { listener?.invoke(ducked) }
    }

    companion object {
        /**
         * The level the system's own MAY_DUCK uses for other apps' players
         * (AOSP PlaybackActivityMonitor ducks to 0.2 of the volume), so the
         * Sendspin player dips exactly like the Spotify app does.
         */
        const val DUCK_GAIN = 0.2f

        /** The process-wide duck shared by every FocusGuard. */
        val shared = LocalDuck()
    }
}
