package dev.riko.companion.music

import dev.riko.companion.core.AppSettings
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * T2 client tool `tidal_play_local` (docs/API.md contract, mirrors the
 * desktop T3 tool): URL candidates per kind, the injected-seam play flow
 * (hand-off → verify → start → verify again), the honest result shapes and
 * the Settings-default music service resolution — all without a device.
 */
class TidalHandoffTest {

    /** Scripted fake: records calls, answers from queues. */
    private class FakeHost(
        val accepted: Set<String>,          // urls the app accepts
        var playingAfterStart: Boolean = true,
        var alreadyPlaying: Boolean = false,
        var startWorks: Boolean = true,
        var searchWorks: Boolean = true,
    ) : TidalHandoff.Host {
        val opened = mutableListOf<String>()
        val sleeps = mutableListOf<Long>()
        val searches = mutableListOf<String>()
        var rikoBrought = 0
        var starts = 0
        private var playing = alreadyPlaying

        override fun open(url: String): Boolean {
            opened += url
            return url in accepted
        }

        override fun sleep(ms: Long) {
            sleeps += ms
        }

        override fun isPlaying(): Boolean = playing

        override fun startPlayback(): Boolean {
            starts++
            if (startWorks) playing = playingAfterStart
            return startWorks
        }

        override fun playFromSearch(query: String): Boolean {
            searches += query
            if (searchWorks) playing = playingAfterStart
            return searchWorks
        }

        override fun bringRikoFront() {
            rikoBrought++
        }
    }

    private fun args(
        kind: String = "track",
        id: String = "42",
        url: String = "https://tidal.com/track/42",
        title: String = "Wind of Change",
        artist: String = "Scorpions",
    ) = JSONObject()
        .put("kind", kind).put("id", id).put("url", url)
        .put("title", title).put("artist", artist)

    @Test
    fun `browse url covers the five kinds and rejects junk`() {
        for (k in listOf("track", "album", "playlist", "mix", "artist")) {
            assertEquals(
                "https://tidal.com/browse/$k/7",
                TidalHandoff.browseUrl(k, "7"),
            )
        }
        assertEquals("https://tidal.com/browse/track/7", TidalHandoff.browseUrl(" TRACK ", "7"))
        assertEquals(null, TidalHandoff.browseUrl("mood", "7"))
        assertEquals(null, TidalHandoff.browseUrl("track", ""))
    }

    @Test
    fun `candidates lead with the browse url then the sharing url`() {
        val got = TidalHandoff.urlCandidates("album", "9", "tidal.com/album/9")
        assertEquals(
            listOf("https://tidal.com/browse/album/9", "https://tidal.com/album/9"),
            got,
        )
        // unknown kind / empty id still offers the hub url alone
        assertEquals(
            listOf("https://x/1"),
            TidalHandoff.urlCandidates("mood", "", "https://x/1"),
        )
        // identical urls appear once
        assertEquals(
            listOf("https://tidal.com/browse/track/5"),
            TidalHandoff.urlCandidates("track", "5", "https://tidal.com/browse/track/5"),
        )
    }

    @Test
    fun `no usable id answers honestly and touches nothing`() {
        val h = FakeHost(emptySet())
        val r = TidalHandoff.play(args(id = "", url = ""), h)
        assertTrue(r.getString("line").contains("don't have a playable"))
        assertTrue("spoken line carries no url", !r.getString("line").contains("http"))
        assertEquals(0, h.opened.size)
        assertEquals(0, h.rikoBrought)
    }

    @Test
    fun `first candidate is handed over, verified play reports Playing`() {
        val h = FakeHost(setOf("https://tidal.com/browse/track/42"), alreadyPlaying = true)
        val r = TidalHandoff.play(args(), h)
        assertEquals(listOf("https://tidal.com/browse/track/42"), h.opened)
        assertEquals("already-playing item is not nudged", 0, h.starts)
        assertEquals("Playing Wind of Change — Scorpions", r.getString("line"))
        assertEquals("https://tidal.com/browse/track/42", r.getString("link"))
        assertTrue("Riko came back to the front", h.rikoBrought > 0)
    }

