package dev.riko.companion.music

import dev.riko.companion.core.AppSettings
import org.json.JSONObject

/**
 * What this device declares in its hub registration (docs/API.md "Client
 * tool channel"): client tools, the per-device music default in `prefs`
 * (round T2 — the hub turns `music_default` into one volatile prompt line,
 * never the stable prefix), and since MA2 the `music_player` it hosts.
 *
 * MA2 (docs/MUSIC_ASSISTANT.md): the TIDAL-app hand-off and its
 * `tidal_play_local` tool are gone from Android; TIDAL plays through Music
 * Assistant on the in-app Sendspin player ([SendspinPlayer]), which the hub
 * finds by the registered `music_player` name.
 */
object AndroidClientTools {

    /** Client tools this device runs. None since MA2 (the hub drives MA). */
    fun tools(): List<JSONObject> = emptyList()

    /**
     * The registration prefs object. MA6b (docs/MUSIC_ASSISTANT.md "MA6"):
     * `music_default` is always Music Assistant (wire value "tidal") — every
     * play on this Show goes to its own MA player, and the hub plays "on
     * Spotify" through MA's Spotify provider. The Show no longer has a
     * Spotify playback branch.
     */
    fun prefs(settings: AppSettings): JSONObject =
        JSONObject().put("music_default", settings.musicDefault)

    /**
     * MA2 registration field `music_player: {"kind":"sendspin","name":…}`
     * while Settings > Music "Music Assistant player" is on (null = omit).
     * The name is the MA player's name — never the persona's.
     */
    fun musicPlayer(settings: AppSettings): JSONObject? =
        if (!settings.maPlayerOn) null
        else JSONObject().put("kind", "sendspin").put("name", settings.maPlayerName)
}
