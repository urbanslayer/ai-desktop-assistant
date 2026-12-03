package dev.riko.companion.music

/**
 * MA6b (docs/MUSIC_ASSISTANT.md "MA6", docs/DANCE.md): decides whether the
 * Show's avatar dances. She dances ONLY while the Show's own Music Assistant
 * player (the in-app Sendspin player, [InAppNowPlaying]) is PLAYING and the
 * "Dance to music" switch is on. Paused, stopped, disconnected or moved to
 * another player (MA stops this one) → off, and the page fades her out over
 * ~1 s (dance.js). Music on any other device never makes her dance.
 *
 * The verdict reaches the page as the SAME command the desktop sends:
 * `dance:state {"on":bool,"bpm":int}` (client/index.html). The page adds
 * the gentle intensity while she listens/thinks/speaks (status events) and
 * yields to gestures by itself, so this class only owns the "is her player
 * playing" rule.
 *
 * [sink] runs once per verdict CHANGE (and on [evaluate] with force), on
 * the caller's thread — the store's listeners run on main.
 */
class ShowDance(
    private val store: InAppNowPlaying,
    private val enabled: () -> Boolean,
    private val bpm: () -> Int,
    private val sink: (Verdict) -> Unit,
) {

    data class Verdict(val on: Boolean, val bpm: Int, val reason: String) {
        /** The page command body (client/index.html `dance:state`). */
        fun command(): String = "dance:state {\"on\":$on,\"bpm\":$bpm}"
    }

    @Volatile
    var verdict: Verdict? = null
        private set

    private val listener: () -> Unit = { evaluate() }
    private var attached = false

    fun attach() {
        if (attached) return
        attached = true
        store.addListener(listener)
        evaluate()
    }

    fun detach() {
        if (!attached) return
        attached = false
        store.removeListener(listener)
    }

    /** Re-read the player + settings; emit when the verdict changed (or [force]). */
    fun evaluate(force: Boolean = false) {
        val v = decide(store.snapshot, enabled(), bpm())
        if (!force && v == verdict) return
        verdict = v
        sink(v)
    }

    companion object {
        /** Pure rule (JVM-tested). bpm is clamped 70–160 like the setting. */
        fun decide(snap: InAppNowPlaying.Snapshot, enabled: Boolean, bpm: Int): Verdict {
            val b = dev.riko.companion.core.AppSettings.clampBpm(bpm)
            val reason = when {
                !enabled -> "switch off"
                !snap.connected -> "player offline"
                !snap.playing -> "not playing"
                else -> "playing"
            }
            return Verdict(reason == "playing", b, reason)
        }
    }
}
