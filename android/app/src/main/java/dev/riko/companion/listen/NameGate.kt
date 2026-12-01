package dev.riko.companion.listen

/**
 * Name gate for wake-word mode — a port of riko/name_gate.py (its pure
 * matching half) plus the correction pass riko/asr.py runs before the gate
 * sees the transcript. The ACTIVE persona's hub name + keywords + Settings
 * aliases open the gate; with anyPersona on, another persona's name also
 * opens it and the session switches to HER first (docs/ANDROID.md A2).
 *
 * Deliberately NOT ported: dictation (Android has none), the tray/env
 * switches (mode selection is the Settings listen_mode instead).
 */
object NameGate {

    // riko/asr.py constants, kept identical so both systems agree.
    const val FUZZY_MIN_RATIO = 0.8
    const val FUZZY_MIN_LEN = 4

    /** Real English words the fuzzy pass must never rewrite (asr.py guard). */
    val COMMON_WORD_GUARD: Set<String> = (
        "farina marina arena sienna fiona flora fauna piranha senora senor amigo " +
            "forma formula family famous finally friend banana pizza pasta salsa ninja " +
            "rina rico miko"
        ).split(" ").filter { it.isNotBlank() }.toSet()

    /** Words that open a direct address ('hey Furina ...') — name_gate.py. */
    val VOCATIVES = setOf("hey", "hi", "hello", "yo", "ok", "okay", "oh", "oi", "excuse", "psst")

    /**
     * A7: strip the addressed phrase ("hey <name>") from a wake-word clip's
     * transcript before it goes to the chat (docs/ANDROID.md: the pre-roll
     * ships the wake word inside the clip). Removes the first
     * vocative(+name) pair — or a leading bare name — and returns the rest;
     * returns the text unchanged when no address is at the front.
     */
    fun stripVocative(text: String, names: List<String>): String {
        val parts = text.trim().split(Regex("\\s+")).filter { it.isNotBlank() }
        if (parts.isEmpty() || names.isEmpty()) return text
        val low = parts.map { t -> tokens(t).firstOrNull() ?: t.lowercase() }
        fun nameAt(i: Int): Boolean =
            i < low.size && names.any { wordHit(low[i], it.lowercase()) }
        val cut = when {
            low[0] in VOCATIVES && nameAt(1) -> 2                       // "hey jarvis ..."
            nameAt(0) && parts.size > 1 -> 1                            // "jarvis ..."
            else -> 0
        }
        if (cut == 0) return text
        return parts.subList(cut, parts.size).joinToString(" ").trim()  // "" if phrase-only
    }

    /** Lowercase, punctuation-insensitive word tokens ('what's' stays one). */
    fun tokens(text: String): List<String> =
        Regex("[a-z0-9]+(?:['’\\-][a-z0-9]+)*").findAll(text.lowercase()).map { it.value }.toList()

    /** difflib.SequenceMatcher(None, a, b).ratio() for short lowercase words. */
    fun difflibRatio(a: String, b: String): Double {
        fun matches(s1: Int, e1: Int, s2: Int, e2: Int): Int {
            // find_longest_match, then recurse left/right (SequenceMatcher)
            val bRef = HashMap<Char, MutableList<Int>>()
            for (j in s2 until e2) bRef.getOrPut(b[j]) { ArrayList() }.add(j)
            var bestI = s1
            var bestJ = s2
            var bestSize = 0
            var i = s1
            while (i < e1) {
                for (j in bRef[a[i]] ?: emptyList()) {
                    if (j < s2) continue
                    var k = 1
                    while (i + k < e1 && j + k < e2 && a[i + k] == b[j + k]) k++
                    if (k > bestSize) {
                        bestI = i; bestJ = j; bestSize = k
                    }
                }
                i++
            }
            if (bestSize == 0) return 0
            var total = bestSize
            if (bestI > s1 && bestJ > s2) total += matches(s1, bestI, s2, bestJ)
            if (bestI + bestSize < e1 && bestJ + bestSize < e2) {
                total += matches(bestI + bestSize, e1, bestJ + bestSize, e2)
            }
            return total
        }
        val total = a.length + b.length
        if (total == 0) return 1.0
        return 2.0 * matches(0, a.length, 0, b.length) / total
    }

