package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * JUnit port of the matching cases in tests/test_listen_name_gate.py
 * (TestGateMatching) — every case must agree with the desktop gate;
 * if a case here and riko/name_gate.py diverge, one of them is wrong.
 */
class NameGateTest {

    // ── exact / tokenised matching ──────────────────────────

    @Test
    fun `exact case and punctuation insensitive`() {
        assertTrue(NameGate.mentions("FURINA, what's the time?", listOf("Furina")))
        assertTrue(NameGate.mentions("so... furina, hi", listOf("Furina")))
        assertFalse(NameGate.mentions("the weather is nice", listOf("Furina")))
        // whole-word tokens: a name never matches INSIDE another word
        assertFalse(NameGate.mentions("tsunami season", listOf("Furina")))
    }

    @Test
    fun `fuzzy names`() {
        assertTrue(NameGate.mentions("furrina are you there", listOf("Furina")))
        assertTrue(NameGate.mentions("hey Nicole are you there", listOf("Nicole")))
        assertTrue(NameGate.mentions("azuka what's up", listOf("Asuka")))
        assertFalse(NameGate.mentions("marina what's up", listOf("Furina")))  // COMMON_WORD_GUARD
        assertFalse(NameGate.mentions("the farm is big", listOf("Furina")))
    }

    @Test
    fun `multiline and multiword names`() {
        val names = listOf("Mister Sparkles")
        assertTrue(NameGate.mentions("mister sparkles wake up", names))
        assertTrue(NameGate.mentions("hey Mister Sparkles, hello!", names))
        assertTrue(NameGate.mentions("ok mister sparkels are you up", names))  // fuzzy window
        assertFalse(NameGate.mentions("sparkles, mister of the house", names)) // order matters
        assertFalse(NameGate.mentions("mister who", names))
    }

    @Test
    fun `keyword and alias names`() {
        assertTrue(NameGate.mentions("nick, what's the weather", listOf("Nicole", "nick")))
        assertTrue(NameGate.mentions("Nikkles, are you there", listOf("Nicole", "Nikkles")))
    }

    @Test
    fun `hey name passes`() {
        assertTrue(NameGate.mentions("hey furina are you there", listOf("Furina")))
    }

    // ── find_mention / entries ──────────────────────────────

    private fun entries() = listOf(
        NameGate.Entry("a", "Furina", listOf("Furina"), active = true),
        NameGate.Entry("b", "Nicole", listOf("Nicole"), active = false),
    )

    @Test
    fun `find mention prefers active`() {
        val m1 = NameGate.findMention("Furina, ask Nicole to help", entries())
        assertEquals("a", m1.active?.id)
        assertNull(m1.other) // talk to the host, not the mentioned guest
        val m2 = NameGate.findMention("Nicole, what's up", entries())
        assertNull(m2.active)
        assertEquals("b", m2.other?.id)
        val m3 = NameGate.findMention("what time is it", entries())
        assertNull(m3.active)
        assertNull(m3.other)
    }

    @Test
    fun `persona names dedup keep order`() {
        val names = NameGate.personaNames("Furina", listOf("furina", "Fury"), listOf("FURI", "Furina"))
        assertTrue(names.first() == "Furina")
        assertTrue(names.any { it == "Fury" })
        assertEquals(names.size, names.map { it.lowercase() }.distinct().size)
    }

    @Test
    fun `build entries from roster`() {
        val roster = listOf(
            Triple("furina", "Furina", listOf("furina")),
            Triple("nicole", "Nicole", listOf("nicole", "nick")),
            Triple("sparkles", "Mister Sparkles", listOf("sparkles")),
        )
        val entries = NameGate.buildEntries(roster, "furina", mapOf("nicole" to listOf("Nikkles")))
        assertEquals(3, entries.size)
        assertEquals(listOf("Furina"), entries[0].names)
        assertTrue(entries[1].names.containsAll(listOf("Nicole", "nick", "Nikkles")))
        assertTrue(entries[0].active)
        assertFalse(entries[1].active)
    }

    // ── aliases text ────────────────────────────────────────

    @Test
    fun `alias text parsing`() {
        val m = parseAliasText("Ri, Furina Chan, nicole=Nikkles")
        assertEquals(listOf("Ri", "Furina Chan"), m[""])
        assertEquals(listOf("Nikkles"), m["nicole"])
        assertTrue(parseAliasText("  ").isEmpty())
    }

    // ── corrections (asr.py pass 1, needed before the gate) ─

    @Test
    fun `corrections fix name spellings`() {
        val fixes = ArrayList<String>()
        // 'Farina' is a guard word: without this pass the gate can never
        // fuzzy-match it — exactly the desktop's ordering.
        assertEquals(
            "Furina are you there",
            Corrections.apply("Farina are you there", fixes),
        )
        assertEquals(listOf("Farina -> Furina"), fixes)
        assertEquals("FURINA SHOUTS", Corrections.apply("FAREENA SHOUTS"))
        assertEquals("nothing to fix here", Corrections.apply("nothing to fix here"))
    }

    // ── follow-up window (name_gate.py FollowWindow) ────────

    private class Clock {
        var ms = 0.0
        fun now(): Double = ms
    }

    @Test
    fun `follow window opens expires and re-arms`() {
        val c = Clock()
        val w = FollowWindow(10.0, c::now)
        assertFalse(w.isOpen())
        w.restart()
        assertTrue(w.isOpen())
        c.ms += 9_000.0
        w.restart()   // every accepted utterance re-arms it
        c.ms += 9_000.0
        assertTrue(w.isOpen())   // 9 s after the RESTART, not the first open
        c.ms += 2_000.0
        assertFalse(w.isOpen())
    }

