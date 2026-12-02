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
     * The registration prefs object. `music_default` is the owner's choice
     * from Settings > Music: "tidal" = Music Assistant (the hub's TIDAL
     * catalogue played through MA on this Show), "spotify" = Spotify. With
     * no explicit choice it is Music Assistant while the MA player is on,
     * else Spotify.
     */
    fun prefs(settings: AppSettings): JSONObject =
        JSONObject().put(
            "music_default",
            effectiveMusicDefault(settings.musicDefault, settings.maPlayerOn),
        )

    /** Pure default resolution (JVM-tested): explicit choice always wins. */
    fun effectiveMusicDefault(pref: String, maPlayerOn: Boolean): String =
        when (pref.trim().lowercase()) {
            AppSettings.MUSIC_TIDAL -> AppSettings.MUSIC_TIDAL
            AppSettings.MUSIC_SPOTIFY -> AppSettings.MUSIC_SPOTIFY
            else -> if (maPlayerOn) AppSettings.MUSIC_TIDAL else AppSettings.MUSIC_SPOTIFY
        }

    /**
     * MA2 registration field `music_player: {"kind":"sendspin","name":…}`
     * while Settings > Music "Music Assistant player" is on (null = omit).
     * The name is the MA player's name — never the persona's.
     */
    fun musicPlayer(settings: AppSettings): JSONObject? =
        if (!settings.maPlayerOn) null
        else JSONObject().put("kind", "sendspin").put("name", settings.maPlayerName)
}
