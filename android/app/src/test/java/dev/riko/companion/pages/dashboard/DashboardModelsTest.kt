package dev.riko.companion.pages.dashboard

import dev.riko.companion.hub.HaEntity
import dev.riko.companion.hub.SpotifyNow
import dev.riko.companion.hub.Timer
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A6 mapping table (docs/ANDROID.md "Dashboard widgets"): tile layout rules,
 * timer remaining-time text, the now-playing source preference (MA2c:
 * in-app player first) and the
 * Home Assistant state → tile mapping, driven with the exact hub item
 * shapes GET /api/dashboard/ha/states returns (tests/fake_ha_dashboard.py
 * feeds hub/dashboard.py, whose whitelist defines these attrs).
 */
class DashboardModelsTest {

    // ── tile layout ─────────────────────────────────────────

    @Test
    fun `defaults put clock now-playing and the info strip on page 1 and HA on page 2`() {
        val layout = TileLayout.parse("", 2)
        assertEquals(listOf(TileLayout.CLOCK, TileLayout.NOW_PLAYING, TileLayout.STRIP), TileLayout.tilesForPage(layout, 1))
        assertEquals(listOf(TileLayout.HA), TileLayout.tilesForPage(layout, 2))
    }

    @Test
    fun `parse honours stored choices and clamps to the page count`() {
        val layout = TileLayout.parse("clock=3;ha=1;junk=9", 2)
        // clock=3 clamped to 2, ha moved to page 1, junk ignored
        assertEquals(2, layout.getValue(TileLayout.CLOCK))
        assertEquals(1, layout.getValue(TileLayout.HA))
        assertEquals(1, layout.getValue(TileLayout.NOW_PLAYING)) // default kept
    }

    @Test
    fun `format round-trips through parse`() {
        val stored = "clock=1;now_playing=2;strip=1;ha=3"
        assertEquals(stored, TileLayout.format(TileLayout.parse(stored, 3)))
    }

    @Test
    fun `saved layouts with timers migrate to the info strip`() {
        // DB1: a pre-DB1 layout keeps its page for the strip, formats as strip.
        val old = TileLayout.parse("clock=1;now_playing=2;timers=3;ha=1", 3)
        assertEquals(3, old.getValue(TileLayout.STRIP))
        assertFalse(TileLayout.TIMERS in old)
        assertEquals("clock=1;now_playing=2;strip=3;ha=1", TileLayout.format(old))
        // an explicit strip= wins over a leftover timers= in either order
        assertEquals(2, TileLayout.parse("strip=2;timers=1", 3).getValue(TileLayout.STRIP))
        assertEquals(2, TileLayout.parse("timers=1;strip=2", 3).getValue(TileLayout.STRIP))
        // junk numbers fall back to the default page
        assertEquals(1, TileLayout.parse("timers=x", 2).getValue(TileLayout.STRIP))
    }

    // ── timers ──────────────────────────────────────────────

    @Test
    fun `remaining time formats`() {
        val t = 60_000L
        assertEquals("45s", remainingText(45_000, 0))
        assertEquals("12m", remainingText(12 * t + 30_000, 0))
        assertEquals("3h 05m", remainingText(3 * 60 * t + 5 * t, 0))
        assertEquals("2d 4h", remainingText(2 * 24 * 60 * t + 4 * 60 * t, 0))
        assertEquals("now", remainingText(5_000L, 10_000L))
        assertEquals("?", remainingText(0, 0))
        assertEquals("?", remainingText(0, 0))
    }

    @Test
    fun `only pending and firing timers show and the label falls back to the prompt`() {
        val timers = listOf(
            Timer(1, "pasta", "timer pasta", 60_000, "pending"),
            Timer(2, "", "turn the oven off in 5 min", 60_000, "firing"),
            Timer(3, "old", "", 1, "fired"),
            Timer(4, "gone", "", 1, "cancelled"),
        )
        val visible = visibleTimers(timers)
        assertEquals(listOf(1, 2), visible.map { it.id })
        assertEquals("pasta", timerLabel(visible[0]))
        assertEquals("turn the oven off in 5 min", timerLabel(visible[1]))
    }

