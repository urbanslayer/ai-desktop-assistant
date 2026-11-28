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
    /** Mirrors the desktop's listen.follow_up_seconds. */
    var followUpSeconds: Int
        get() = store.getInt(KEY_FOLLOW_UP, DEFAULT_FOLLOW_UP_SECONDS)
        set(v) = store.putInt(KEY_FOLLOW_UP, v.coerceIn(1, 300))

    // ── Avatar ──────────────────────────────────────────────
    /** left | right | off (docs/ANDROID.md: A3 replaces the pane content only). */
    var avatarSide: String
        get() = store.getString(KEY_AVATAR_SIDE, AVATAR_LEFT)
        set(v) = store.putString(KEY_AVATAR_SIDE, if (v == AVATAR_RIGHT || v == AVATAR_OFF) v else AVATAR_LEFT)
    var avatarWidthPct: Int
        get() = store.getInt(KEY_AVATAR_WIDTH, DEFAULT_AVATAR_WIDTH_PCT)
        set(v) = store.putInt(KEY_AVATAR_WIDTH, v.coerceIn(MIN_AVATAR_WIDTH_PCT, MAX_AVATAR_WIDTH_PCT))

    // ── Kiosk ───────────────────────────────────────────────
    var keepScreenOn: Boolean
        get() = store.getBoolean(KEY_KEEP_SCREEN_ON, true)
        set(v) = store.putBoolean(KEY_KEEP_SCREEN_ON, v)
    var showOverLock: Boolean
        get() = store.getBoolean(KEY_SHOW_OVER_LOCK, true)
        set(v) = store.putBoolean(KEY_SHOW_OVER_LOCK, v)
    /** Salted PBKDF2 hash (see [PinHash]); "" = no PIN. */
    var pinHash: String
        get() = store.getString(KEY_PIN_HASH, "")
        set(v) = store.putString(KEY_PIN_HASH, v)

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
        const val KEY_AVATAR_SIDE = "avatar_side"
        const val KEY_AVATAR_WIDTH = "avatar_width_pct"
        const val KEY_KEEP_SCREEN_ON = "keep_screen_on"
        const val KEY_SHOW_OVER_LOCK = "show_over_lock"
        const val KEY_PIN_HASH = "pin_hash"
        const val KEY_CLIENT_ID = "client_id"
        const val KEY_LAST_CONNECTION = "last_connection"
        const val KEY_AVATAR_STATUS = "avatar_status"

        const val DEFAULT_DEVICE_NAME = "Echo Show"
        const val DEFAULT_FOLLOW_UP_SECONDS = 12
        const val DEFAULT_AVATAR_WIDTH_PCT = 32
        const val MIN_AVATAR_WIDTH_PCT = 15
        const val MAX_AVATAR_WIDTH_PCT = 50

        const val MODE_PUSH_TO_TALK = "push_to_talk"
        const val MODE_ALWAYS = "always"
        const val MODE_WAKE_WORD = "wake_word"

        const val AVATAR_LEFT = "left"
        const val AVATAR_RIGHT = "right"
        const val AVATAR_OFF = "off"
    }
}