    /** Plain Jaro-Winkler (Winkler prefix bonus 0.1, prefix capped at 4). */
    fun jaroWinkler(a: String, b: String): Double {
        if (a == b) return 1.0
        if (a.isEmpty() || b.isEmpty()) return 0.0
        val window = maxOf(a.length, b.length) / 2 - 1
        val aHit = BooleanArray(a.length)
        val bHit = BooleanArray(b.length)
        var matches = 0
        for (i in a.indices) {
            val lo = maxOf(0, i - window)
            val hi = minOf(i + window + 1, b.length)
            for (j in lo until hi) {
                if (!bHit[j] && b[j] == a[i]) {
                    aHit[i] = true; bHit[j] = true; matches++; break
                }
            }
        }
        if (matches == 0) return 0.0
        var k = 0
        var transposes = 0
        for (i in a.indices) {
            if (aHit[i]) {
                while (!bHit[k]) k++
                if (a[i] != b[k]) transposes++
                k++
            }
        }
        transposes /= 2
        val jaro = (matches.toDouble() / a.length + matches.toDouble() / b.length +
            (matches - transposes).toDouble() / matches) / 3.0
        var prefix = 0
        for (i in 0 until minOf(4, minOf(a.length, b.length))) {
            if (a[i] != b[i]) break
            prefix++
        }
        return jaro + 0.1 * prefix * (1 - jaro)
    }

    /** asr._similar: the better of difflib ratio and Jaro-Winkler. */
    fun similar(a: String, b: String): Double =
        maxOf(difflibRatio(a, b), jaroWinkler(a, b))

    /** One token vs one name word (name_gate.py _word_hit). */
    fun wordHit(word: String, target: String): Boolean {
        if (word == target) return true
        if (word.length < FUZZY_MIN_LEN || target.length < FUZZY_MIN_LEN ||
            word in COMMON_WORD_GUARD || target in COMMON_WORD_GUARD
        ) return false
        return similar(word, target) >= FUZZY_MIN_RATIO
    }

    /** Does `text` address anybody by one of `names` (anywhere in it)? */
    fun mentions(text: String, names: List<String>): Boolean {
        var toks = tokens(text).toMutableList()
        while (toks.isNotEmpty() && toks[0] in VOCATIVES) toks.removeAt(0)
        if (toks.isEmpty()) return false
        for (name in names) {
            val nt = tokens(name)
            if (nt.isEmpty()) continue
            if (nt.size == 1) {
                if (toks.any { wordHit(it, nt[0]) }) return true
            } else if (toks.size >= nt.size) {
                for (i in 0..toks.size - nt.size) {
                    if (toks.subList(i, i + nt.size).indices.all {
                            wordHit(toks[i + it], nt[it])
                        }
                    ) return true
                }
            }
        }
        return false
    }

    /**
     * A7g: known ASR mishearings that the [wordHit] fuzzy layer still misses
     * (owner: video speech fires the head; a real wake must be provable from
     * the transcript). Deliberately tiny and conservative — only variants of
     * persona names whose difflib/Jaro-Winkler score sits BELOW
     * [FUZZY_MIN_RATIO], so ordinary English words never enter the wake
     * vocabulary ('yahoda', 'johoda', 'jehoda', 'hoda' (in "ya hoda") and the
     * single-letter-shift spellings already pass the fuzzy layer on their
     * own and need no entry here). Keyed by the lowercase name; consulted
     * only by [wakeNameMatches] after a head fired — never by the text gate,
     * so a random "yehuda" in a conversation still cannot open it.
     */
    val ASR_MISHEARINGS: Map<String, List<String>> = mapOf(
        "jahoda" to listOf("yehoda", "yehuda", "jehuda"),
    )

    /**
     * A7g second-stage wake verification: does this wake clip's ASR
     * transcript actually address the fired persona (her name / keyword /
     * alias, fuzzy [mentions], plus the [ASR_MISHEARINGS] spellings)?
     * Empty `names` (no roster loaded yet) accepts — like the A2 text gate,
     * the app must never swallow audio before it knows who it talks to.
     */
    fun wakeNameMatches(transcript: String, names: List<String>): Boolean {
        if (names.isEmpty()) return true
        val all = ArrayList(names)
        for (n in names) ASR_MISHEARINGS[n.trim().lowercase()]?.let { all += it }
        return mentions(transcript, all)
    }

    /** Everything that answers to one persona: name + keywords + aliases. */
    fun personaNames(name: String, keywords: List<String>, aliases: List<String>): List<String> {
        val out = ArrayList<String>()
        for (n in listOf(name) + keywords + aliases) {
            val t = n.trim()
            if (t.isNotEmpty() && out.none { it.equals(t, ignoreCase = true) }) out.add(t)
        }
        return out
    }

