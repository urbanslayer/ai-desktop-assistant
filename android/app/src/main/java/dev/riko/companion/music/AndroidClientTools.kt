package dev.riko.companion.music

import android.content.Context
import dev.riko.companion.core.AppSettings
import org.json.JSONArray
import org.json.JSONObject

/**
 * The client tools this device offers over the hub's client-tool channel
 * (docs/API.md "Client tool channel"), plus the per-device music default the
 * app declares in its registration `prefs` (round T2 — the hub turns
 * `music_default` into one volatile prompt line, never the stable prefix).
 */
object AndroidClientTools {

    /**
     * The `tidal_play_local` registration entry, exactly the docs/API.md
     * contract (same five string fields the hub sends as the desktop T3 tool
     * declares), permission_default "always": starting the music the owner
     * just asked for is no surprise; an owner-set permission still wins.
     */
    fun tidalPlayLocalSchema(): JSONObject = JSONObject()
        .put("name", "tidal_play_local")
        .put("risk", "act")
        .put("permission_default", "always")
        .put(
            "description",
            "Open this resolved TIDAL item in the TIDAL app on this Echo " +
                "Show and start it playing (kind track|album|playlist|" +
                "artist with its id and sharing url). The Show stays on " +
                "Riko afterwards. Trust only the returned line — it comes " +
                "from the device.",
        )
        .put(
            "parameters",
            JSONObject()
                .put("type", "object")
                .put(
                    "properties",
                    JSONObject()
                        .put(
                            "kind",
                            JSONObject()
                                .put("type", "string")
                                .put(
                                    "enum",
                                    JSONArray(listOf("track", "album", "playlist", "artist")),
                                ),
                        )
                        .put(
                            "id",
                            JSONObject()
                                .put("type", "string")
                                .put("description", "TIDAL id (digits or playlist UUID)"),
                        )
                        .put(
                            "url",
                            JSONObject()
                                .put("type", "string")
                                .put("description", "https://tidal.com/<kind>/<id> sharing link"),
                        )
                        .put("title", JSONObject().put("type", "string"))
                        .put(
                            "artist",
                            JSONObject()
                                .put("type", "string")
                                .put("description", "artist names, comma separated (may be empty)"),
                        ),
                ),
        )

    /** Tools to register now: TIDAL only while the TIDAL app is installed. */
    fun tools(context: Context): List<JSONObject> =
        if (TidalHandoff.isInstalled(context)) listOf(tidalPlayLocalSchema()) else emptyList()

    /**
     * The registration prefs object (round T2). `music_default` is the
     * owner's choice from Settings > Music; with no explicit choice it is
     * TIDAL whenever the TIDAL app is installed (the owner's 2026-12-01 ask:
     * "make TIDAL the default, on the Show, for music"), else Spotify.
     */
    fun prefs(settings: AppSettings, tidalInstalled: Boolean): JSONObject =
        JSONObject().put(
            "music_default",
            effectiveMusicDefault(settings.musicDefault, tidalInstalled),
        )

    /** Pure default resolution (JVM-tested): explicit choice always wins. */
    fun effectiveMusicDefault(pref: String, tidalInstalled: Boolean): String =
        when (pref.trim().lowercase()) {
            AppSettings.MUSIC_TIDAL -> AppSettings.MUSIC_TIDAL
            AppSettings.MUSIC_SPOTIFY -> AppSettings.MUSIC_SPOTIFY
            else -> if (tidalInstalled) AppSettings.MUSIC_TIDAL else AppSettings.MUSIC_SPOTIFY
        }
}