    // ── now playing source preference ───────────────────────

    private fun local(playing: Boolean, title: String = "Local Song") =
        LocalMedia(title, "Local Artist", playing, "fm.player")

    private fun hub(playing: Boolean, track: String = "Hub Song") =
        SpotifyNow(playing, track, "Hub Artist", "https://art.example/a.jpg", "Kitchen")

    @Test
    fun `local playing wins over a playing hub snapshot`() {
        val now = chooseNowPlaying(local(true), hub(true))
        assertEquals(NowSource.LOCAL, now.source)
        assertEquals("Local Song", now.title)
        assertTrue(now.controlsLocal)
        assertFalse(now.controlsHub)
    }

    @Test
    fun `hub playing beats a merely paused local session`() {
        val now = chooseNowPlaying(local(false), hub(true))
        assertEquals(NowSource.HUB, now.source)
        assertEquals("Hub Song", now.title)
        assertTrue(now.controlsHub)
    }

    @Test
    fun `paused local session beats a paused hub snapshot`() {
        val now = chooseNowPlaying(local(false), hub(false))
        assertEquals(NowSource.LOCAL, now.source)
        assertFalse(now.playing)
    }

    @Test
    fun `paused hub snapshot is used when there is no local session`() {
        val now = chooseNowPlaying(null, hub(false))
        assertEquals(NowSource.HUB, now.source)
    }

    @Test
    fun `nothing anywhere is the empty source`() {
        val now = chooseNowPlaying(null, null)
        assertEquals(NowSource.NONE, now.source)
        assertFalse(now.controlsLocal)
        assertFalse(now.controlsHub)
    }

    @Test
    fun `empty hub snapshot is nothing playing, not a fake Spotify title`() {
        // A6b device review: this is the LIVE shape of GET
        // /api/spotify/now-playing when nothing plays — the old mapping
        // rendered it as a paused "Spotify" track with an error-looking icon.
        val idle = SpotifyNow(false, "", "", "", "")
        val now = chooseNowPlaying(null, idle)
        assertEquals(NowSource.NONE, now.source)
        assertEquals("", now.title)
        assertFalse(now.controlsHub)
    }

    @Test
    fun `idle hub snapshot keeps the device name for the small line`() {
        val idle = SpotifyNow(false, "", "", "", "Living Room Speaker")
        val now = chooseNowPlaying(null, idle)
        assertEquals(NowSource.NONE, now.source)
        assertEquals("Living Room Speaker", now.idleDevice)
    }

    // ── MA2c: the in-app Music Assistant (Sendspin) player ──

    private fun app(playing: Boolean, title: String = "Lion", connected: Boolean = true) =
        InAppMedia(title, "May'n", "Lion EP", playing, connected)

    /** Every rung of the KDoc ladder, top to bottom (MA2c order). */
    @Test
    fun `full priority order - in-app, local, hub playing, then in-app, local, hub paused, then empty`() {
        data class Case(val inApp: InAppMedia?, val local: LocalMedia?, val hub: SpotifyNow?, val want: NowSource, val playing: Boolean)
        val cases = listOf(
            // 1. in-app playing beats everything else playing
            Case(app(true), local(true), hub(true), NowSource.SENDSPIN, true),
            // 2. local playing beats hub playing and a paused in-app player
            Case(app(false), local(true), hub(true), NowSource.LOCAL, true),
            // 3. hub playing beats every paused source
            Case(app(false), local(false), hub(true), NowSource.HUB, true),
            // 4. paused in-app (with a title) beats paused local + hub
            Case(app(false), local(false), hub(false), NowSource.SENDSPIN, false),
            // 5. paused local beats paused hub (in-app has no title)
            Case(app(false, title = ""), local(false), hub(false), NowSource.LOCAL, false),
            // 6. paused hub
            Case(app(false, title = ""), null, hub(false), NowSource.HUB, false),
            // 7. empty
            Case(app(false, title = ""), null, null, NowSource.NONE, false),
        )
        for ((i, c) in cases.withIndex()) {
            val now = chooseNowPlaying(c.local, c.hub, c.inApp)
            assertEquals("rung ${i + 1}: source", c.want, now.source)
            assertEquals("rung ${i + 1}: playing", c.playing, now.playing)
        }
    }