    data class Entry(val id: String, val name: String, val names: List<String>, val active: Boolean)

    /** Gate entries from the hub's persona roster, one per persona. */
    fun buildEntries(
        personas: List<Triple<String, String, List<String>>>,  // (id, name, keywords)
        activeId: String,
        aliases: Map<String, List<String>>,                    // personaId ("") = active
    ): List<Entry> {
        val seen = HashSet<String>()
        val out = ArrayList<Entry>()
        for ((pid, pname, keywords) in personas) {
            if (pid.isEmpty() || !seen.add(pid)) continue
            out.add(
                Entry(
                    pid, pname.ifEmpty { pid },
                    personaNames(pname, keywords, aliases[pid] ?: emptyList()),
                    pid == activeId,
                ),
            )
        }
        return out
    }

    class Mention(val active: Entry?, val other: Entry?)

    /** Active persona wins over any other mention (name_gate.py). */
    fun findMention(text: String, entries: List<Entry>): Mention {
        var other: Entry? = null
        for (e in entries) {
            if (mentions(text, e.names)) {
                if (e.active) return Mention(e, null)
                if (other == null) other = e
            }
        }
        return Mention(null, other)
    }
}

/**
 * Settings > Voice > name aliases for one persona id ("" = active).
 * The EditText holds a comma-separated list; 'id=alias' entries apply to
 * that persona. (Android shape of the desktop's listen.name_aliases map.)
 */
fun parseAliasText(raw: String): Map<String, List<String>> {
    val out = HashMap<String, MutableList<String>>()
    val plain = ArrayList<String>()
    for (part in raw.split(',')) {
        val p = part.trim()
        if (p.isEmpty()) continue
        val eq = p.indexOf('=')
        if (eq > 0) {
            out.getOrPut(p.substring(0, eq).trim()) { ArrayList() }
                .add(p.substring(eq + 1).trim())
        } else plain.add(p)
    }
    if (plain.isNotEmpty()) out.getOrPut("") { ArrayList() }.addAll(plain)
    return out
}

/**
 * "She answered, so the next few seconds are still the conversation"
 * (name_gate.py FollowWindow). followUpSeconds = 0 disables it entirely.
 * Clock injectable for deterministic tests; guarded — the session worker
 * and the mic thread both touch it.
 */
class FollowWindow(
    val followUpSeconds: Double,
    private val nowMs: () -> Double = { System.nanoTime() / 1_000_000.0 },
) {
    private var untilMs = 0.0

    fun isOpen(): Boolean = followUpSeconds > 0 && nowMs() < untilMs

    /** Every accepted utterance re-arms the window. */
    fun restart() {
        if (followUpSeconds > 0) untilMs = nowMs() + followUpSeconds * 1000.0
    }

    /** A persona switch closes it. */
    fun close() {
        untilMs = 0.0
    }
}

/**
 * riko/asr.py apply_corrections, pass 1 only (the exact table — the same
 * one the desktop gate relies on: 'Farina' is a COMMON_WORD_GUARD word, so
 * without this pass the gate could never fuzzy-match it to Furina).
 * Pass 2 (capitalised fuzzy) needs the full vocabulary and is desktop-only
 * here: the wake gate's own fuzzy layer covers near-miss names.
 */
object Corrections {
    private val TABLE = mapOf(
        "Farina" to "Furina", "Fareena" to "Furina",
        "Furena" to "Furina", "Fureena" to "Furina",
    )

    private val TOKEN = Regex("[a-zA-Z]+")

    /** Corrected text; `fixes` collects "Farina -> Furina" style notes. */
    fun apply(text: String, fixes: MutableList<String>? = null): String {
        if (text.isEmpty()) return text
        return TOKEN.replace(text) { m ->
            val word = m.value
            TABLE.entries.firstOrNull { it.key.equals(word, ignoreCase = true) }?.let { e ->
                val fixed = matchCase(word, e.value)
                if (fixed != word) fixes?.add("$word -> $fixed")
                return@replace fixed
            }
            word
        }
    }

    private fun matchCase(source: String, target: String): String = when {
        source.all { it.isUpperCase() } -> target.uppercase()
        source.first().isUpperCase() -> target.replaceFirstChar { it.uppercase() }
        else -> target.lowercase()
    }
}
