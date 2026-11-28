package dev.riko.companion

/**
 * Bubble lifetime rules (docs/ANDROID.md, owner review A3): a spoken line
 * hides 6 s after its clip ends ('ended' / 'error' / 'stopped'); a text-only
 * line with no audio hides after 4 s + 60 ms per character, capped at 20 s.
 * A new line replaces the old one immediately, and any persona switch
 * clears the bubble at once so an old persona's line never sits under a
 * new avatar. Pure numbers — the pane/session side just schedules them.
 */
object BubbleTiming {
    /** Hide this long after her voice for the current line finished. */
    const val AFTER_VOICE_MS = 6_000L

    /** Text-only fallback: base + per-char, so long answers stay readable. */
    const val TEXT_BASE_MS = 4_000L
    const val TEXT_PER_CHAR_MS = 60L
    const val TEXT_MAX_MS = 20_000L

    fun textOnlyDelayMs(text: String): Long =
        minOf(TEXT_BASE_MS + TEXT_PER_CHAR_MS * text.length, TEXT_MAX_MS)
}
