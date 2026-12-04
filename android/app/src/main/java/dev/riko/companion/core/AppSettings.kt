package dev.riko.companion.core

/**
 * Every non-secret setting, with the defaults docs/ANDROID.md commits to.
 * The hub URL starts BLANK on purpose (no real LAN address may ship in the
 * APK); the Settings UI only shows `http://192.0.2.51:8002` as a hint.
 */
class AppSettings(private val store: KeyValueStore) {

    // ── Connection ──────────────────────────────────────────
    var hubUrl: String
        get() = store.getString(KEY_HUB_URL, "")
        set(v) = store.putString(KEY_HUB_URL, v.trim().trimEnd('/'))
    var deviceName: String
        get() = store.getString(KEY_DEVICE_NAME, DEFAULT_DEVICE_NAME)
        set(v) = store.putString(KEY_DEVICE_NAME, v.ifBlank { DEFAULT_DEVICE_NAME })
    var asrUrl: String
        get() = store.getString(KEY_ASR_URL, "")
        set(v) = store.putString(KEY_ASR_URL, v.trim().trimEnd('/'))
    /** Comma-separated extra Whisper vocabulary (persona names come from the hub). */
    var vocabulary: String
        get() = store.getString(KEY_VOCABULARY, "")
        set(v) = store.putString(KEY_VOCABULARY, v)

    // ── Voice ───────────────────────────────────────────────
    /** push_to_talk | always | wake_word. Only ptt works in A1 (see ListenPolicy). */
    var listenMode: String
        get() = store.getString(KEY_LISTEN_MODE, MODE_PUSH_TO_TALK)
        set(v) = store.putString(KEY_LISTEN_MODE, v)
    var nameAliases: String
        get() = store.getString(KEY_NAME_ALIASES, "")
        set(v) = store.putString(KEY_NAME_ALIASES, v)
    /** Mirrors the desktop's listen.follow_up_seconds (0 = off). */
    var followUpSeconds: Int
        get() = store.getInt(KEY_FOLLOW_UP, DEFAULT_FOLLOW_UP_SECONDS)
        set(v) = store.putInt(KEY_FOLLOW_UP, v.coerceIn(0, 300))
    /** listen.name_gate_any_persona (desktop default on): other names switch. */
    var nameGateAnyPersona: Boolean
        get() = store.getBoolean(KEY_GATE_ANY_PERSONA, true)
        set(v) = store.putBoolean(KEY_GATE_ANY_PERSONA, v)
    /** always_listen.threshold (VAD speech-probability cutoff). */
    var vadThreshold: Float
        get() = store.getString(KEY_VAD_THRESHOLD, "")
            .toFloatOrNull()?.coerceIn(0.2f, 0.9f) ?: DEFAULT_VAD_THRESHOLD
        set(v) = store.putString(KEY_VAD_THRESHOLD, v.coerceIn(0.2f, 0.9f).toString())
    /** A7: on-device wake-word head score cutoff (docs: 0.5 default).
     *  A7b: the fallback base for personas whose head ships no threshold. */
    var wakeThreshold: Float
        get() = store.getString(KEY_WAKE_THRESHOLD, "")
            .toFloatOrNull()?.coerceIn(0.2f, 0.9f) ?: DEFAULT_WAKE_THRESHOLD
        set(v) = store.putString(KEY_WAKE_THRESHOLD, v.coerceIn(0.2f, 0.9f).toString())
    /** A7b: Settings sensitivity slider — offset in [-0.2, +0.2] added to the
     *  per-head threshold the hub ships (wakeword.threshold), negative hears
     *  more. 0 = ship default. */
    var wakeSensitivity: Float
        get() = store.getString(KEY_WAKE_SENSITIVITY, "")
            .toFloatOrNull()?.coerceIn(-0.2f, 0.2f) ?: DEFAULT_WAKE_SENSITIVITY
        set(v) = store.putString(KEY_WAKE_SENSITIVITY, v.coerceIn(-0.2f, 0.2f).toString())
    /** always_listen.silence_ms: this much quiet ends an utterance. */
    var vadSilenceMs: Int
        get() = store.getInt(KEY_VAD_SILENCE_MS, DEFAULT_VAD_SILENCE_MS)
        set(v) = store.putInt(KEY_VAD_SILENCE_MS, v.coerceIn(300, 5000))
    /** A7e opt-in: keep the last 20 gated wake windows as local WAVs under
     *  files/diag/wake/ for threshold tuning. Default OFF; never uploaded. */
    var wakeSaveClips: Boolean
        get() = store.getBoolean(KEY_WAKE_SAVE_CLIPS, DEFAULT_WAKE_SAVE_CLIPS)
        set(v) = store.putBoolean(KEY_WAKE_SAVE_CLIPS, v)