    @Test
    fun `in-app playing carries title artist album and owns the controls`() {
        val now = chooseNowPlaying(null, hub(true), app(true))
        assertEquals(NowSource.SENDSPIN, now.source)
        assertEquals("Lion", now.title)
        assertEquals("May'n", now.artist)
        assertEquals("Lion EP", now.album)
        assertEquals("in-app art is a bitmap, never the hub's URL", "", now.artUrl)
        assertTrue(now.controlsInApp)
        assertFalse(now.controlsLocal)
        assertFalse(now.controlsHub)
    }

    @Test
    fun `a disconnected in-app player is ignored even if it still has a title`() {
        val now = chooseNowPlaying(null, hub(false), app(true, connected = false))
        assertEquals(NowSource.HUB, now.source)
    }

    @Test
    fun `connected in-app player with no title and paused is not a source`() {
        val idle = SpotifyNow(false, "", "", "", "")
        val now = chooseNowPlaying(null, idle, app(false, title = ""))
        assertEquals(NowSource.NONE, now.source)
    }

    @Test
    fun `playing in-app player without metadata yet still owns the tile`() {
        val now = chooseNowPlaying(local(true), null, app(true, title = ""))
        assertEquals(NowSource.SENDSPIN, now.source)
        assertTrue(now.playing)
    }

    // ── no-scroll grid plan (A6b) ───────────────────────────

    @Test
    fun `default page one lays out as clock plus now playing over the fixed-height strip`() {
        val rows = TileLayout.gridForPage(listOf(TileLayout.CLOCK, TileLayout.NOW_PLAYING, TileLayout.STRIP))
        assertEquals(2, rows.size)
        assertEquals(listOf(TileLayout.CLOCK, TileLayout.NOW_PLAYING), rows[0].tiles)
        assertEquals(listOf(TileLayout.STRIP), rows[1].tiles)
        // DB1: the strip is a fixed-height row (no weight) so its content
        // never changes the page's measured layout; the top row fills.
        assertEquals(TileLayout.STRIP_DP, rows[1].fixedDp)
        assertEquals(0f, rows[1].weight)
        assertTrue(rows[0].weight > 0f && rows[0].fixedDp == 0)
    }

    @Test
    fun `grid plan covers every tile exactly once for any combo`() {
        // Every subset of the four tile kinds, in the page's KINDS order.
        val combos = mutableListOf<List<String>>()
        for (mask in 0 until (1 shl TileLayout.KINDS.size)) {
            combos += TileLayout.KINDS.filterIndexed { i, _ -> mask and (1 shl i) != 0 }
        }
        for (combo in combos) {
            val planned = TileLayout.gridForPage(combo).flatMap { it.tiles }.sorted()
            assertEquals("plan must cover $combo exactly once", combo.sorted(), planned)
        }
    }

    @Test
    fun `transport buttons map to spotify control actions`() {
        assertEquals("toggle", spotifyActionFor("play_pause"))
        assertEquals("next", spotifyActionFor("next"))
        assertEquals("previous", spotifyActionFor("prev"))
        assertNullAction()
    }

    private fun assertNullAction() {
        assertEquals(null, spotifyActionFor("wat"))
    }

    // ── Home Assistant tiles (real hub item shapes) ─────────

    private fun entity(id: String, state: String, attrs: String): HaEntity =
        HaEntity(
            entityId = id,
            name = id.substringAfter('.').replace('_', ' '),
            domain = id.substringBefore('.'),
            state = state,
            attrs = JSONObject(attrs),
        )

    @Test
    fun `light on is an enabled toggle`() {
        val tile = haTile(entity("light.kitchen", "on", "{}")) as HaTile.Toggle
        assertTrue(tile.on)
        assertTrue(tile.enabled)
        assertEquals("light.kitchen", tile.entityId)
    }

