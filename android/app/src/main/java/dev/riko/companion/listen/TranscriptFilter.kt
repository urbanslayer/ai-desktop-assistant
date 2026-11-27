package dev.riko.companion.listen

/**
 * What counts as "Whisper invented that" — same rule as the desktop
 * (riko/asr.py `_empty_reason`): drop ONLY empty or punctuation-only
 * transcripts. No phrase blocklist.
 */
object TranscriptFilter {
    /** A drop reason ("no words" / "punctuation only"), or null when real. */
    fun emptyReason(text: String?): String? {
        val t = text?.trim() ?: return "no words"
        if (t.isEmpty()) return "no words"
        if (!t.any { it.isLetterOrDigit() }) return "punctuation only"
        return null
    }
}