    @Test
    fun `idle item gets one start attempt on the session then verifies`() {
        val h = FakeHost(setOf("https://tidal.com/browse/album/9"), alreadyPlaying = false)
        val r = TidalHandoff.play(args(kind = "album", id = "9", url = "https://tidal.com/album/9"), h)
        assertEquals(1, h.starts)
        assertTrue("nudge worked: no search needed", h.searches.isEmpty())
        assertEquals("Playing Wind of Change — Scorpions", r.getString("line"))
        assertTrue(h.rikoBrought > 0)
    }

    @Test
    fun `start that does not result in PLAYING says opened but not confirmed`() {
        val h = FakeHost(
            setOf("https://tidal.com/browse/track/42"),
            playingAfterStart = false,
            startWorks = false,
            searchWorks = false,
        )
        val r = TidalHandoff.play(args(artist = ""), h)
        assertTrue(
            "verifies within the budget instead of claiming playback",
            r.getString("line").contains("could not confirm"),
        )
        assertEquals("Opened Wind of Change in TIDAL — I could not confirm playback", r.getString("line"))
        assertTrue("still brought Riko back", h.rikoBrought > 0)
        assertTrue("waited the verify budget", h.sleeps.sum() >= TidalHandoff.VERIFY_BUDGET_MS)
    }

    @Test
    fun `idle session nudges fail, search route starts it and reports Playing`() {
        val h = FakeHost(
            setOf("https://tidal.com/browse/track/42"),
            playingAfterStart = true,
            startWorks = false,
        )
        val r = TidalHandoff.play(args(), h)
        assertEquals(1, h.starts)
        assertEquals(listOf("Wind of Change Scorpions"), h.searches)
        assertEquals("Playing Wind of Change — Scorpions", r.getString("line"))
    }

    @Test
    fun `falls through candidates when the first url is refused`() {
        val h = FakeHost(setOf("https://tidal.com/playlists/7"))
        val r = TidalHandoff.play(args(kind = "playlist", id = "7", url = "https://tidal.com/playlists/7"), h)
        assertEquals(
            listOf("https://tidal.com/browse/playlist/7", "https://tidal.com/playlists/7"),
            h.opened,
        )
        assertTrue(r.getString("line").startsWith("Playing"))
    }

    @Test
    fun `all urls refused names the device problem`() {
        val h = FakeHost(emptySet())
        val r = TidalHandoff.play(args(), h)
        assertTrue(r.getString("line").contains("didn't open"))
        assertEquals(2, h.opened.size)
        assertEquals(0, h.rikoBrought)
    }

    @Test
    fun `missing title falls back to kind and id`() {
        val h = FakeHost(setOf("https://tidal.com/browse/track/42"))
        val r = TidalHandoff.play(args(title = "", artist = ""), h)
        assertEquals("Playing track 42", r.getString("line"))
    }

    @Test
    fun `settings default resolves - explicit wins, else tidal when installed`() {
        assertEquals(
            AppSettings.MUSIC_TIDAL,
            AndroidClientTools.effectiveMusicDefault("tidal", false),
        )
        assertEquals(
            AppSettings.MUSIC_SPOTIFY,
            AndroidClientTools.effectiveMusicDefault("spotify", true),
        )
        assertEquals(
            AppSettings.MUSIC_TIDAL,
            AndroidClientTools.effectiveMusicDefault("", true),
        )
        assertEquals(
            AppSettings.MUSIC_SPOTIFY,
            AndroidClientTools.effectiveMusicDefault("", false),
        )
    }

    @Test
    fun `registration schema matches the API contract`() {
        val s = AndroidClientTools.tidalPlayLocalSchema()
        assertEquals("tidal_play_local", s.getString("name"))
        assertEquals("act", s.getString("risk"))
        assertEquals("always", s.getString("permission_default"))
        val props = s.getJSONObject("parameters").getJSONObject("properties")
        for (k in listOf("kind", "id", "url", "title", "artist")) {
            assertTrue("param $k", props.getJSONObject(k).getString("type") == "string")
        }
        assertFalse("no required list beyond the hub contract", props.length() != 5)
    }
}
