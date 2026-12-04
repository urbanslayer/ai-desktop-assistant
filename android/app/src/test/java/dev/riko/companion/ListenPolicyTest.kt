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

/** A2: all three modes run as themselves (VAD + name gate landed). */
class ListenPolicyTest {

    @Test
    fun `push to talk runs as itself`() {
        assertEquals(ListenMode.PUSH_TO_TALK, ListenPolicy.effectiveMode(AppSettings.MODE_PUSH_TO_TALK))
        assertTrue(ListenPolicy.isImplemented(ListenMode.PUSH_TO_TALK))
    }

    @Test
    fun `always and wake_word run as themselves in A2`() {
        assertEquals(ListenMode.ALWAYS, ListenPolicy.effectiveMode(AppSettings.MODE_ALWAYS))
        assertEquals(ListenMode.WAKE_WORD, ListenPolicy.effectiveMode(AppSettings.MODE_WAKE_WORD))
        assertTrue(ListenPolicy.isImplemented(ListenMode.ALWAYS))
        assertTrue(ListenPolicy.isImplemented(ListenMode.WAKE_WORD))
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
    fun `dashboard 1 is first and ids are unique`() {
        assertEquals("dashboard1", dev.riko.companion.pages.PageRegistry.pages.first().id)
        val ids = dev.riko.companion.pages.PageRegistry.pages.map { it.id }
        assertEquals(ids.size, ids.toSet().size)
    }

    // HOME1 (owner): the Home page is gone; the clock/now-playing/strip
    // dashboard is page 1 (index 0 = start page, wake and Settings return).
    @Test
    fun `page order is dashboards then playlists frame more with no home page`() {
        val reg = dev.riko.companion.pages.PageRegistry
        assertEquals(
            listOf("dashboard1", "playlists", "frame", "more"),
            reg.pagesFor(1).map { it.id },
        )
        assertEquals(
            listOf("dashboard1", "dashboard2", "playlists", "frame", "more"),
            reg.pagesFor(2).map { it.id },
        )
        assertEquals(
            listOf("dashboard1", "dashboard2", "dashboard3", "playlists", "frame", "more"),
            reg.pagesFor(3).map { it.id },
        )
        for (n in 0..5) {
            val ids = reg.pagesFor(n).map { it.id }
            assertEquals("start page for $n dashboard pages", "dashboard1", ids[0])
            org.junit.Assert.assertFalse("no home page ($n)", "home" in ids)
        }
    }
}
