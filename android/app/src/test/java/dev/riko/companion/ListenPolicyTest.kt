package dev.riko.companion

import dev.riko.companion.core.AppSettings
import dev.riko.companion.listen.ListenMode
import dev.riko.companion.listen.ListenPolicy
import dev.riko.companion.listen.TranscriptFilter
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** A1: push-to-talk is the only implemented mode; the others fall back. */
class ListenPolicyTest {

    @Test
    fun `push to talk runs as itself`() {
        assertEquals(ListenMode.PUSH_TO_TALK, ListenPolicy.effectiveMode(AppSettings.MODE_PUSH_TO_TALK))
        assertTrue(ListenPolicy.isImplemented(ListenMode.PUSH_TO_TALK))
    }

    @Test
    fun `always and wake_word fall back to push to talk in A1`() {
        assertEquals(ListenMode.PUSH_TO_TALK, ListenPolicy.effectiveMode(AppSettings.MODE_ALWAYS))
        assertEquals(ListenMode.PUSH_TO_TALK, ListenPolicy.effectiveMode(AppSettings.MODE_WAKE_WORD))
        assertFalse(ListenPolicy.isImplemented(ListenMode.ALWAYS))
        assertFalse(ListenPolicy.isImplemented(ListenMode.WAKE_WORD))
        // the requested mode is still remembered for A2:
        assertEquals(ListenMode.ALWAYS, ListenPolicy.fromSetting(AppSettings.MODE_ALWAYS))
    }

    @Test
    fun `garbage setting lands on push to talk`() {
        assertEquals(ListenMode.PUSH_TO_TALK, ListenPolicy.effectiveMode("sideways"))
        assertEquals(ListenMode.PUSH_TO_TALK, ListenPolicy.effectiveMode(""))
    }
}

/** Drop ONLY empty / punctuation-only transcripts (docs/ANDROID.md rule). */
class TranscriptFilterTest {

    @Test
    fun `real words always pass`() {
        assertNull(TranscriptFilter.emptyReason("Riko, wake up"))
        assertNull(TranscriptFilter.emptyReason("hm."))
        assertNull(TranscriptFilter.emptyReason("7"))
    }

    @Test
    fun `invention noise drops`() {
        assertEquals("no words", TranscriptFilter.emptyReason(""))
        assertEquals("no words", TranscriptFilter.emptyReason("   "))
        assertEquals("no words", TranscriptFilter.emptyReason(null))
        assertEquals("punctuation only", TranscriptFilter.emptyReason("…!?."))
        assertEquals("punctuation only", TranscriptFilter.emptyReason(", . '"))
    }
}

/** Registry contract: later rounds append one line without touching the shell. */
class PageRegistryTest {

    @Test
    fun `home is first and ids are unique`() {
        assertEquals("home", dev.riko.companion.pages.PageRegistry.pages.first().id)
        val ids = dev.riko.companion.pages.PageRegistry.pages.map { it.id }
        assertEquals(ids.size, ids.toSet().size)
    }
}