    @Test
    fun `switch and fan and input_boolean are toggles too`() {
        assertTrue(haTile(entity("switch.fan_plug", "off", "{}")) is HaTile.Toggle)
        assertTrue(haTile(entity("fan.bedroom", "on", "{}")) is HaTile.Toggle)
        assertTrue(haTile(entity("input_boolean.alarm", "off", "{}")) is HaTile.Toggle)
    }

    @Test
    fun `scene and script are one-run tiles`() {
        val tile = haTile(entity("scene.movie", "scening", "{}")) as HaTile.Run
        assertEquals("scening", tile.stateText)
    }

    @Test
    fun `sensor joins value and unit - non-numeric keeps the plain state`() {
        val temp = haTile(entity("sensor.temp", "21.5", """{"unit_of_measurement":"°C"}""")) as HaTile.Sensor
        assertEquals("21.5 °C", temp.value)
        val status = haTile(entity("sensor.status", "idle", """{"unit_of_measurement":"x"}""")) as HaTile.Sensor
        assertEquals("idle", status.value) // not numeric → no unit tail
        val bare = haTile(entity("sensor.count", "3", "{}")) as HaTile.Sensor
        assertEquals("3", bare.value)
    }

    @Test
    fun `binary_sensor is a read-only sensor tile`() {
        val tile = haTile(entity("binary_sensor.door", "on", """{"device_class":"door"}""")) as HaTile.Sensor
        assertEquals("on", tile.value)
    }

    @Test
    fun `climate shows current and target - missing target is a dash`() {
        val full = haTile(
            entity("climate.bedroom", "heat", """{"current_temperature":19.5,"temperature":21.0}"""),
        ) as HaTile.Climate
        assertEquals("19.5", full.current)
        assertEquals("21.0", full.target)
        val noTarget = haTile(
            entity("climate.bath", "off", """{"current_temperature":18.0,"temperature":null}"""),
        ) as HaTile.Climate
        assertEquals("—", noTarget.target)
    }

    @Test
    fun `cover carries state and position`() {
        val tile = haTile(entity("cover.blinds", "open", """{"current_position":80}""")) as HaTile.Cover
        assertEquals(80, tile.position)
        assertEquals("open", tile.stateText)
        val none = haTile(entity("cover.gate", "closed", "{}")) as HaTile.Cover
        assertEquals(null, none.position)
    }

    @Test
    fun `media player tile gets title artist proxied picture and play state`() {
        val tile = haTile(
            entity(
                "media_player.tv", "playing",
                """{"media_title":"Dune","media_artist":"Various",""" +
                    """"entity_picture":"/api/dashboard/ha/picture/media_player.tv"}""",
            ),
        ) as HaTile.Media
        assertEquals("Dune", tile.title)
        assertEquals("Various", tile.artist)
        assertEquals("/api/dashboard/ha/picture/media_player.tv", tile.picturePath)
        assertTrue(tile.playing)
    }

    @Test
    fun `weather tile shows temperature and humidity`() {
        val tile = haTile(
            entity("weather.home", "sunny", """{"temperature":7.5,"humidity":88}"""),
        ) as HaTile.Weather
        assertEquals("7.5", tile.temperature)
        assertEquals("88", tile.humidity)
    }

    @Test
    fun `unknown domains are read-only state tiles`() {
        val tile = haTile(entity("vacuum.roomba", "docked", "{}")) as HaTile.Other
        assertEquals("docked", tile.stateText)
    }

    @Test
    fun `unavailable greys the tile out and kills its controls`() {
        val dead = haTile(entity("light.kitchen", "unavailable", "{}"))
        assertFalse(dead.enabled)
        assertEquals("unavailable", dead.stateText)
    }

    @Test
    fun `unknown sensor state is a disabled sensor tile`() {
        val tile = haTile(entity("sensor.temp", "unknown", """{"unit_of_measurement":"°C"}""")) as HaTile.Sensor
        assertFalse(tile.enabled)
        assertEquals("—", tile.value)
    }
}