    // ── Avatar ──────────────────────────────────────────────
    /** left | right | off (docs/ANDROID.md: A3 replaces the pane content only). */
    var avatarSide: String
        get() = store.getString(KEY_AVATAR_SIDE, AVATAR_LEFT)
        set(v) = store.putString(KEY_AVATAR_SIDE, if (v == AVATAR_RIGHT || v == AVATAR_OFF) v else AVATAR_LEFT)
    var avatarWidthPct: Int
        get() = store.getInt(KEY_AVATAR_WIDTH, DEFAULT_AVATAR_WIDTH_PCT)
        set(v) = store.putInt(KEY_AVATAR_WIDTH, v.coerceIn(MIN_AVATAR_WIDTH_PCT, MAX_AVATAR_WIDTH_PCT))
    /**
     * UX1 (owner report: two reply bubbles at once): ONE bubble shows her
     * reply — the avatar page's while the pane is LIVE, the native strip
     * bubble only as the pane-off/loading/fallback display. This switch
     * (Settings > Avatar, default ON) turns reply TEXT off entirely: voice
     * only, no page bubble and no native bubble. Status chips (listening,
     * heard-nothing, mic muted, camera covered, errors) are unaffected.
     */
    var speechBubble: Boolean
        get() = store.getBoolean(KEY_SPEECH_BUBBLE, true)
        set(v) = store.putBoolean(KEY_SPEECH_BUBBLE, v)

    // ── Kiosk ───────────────────────────────────────────────
    var keepScreenOn: Boolean
        get() = store.getBoolean(KEY_KEEP_SCREEN_ON, true)
        set(v) = store.putBoolean(KEY_KEEP_SCREEN_ON, v)
    var showOverLock: Boolean
        get() = store.getBoolean(KEY_SHOW_OVER_LOCK, true)
        set(v) = store.putBoolean(KEY_SHOW_OVER_LOCK, v)
    /**
     * UI2: "auto" | "landscape" | "portrait"; "" = unset → the
     * device-appropriate default (see core.ScreenOrientation: landscape on
     * naturally-landscape panels like the Show, auto on phones).
     */
    var screenOrientation: String
        get() = store.getString(KEY_SCREEN_ORIENT, "")
        set(v) = store.putString(
            KEY_SCREEN_ORIENT,
            if (v == "landscape" || v == "portrait" || v == "auto") v else "",
        )
    /** Salted PBKDF2 hash (see [PinHash]); "" = no PIN. */
    var pinHash: String
        get() = store.getString(KEY_PIN_HASH, "")
        set(v) = store.putString(KEY_PIN_HASH, v)

