package dev.riko.companion.asr

/**
 * Builds the Whisper vocabulary prompt exactly like the desktop's
 * `riko/asr.py: asr_prompt()` — active persona first, the hub's other
 * persona names, then Settings vocabulary; deduped case-insensitively,
 * order preserved, joined with ", " and a final '.', capped at 200 chars
 * (whole words dropped from the end, never cut mid-word).
 */
object Vocabulary {
    const val ASR_PROMPT_MAX = 200

    fun words(activePersonaName: String, personaNames: List<String>, extraCsv: String): List<String> {
        val out = mutableListOf<String>()
        val seen = mutableSetOf<String>()

        fun add(w: String) {
            val t = w.trim()
            if (t.isNotEmpty() && t.lowercase() !in seen) {
                seen += t.lowercase()
                out += t
            }
        }

        add(activePersonaName)
        personaNames.forEach(::add)
        extraCsv.split(',').forEach(::add)
        return out
    }

    fun prompt(activePersonaName: String, personaNames: List<String>, extraCsv: String): String {
        var built = ""
        for (w in words(activePersonaName, personaNames, extraCsv)) {
            val candidate = if (built.isEmpty()) w else "$built, $w"
            if (candidate.length + 1 > ASR_PROMPT_MAX) break // +1 for the '.'
            built = candidate
        }
        return if (built.isEmpty()) "" else "$built."
    }
}