    @Test
    fun `follow window closes on switch and zero disables`() {
        val c = Clock()
        val w = FollowWindow(10.0, c::now)
        w.restart()
        assertTrue(w.isOpen())
        w.close()   // persona switch closes it
        assertFalse(w.isOpen())
        val off = FollowWindow(0.0, c::now)  // follow_up_seconds: 0 disables
        off.restart()
        assertFalse(off.isOpen())
    }

    // ── gate-level routing table (TestGateInSessions cases from
    //    tests/test_listen_name_gate.py, ported at the gate seam: the
    //    session's job is just 'run Corrections, then findMention') ──

    private val roster by lazy {
        NameGate.buildEntries(
            listOf(
                Triple("furina", "Furina", emptyList()),
                Triple("nicole", "Nicole", listOf("nick")),
                Triple("asuka", "Asuka", emptyList()),
            ),
            activeId = "furina",
            aliases = mapOf("nicole" to listOf("Nikkles")),
        )
    }

    @Test
    fun `name anywhere passes - table from the desktop session tests`() {
        // (utterance, expected routed persona; null = ignored, no name)
        val table = listOf(
            Triple("Furina, what's the time", "furina", true),            // name first
            Triple("so furina what is two plus two", "furina", true),
            Triple("what time is it furina", "furina", true),             // name last
            Triple("hey furina are you there", "furina", true),           // 'hey <name>'
            Triple("furrina are you there", "furina", true),              // fuzzy
            Triple("Farina are you there", "furina", true),               // corrections first
            Triple("totally random sentence", null, false),               // ignored quietly
            Triple("tsunami season", null, false),                        // guard word
            Triple("nick, what's the weather", "nicole", true),           // keyword -> other
            Triple("Nikkles, tell me more", "nicole", true),              // alias -> other
        )
        for ((utterance, expect, wasMentioned) in table) {
            val fixed = Corrections.apply(utterance)
            val m = NameGate.findMention(fixed, roster)
            val hit = m.active?.id ?: m.other?.id
            assertEquals("table row: $utterance", expect, hit)
            assertEquals("table row mentioned: $utterance", wasMentioned, hit != null)
        }
    }

    @Test
    fun `any-persona switch is caller-side and can be disabled`() {
        val m = NameGate.findMention("Nicole, what's the weather", roster)
        assertEquals("nicole", m.other?.id)     // -> session switches to her first
        assertNull(m.active)
        // gate 'answer any persona' OFF: only the ACTIVE entry is consulted
        val activeOnly = roster.filter { it.active }
        val off = NameGate.findMention("Nicole, what's the weather", activeOnly)
        assertNull(off.active)
        assertNull(off.other)                   // ignored (no name), no switch
    }

    @Test
    fun `multiword persona wins on the active side`() {
        val entries = NameGate.buildEntries(
            listOf(Triple("ms", "Mister Sparkles", emptyList()), Triple("bo", "Bo", emptyList())),
            activeId = "ms",
            aliases = emptyMap(),
        )
        val m = NameGate.findMention("mister sparkles, a word", entries)
        assertEquals("ms", m.active?.id)
    }

    // ── A7g: ASR-verified wake (second stage) — transcript table ──
    //
    // Video speech in the room fires the head (owner, 2026-12-01: two false
    // turns on transcripts that never named her). A fire is only trusted
    // when the wake clip's OWN transcript addresses the persona. Sentences
    // below are synthetic video talk, not the owner's transcripts.

    private val jahodaNames = NameGate.personaNames("Jahoda", emptyList(), emptyList())

    @Test
    fun `wake transcript accepts the address forms the matcher knows`() {
        for (t in listOf(
            "Hey Jahoda.",                                   // phrase only
            "hey jahoda what's the time",                    // phrase + request
            "Hey Yahoda, open the blinds",                   // fuzzy (asr mishears)
            "johoda, are you there",                         // fuzzy
            "Hey Jehoda",                                    // fuzzy
            "ya hoda what time is it",                       // split mishearing
            "Yehoda are you awake",                          // mishearing table
            "Jehuda, a quick question",                      // mishearing table
            "Jahoda",                                        // bare name
            "ok jahoda, one more thing",                     // vocative 'ok'
        )) assertTrue("wake check must ACCEPT: $t", NameGate.wakeNameMatches(t, jahodaNames))
    }

    @Test
    fun `wake transcript rejects video speech without the name`() {
        for (t in listOf(
            "no tickets for the finals and no photos of the old house",
            "that really gets under your skin, all three of them",
            "so anyway the whole episode was about property taxes",
            "Marina said she would handle the paperwork tomorrow",   // guard word
            "hey you, over here",
            "what time is it anyway",
            "",                                                     // ASR heard nothing
        )) assertFalse("wake check must REJECT: $t", NameGate.wakeNameMatches(t, jahodaNames))
    }

    @Test
    fun `wake check accepts before the roster loaded and mishearings never arm the text gate`() {
        // no roster yet: never swallow audio (same rule as the A2 text gate)
        assertTrue(NameGate.wakeNameMatches("anything at all", emptyList()))
        // the mishearing table is wake-only: a stray 'yehuda' in ordinary
        // conversation must not open the text gate…
        assertFalse(NameGate.mentions("yehuda went to the market", jahodaNames))
        // …but after a fire it counts as her name.
        assertTrue(NameGate.wakeNameMatches("yehuda, what's up", jahodaNames))
    }
}