    // ── Presence (A5) ───────────────────────────────────────
    /** Settings > Presence camera on/off. Off = presence off: dashboard
     *  stays up, camera released, touch/voice only (docs/ANDROID.md). */
    var presenceCameraOn: Boolean
        get() = store.getBoolean(KEY_PRESENCE_CAMERA, true)
        set(v) = store.putBoolean(KEY_PRESENCE_CAMERA, v)
    /** Quiet period before the photo frame becomes the idle screen.
     *  Minimum 1 minute so the behaviour can also be watched live. */
    var presenceAwayMinutes: Int
        get() = store.getInt(KEY_PRESENCE_AWAY_MIN, DEFAULT_PRESENCE_AWAY_MIN)
        set(v) = store.putInt(KEY_PRESENCE_AWAY_MIN, v.coerceIn(1, 240))
    /** Wake greets at most once per this window (0 = always greet). */
    var presenceGreetCooldownMinutes: Int
        get() = store.getInt(KEY_PRESENCE_COOLDOWN, DEFAULT_PRESENCE_COOLDOWN)
        set(v) = store.putInt(KEY_PRESENCE_COOLDOWN, v.coerceIn(0, 720))
    /** MotionDetector sensitivity 0..1 (low light gets a bigger floor). */
    var presenceSensitivity: Float
        get() = store.getString(KEY_PRESENCE_SENS, "")
            .toFloatOrNull()?.coerceIn(0f, 1f) ?: DEFAULT_PRESENCE_SENSITIVITY
        set(v) = store.putString(KEY_PRESENCE_SENS, v.coerceIn(0f, 1f).toString())
    /** Debug line: state + fps + score, small text over the bottom strip. */
    var presenceDebugLine: Boolean
        get() = store.getBoolean(KEY_PRESENCE_DEBUG, false)
        set(v) = store.putBoolean(KEY_PRESENCE_DEBUG, v)
    /** Wall-clock ms of the last greeting (startup or wake), survives
     *  restarts — the cooldown must outlive an app restart (docs A5). */
    var presenceLastGreetingMs: Long
        get() = store.getString(KEY_PRESENCE_LAST_GREET, "").toLongOrNull() ?: 0L
        set(v) = store.putString(KEY_PRESENCE_LAST_GREET, v.toString())

    // ── Dashboard (A6) ──────────────────────────────────────
    /** Number of dashboard pages in the pager, 1–3 (docs/ANDROID.md A6). */
    var dashboardPages: Int
        get() = store.getInt(KEY_DASHBOARD_PAGES, DEFAULT_DASHBOARD_PAGES)
            .coerceIn(1, MAX_DASHBOARD_PAGES)
        set(v) = store.putInt(KEY_DASHBOARD_PAGES, v.coerceIn(1, MAX_DASHBOARD_PAGES))
    /**
     * Which dashboard page each tile sits on, stored as
     * `clock=1;now_playing=1;strip=1;ha=2` (a pre-DB1 `timers=` reads as
     * `strip=`; parsed/clamped by
     * [dev.riko.companion.pages.dashboard.TileLayout]).
     */
    var dashboardTilePages: String
        get() = store.getString(KEY_DASHBOARD_TILES, "")
        set(v) = store.putString(KEY_DASHBOARD_TILES, v)
    /** Poll interval for tile data WHILE a dashboard page is visible. */
    var dashboardRefreshSeconds: Int
        get() = store.getInt(KEY_DASHBOARD_REFRESH, DEFAULT_DASHBOARD_REFRESH_S)
            .coerceIn(MIN_DASHBOARD_REFRESH_S, 600)
        set(v) = store.putInt(KEY_DASHBOARD_REFRESH, v.coerceIn(MIN_DASHBOARD_REFRESH_S, 600))

    // ── Music (T2 → MA6b) ───────────────────────────────────
    /**
     * MA6b (docs/MUSIC_ASSISTANT.md "MA6"): every play on this Show goes to
     * its own Music Assistant player — the hub plays "on Spotify" through
     * MA's Spotify provider — so the registration `music_default` is always
     * Music Assistant (wire value "tidal", docs/API.md). The old Settings >
     * Music choice is gone; [migrateMusicDefault] drops a stored "spotify"
     * (or any) value silently.
     */
    val musicDefault: String
        get() = MUSIC_TIDAL

    /** MA6b: forget the retired per-device music choice (no-op when absent). */
    fun migrateMusicDefault() {
        if (store.getString(KEY_MUSIC_DEFAULT, "").isNotEmpty()) store.remove(KEY_MUSIC_DEFAULT)
    }

