package dev.riko.companion.pages.dashboard

import dev.riko.companion.hub.MaPlayer
import dev.riko.companion.hub.MaPlayers
import dev.riko.companion.hub.SpotifyNow
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** MA3 source ladder (docs/MUSIC_ASSISTANT.md "MA3 Android"). */
class MaNowPlayingModelsTest {
    private val tv = MaNow("media_player.tv", "Living room TV", "playing", "Lion", "May'n", hasArt = true)
    private val tvPaused = tv.copy(state = "paused")
    private val own = MaNow("media_player.riko_show", "Riko Show", "playing", "Lion", "May'n", own = true)
    private val appPlaying = InAppMedia("Song A", "Artist A", playing = true)
    private val appPaused = InAppMedia("Old track", "Old artist", playing = false)
    private val localPlaying = LocalMedia("Local", "L", true, "com.example.player")
    private val spotify = SpotifyNow(true, "Sp", "S", "https://i.scdn.example.com/x", "PC")

    @Test
    fun `in-app playing beats an active MA player`() {
        assertEquals(NowSource.SENDSPIN, chooseNowPlaying(null, null, appPlaying, tv).source)
    }

    @Test
    fun `MA active playing beats local and Spotify playing`() {
        val n = chooseNowPlaying(localPlaying, spotify, null, tv)
        assertEquals(NowSource.MA, n.source)
        assertEquals("media_player.tv", n.entityId)
        assertEquals("Living room TV", n.playerName)
        assertTrue(n.playing)
        assertTrue(n.artUrl, n.artUrl.startsWith("/api/music-assistant/players/media_player.tv/art?v="))
    }

    @Test
    fun `after a move a paused TV beats the stale paused in-app track`() {
        val n = chooseNowPlaying(null, null, appPaused, tvPaused)
        assertEquals(NowSource.MA, n.source)
        assertEquals("Lion", n.title)
    }

    @Test
    fun `playing anywhere beats a paused MA player`() {
        assertEquals(NowSource.LOCAL, chooseNowPlaying(localPlaying, null, null, tvPaused).source)
        assertEquals(NowSource.HUB, chooseNowPlaying(null, spotify, null, tvPaused).source)
    }

    @Test
    fun `own MA player defers to the connected in-app player`() {
        assertEquals(NowSource.SENDSPIN, chooseNowPlaying(null, null, appPaused, own.copy(state = "paused")).source)
        // in-app not connected (player off): the hub's view of our own player shows
        assertEquals(NowSource.MA, chooseNowPlaying(null, null, null, own).source)
    }

    @Test
    fun `art url changes with the track`() {
        val a = chooseNowPlaying(null, null, null, tv).artUrl
        val b = chooseNowPlaying(null, null, null, tv.copy(title = "Next")).artUrl
        assertTrue(a != b)
        assertEquals("", chooseNowPlaying(null, null, null, tv.copy(hasArt = false)).artUrl)
    }

    @Test
    fun `maNowOf picks the active player only while playing or paused`() {
        val players = MaPlayers(
            listOf(
                MaPlayer("media_player.riko_show", "Riko  show", "idle"),
                MaPlayer("media_player.tv", "Living room TV", "playing", "Lion", "May'n", hasArt = true),
            ),
            active = "media_player.tv",
        )
        val n = maNowOf(players, "Riko Show")!!
        assertEquals("media_player.tv", n.entityId)
        assertEquals(false, n.own)
        assertNull(maNowOf(players.copy(active = "media_player.riko_show"), "Riko Show"))
        assertNull(maNowOf(players.copy(active = ""), "Riko Show"))
        assertNull(maNowOf(players.copy(active = "media_player.gone"), "Riko Show"))
        assertNull(maNowOf(null, "Riko Show"))
        val ownActive = players.copy(
            players = listOf(MaPlayer("media_player.riko_show", "Riko  show", "paused", "X")),
            active = "media_player.riko_show",
        )
        assertEquals(true, maNowOf(ownActive, "riko show")!!.own)
    }

    @Test
    fun `tile buttons map to explicit MA actions`() {
        assertEquals("pause", maActionFor("play_pause", playing = true))
        assertEquals("play", maActionFor("play_pause", playing = false))
        assertEquals("next", maActionFor("next", true))
        assertEquals("previous", maActionFor("prev", true))
        assertNull(maActionFor("bogus", true))
    }
}