    /**
     * MA6b dance (docs/DANCE.md, Settings > Music "Dance to music", default
     * ON): the avatar dances while the Show's own Music Assistant player
     * plays. Off = never.
     */
    var danceOn: Boolean
        get() = store.getBoolean(KEY_DANCE_ON, true)
        set(v) = store.putBoolean(KEY_DANCE_ON, v)

    /** Fixed dance tempo (docs/DANCE.md `dance_bpm`): default 112, clamped 70–160. */
    var danceBpm: Int
        get() = clampBpm(store.getInt(KEY_DANCE_BPM, DEFAULT_DANCE_BPM))
        set(v) = store.putInt(KEY_DANCE_BPM, clampBpm(v))

    /**
     * MEM1 (Settings > Music "Close idle music apps", default ON): Riko
     * evicts any music app whose MediaSession it has seen sitting NOT
     * playing for 10 min while Riko is in front, and immediately on a
     * memory-pressure trim (see music.IdlePlayerReaper). Never kills a
     * playing one.
     */
    var musicCloseIdle: Boolean
        get() = store.getBoolean(KEY_MUSIC_CLOSE_IDLE, true)
        set(v) = store.putBoolean(KEY_MUSIC_CLOSE_IDLE, v)

    /**
     * MEM1 (Settings > Kiosk): after a system kill / a stranded player UI,
     * Riko tries to bring itself back to the front (listener reconnect,
     * USER_PRESENT, and — with "Display over other apps" granted — the
     * idle-player watchdog). Default ON; off = never start from background.
     */
    var kioskRecoveryOn: Boolean
        get() = store.getBoolean(KEY_KIOSK_RECOVERY, true)
        set(v) = store.putBoolean(KEY_KIOSK_RECOVERY, v)

    /**
     * DIM1 (Settings > Kiosk "Dim screen after", default 10 min): after this
     * many minutes with NO touch and NO voice command the window brightness
     * drops to [dimBrightnessPct]. Music playing does NOT count as activity.
     * 0 = Off (never dim). See kiosk.ScreenDimmer.
     */
    var dimAfterMinutes: Int
        get() = store.getInt(KEY_DIM_AFTER_MIN, DEFAULT_DIM_AFTER_MIN)
        set(v) = store.putInt(KEY_DIM_AFTER_MIN, v)

    /**
     * DIM1 (Settings > Kiosk "Dim brightness", default 3 %): the window
     * brightness used while dimmed, percent of full (clamped 1–30 — checked
     * on the Show: 3 % is visible but dim, not black).
     */
    var dimBrightnessPct: Int
        get() = clampDimPct(store.getInt(KEY_DIM_BRIGHTNESS_PCT, DEFAULT_DIM_BRIGHTNESS_PCT))
        set(v) = store.putInt(KEY_DIM_BRIGHTNESS_PCT, clampDimPct(v))

    // ── Music Assistant player (MA2, docs/MUSIC_ASSISTANT.md) ──
    /**
     * Settings > Music "Music Assistant player" (default ON): the in-app
     * Sendspin player ([dev.riko.companion.music.SendspinPlayer]) that
     * Music Assistant streams to.
     */
    var maPlayerOn: Boolean
        get() = store.getBoolean(KEY_MA_PLAYER_ON, true)
        set(v) = store.putBoolean(KEY_MA_PLAYER_ON, v)

    /**
     * The player's name in Music Assistant (and in the hub registration's
     * `music_player`). Fixed default "Riko Show" — never the persona name,
     * so switching personas never renames the MA player. Blank = default.
     */
    var maPlayerName: String
        get() = store.getString(KEY_MA_PLAYER_NAME, "").trim().ifEmpty { DEFAULT_MA_PLAYER_NAME }
        set(v) = store.putString(KEY_MA_PLAYER_NAME, v.trim().take(MAX_MA_PLAYER_NAME))

    /**
     * Optional fallback for networks where mDNS fails: dial this Music
     * Assistant Sendspin server (e.g. `ws://192.0.2.10:8927/sendspin`)
     * instead of advertising and waiting. Blank = advertise (no config).
     */
    var maServerUrl: String
        get() = store.getString(KEY_MA_SERVER_URL, "").trim()
        set(v) = store.putString(KEY_MA_SERVER_URL, v.trim())

    /** Codec listed first in client/hello: "flac" (default) or "opus". */
    var maCodec: String
        get() = store.getString(KEY_MA_CODEC, MA_CODEC_FLAC).let {
            if (it == MA_CODEC_OPUS) MA_CODEC_OPUS else MA_CODEC_FLAC
        }
        set(v) = store.putString(KEY_MA_CODEC, if (v == MA_CODEC_OPUS) MA_CODEC_OPUS else MA_CODEC_FLAC)

    /**
     * MA3 (docs/MUSIC_ASSISTANT.md): the Playlists page's shuffle switch —
     * how a tapped favourite playlist starts. Default ON, remembered.
     */
    var playlistShuffle: Boolean
        get() = store.getBoolean(KEY_PLAYLIST_SHUFFLE, true)
        set(v) = store.putBoolean(KEY_PLAYLIST_SHUFFLE, v)

    // ── Identity ────────────────────────────────────────────
    /** Stable registration id, `android-<8 hex>`, minted on first start. */
    var clientId: String
        get() = store.getString(KEY_CLIENT_ID, "")
        set(v) = store.putString(KEY_CLIENT_ID, v)

    /** Last successful connection verdict ("online" | "offline" | "unauthorized" | ""). */
    var lastConnection: String
        get() = store.getString(KEY_LAST_CONNECTION, "")
        set(v) = store.putString(KEY_LAST_CONNECTION, v)

    /** A3: why the avatar pane fell back ("" = live / nothing to say).
     *  Shown under Settings > Avatar. Internal string, never a secret. */
    var avatarStatus: String
        get() = store.getString(KEY_AVATAR_STATUS, "")
        set(v) = store.putString(KEY_AVATAR_STATUS, v)

    companion object {
        const val KEY_HUB_URL = "hub_url"
        const val KEY_DEVICE_NAME = "device_name"
        const val KEY_ASR_URL = "asr_url"
        const val KEY_VOCABULARY = "vocabulary"
        const val KEY_LISTEN_MODE = "listen_mode"
        const val KEY_NAME_ALIASES = "name_aliases"
        const val KEY_FOLLOW_UP = "follow_up_seconds"
        const val KEY_GATE_ANY_PERSONA = "name_gate_any_persona"
        const val KEY_VAD_THRESHOLD = "vad_threshold"
        const val KEY_VAD_SILENCE_MS = "vad_silence_ms"
        const val KEY_AVATAR_SIDE = "avatar_side"
        const val KEY_AVATAR_WIDTH = "avatar_width_pct"
        const val KEY_SPEECH_BUBBLE = "speech_bubble"
        const val KEY_KEEP_SCREEN_ON = "keep_screen_on"
        const val KEY_SHOW_OVER_LOCK = "show_over_lock"
        const val KEY_PIN_HASH = "pin_hash"
        const val KEY_CLIENT_ID = "client_id"
        const val KEY_LAST_CONNECTION = "last_connection"
        const val KEY_AVATAR_STATUS = "avatar_status"
        const val KEY_PRESENCE_CAMERA = "presence_camera_on"
        const val KEY_PRESENCE_AWAY_MIN = "presence_away_minutes"
        const val KEY_PRESENCE_COOLDOWN = "presence_greet_cooldown_minutes"
        const val KEY_PRESENCE_SENS = "presence_sensitivity"
        const val KEY_PRESENCE_DEBUG = "presence_debug_line"
        const val KEY_PRESENCE_LAST_GREET = "presence_last_greeting_ms"
        const val KEY_MUSIC_DEFAULT = "music_default"
        const val KEY_MUSIC_CLOSE_IDLE = "music_close_idle"
        const val KEY_DANCE_ON = "dance_on"
        const val KEY_DANCE_BPM = "dance_bpm"
        const val DEFAULT_DANCE_BPM = 112
        const val MIN_DANCE_BPM = 70
        const val MAX_DANCE_BPM = 160

        fun clampBpm(v: Int): Int = v.coerceIn(MIN_DANCE_BPM, MAX_DANCE_BPM)
        const val KEY_KIOSK_RECOVERY = "kiosk_recovery_on"
        const val KEY_DIM_AFTER_MIN = "dim_after_minutes"
        const val KEY_DIM_BRIGHTNESS_PCT = "dim_brightness_pct"
        const val DEFAULT_DIM_AFTER_MIN = 10
        const val DEFAULT_DIM_BRIGHTNESS_PCT = 3
        const val MIN_DIM_PCT = 1
        const val MAX_DIM_PCT = 30

        /** DIM1: the allowed "Dim screen after" choices, minutes (0 = Off). */
        val DIM_AFTER_CHOICES_MIN = listOf(0, 1, 2, 5, 10, 15, 30)

        fun clampDimPct(v: Int): Int = v.coerceIn(MIN_DIM_PCT, MAX_DIM_PCT)
        const val KEY_MA_PLAYER_ON = "ma_player_on"
        const val KEY_MA_PLAYER_NAME = "ma_player_name"
        const val KEY_MA_SERVER_URL = "ma_server_url"
        const val KEY_MA_CODEC = "ma_codec"
        const val KEY_PLAYLIST_SHUFFLE = "playlist_shuffle"
        const val DEFAULT_MA_PLAYER_NAME = "Riko Show"
        const val MAX_MA_PLAYER_NAME = 40
        const val MA_CODEC_FLAC = "flac"
        const val MA_CODEC_OPUS = "opus"
        const val KEY_DASHBOARD_PAGES = "dashboard_pages"
        const val KEY_DASHBOARD_TILES = "dashboard_tile_pages"
        const val KEY_DASHBOARD_REFRESH = "dashboard_refresh_seconds"
        const val KEY_WAKE_THRESHOLD = "wake_word_threshold"
        const val KEY_WAKE_SENSITIVITY = "wake_word_sensitivity"
        const val KEY_WAKE_SAVE_CLIPS = "wake_save_clips"
        const val KEY_SCREEN_ORIENT = "screen_orientation"

        const val DEFAULT_DASHBOARD_PAGES = 2
        const val MAX_DASHBOARD_PAGES = 3
        const val DEFAULT_DASHBOARD_REFRESH_S = 10
        const val MIN_DASHBOARD_REFRESH_S = 5

        const val DEFAULT_PRESENCE_AWAY_MIN = 5
        const val DEFAULT_PRESENCE_COOLDOWN = 60
        const val DEFAULT_PRESENCE_SENSITIVITY = 0.5f

        const val DEFAULT_DEVICE_NAME = "Echo Show"
        const val DEFAULT_FOLLOW_UP_SECONDS = 12
        const val DEFAULT_AVATAR_WIDTH_PCT = 32
        const val MIN_AVATAR_WIDTH_PCT = 15
        const val MAX_AVATAR_WIDTH_PCT = 50

        // character_config.yaml desktop.always_listen defaults (A2 parity).
        const val DEFAULT_VAD_THRESHOLD = 0.5f
        const val DEFAULT_VAD_SILENCE_MS = 800

        // A7: openWakeWord head threshold (docs/ANDROID.md A7 decisions).
        const val DEFAULT_WAKE_THRESHOLD = 0.5f
        // A7b: sensitivity offset around the hub-shipped per-head threshold.
        const val DEFAULT_WAKE_SENSITIVITY = 0f
        // A7e: wake-clip recording is opt-in (owner decides, local-only).
        const val DEFAULT_WAKE_SAVE_CLIPS = false

        const val MODE_PUSH_TO_TALK = "push_to_talk"
        const val MODE_ALWAYS = "always"
        const val MODE_WAKE_WORD = "wake_word"

        /** Wire value of registration `music_default` = Music Assistant (docs/API.md). */
        const val MUSIC_TIDAL = "tidal"

        const val AVATAR_LEFT = "left"
        const val AVATAR_RIGHT = "right"
        const val AVATAR_OFF = "off"
    }
}
