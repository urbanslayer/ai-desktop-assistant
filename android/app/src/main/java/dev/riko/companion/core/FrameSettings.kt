package dev.riko.companion.core

/**
 * A4 photo-frame settings (port of the owner's PhotoFrame Prefs.kt, same
 * semantics, `frame_` key prefix). Plain values live in `riko_prefs` like
 * every other setting; the two source PASSWORDS (Nextcloud share password,
 * SMB password) go to [SecureStore] — never here, never logged.
 */
class FrameSettings(private val store: KeyValueStore) {

    /** none | local | nextcloud | smb (default none: no folder picked yet). */
    var sourceType: String
        get() = store.getString(KEY_SOURCE, SOURCE_NONE)
        set(v) = store.putString(
            KEY_SOURCE,
            if (v in setOf(SOURCE_LOCAL, SOURCE_NEXTCLOUD, SOURCE_SMB)) v else SOURCE_NONE,
        )

    /** Persisted ACTION_OPEN_DOCUMENT_TREE URI (the picked photo folder). */
    var localTreeUri: String
        get() = store.getString(KEY_LOCAL_TREE, "")
        set(v) = store.putString(KEY_LOCAL_TREE, v)

    /** Nextcloud public-share link (…/s/<token>). */
    var ncUrl: String
        get() = store.getString(KEY_NC_URL, "")
        set(v) = store.putString(KEY_NC_URL, v.trim().trimEnd('/'))

    var smbHost: String
        get() = store.getString(KEY_SMB_HOST, "")
        set(v) = store.putString(KEY_SMB_HOST, v.trim().removePrefix("smb://").replace('\\', '/').trim('/'))
    var smbShare: String
        get() = store.getString(KEY_SMB_SHARE, "")
        set(v) = store.putString(KEY_SMB_SHARE, v.trim('/'))
    var smbPath: String
        get() = store.getString(KEY_SMB_PATH, "")
        set(v) = store.putString(KEY_SMB_PATH, v.trim('/'))
    var smbUser: String
        get() = store.getString(KEY_SMB_USER, "")
        set(v) = store.putString(KEY_SMB_USER, v.trim())
    var smbDomain: String
        get() = store.getString(KEY_SMB_DOMAIN, "")
        set(v) = store.putString(KEY_SMB_DOMAIN, v.trim())

    /** Seconds between photos (PhotoFrame floor: 3). */
    var intervalSeconds: Int
        get() = store.getInt(KEY_INTERVAL, DEFAULT_INTERVAL_SECONDS)
        set(v) = store.putInt(KEY_INTERVAL, v.coerceIn(MIN_INTERVAL_SECONDS, 86_400))

    var shuffle: Boolean
        get() = store.getBoolean(KEY_SHUFFLE, true)
        set(v) = store.putBoolean(KEY_SHUFFLE, v)

    /** Fit-to-screen (letterbox) — PhotoFrame's scale_fit. */
    var fit: Boolean
        get() = store.getBoolean(KEY_FIT, true)
        set(v) = store.putBoolean(KEY_FIT, v)

    /** Only letterbox photos whose orientation differs from the screen. */
    var fitMismatchedOnly: Boolean
        get() = store.getBoolean(KEY_FIT_MISMATCHED_ONLY, false)
        set(v) = store.putBoolean(KEY_FIT_MISMATCHED_ONLY, v)

    /** Minutes between source re-scans (PhotoFrame's refresh_minutes). */
    var refreshMinutes: Int
        get() = store.getInt(KEY_REFRESH, DEFAULT_REFRESH_MINUTES)
        set(v) = store.putInt(KEY_REFRESH, v.coerceIn(1, 24 * 60))

    // ── Night blanking (PhotoFrame's sleep_*) ───────────────────
    var nightEnabled: Boolean
        get() = store.getBoolean(KEY_NIGHT_ENABLED, false)
        set(v) = store.putBoolean(KEY_NIGHT_ENABLED, v)
    var nightStartHour: Int
        get() = store.getInt(KEY_NIGHT_START, DEFAULT_NIGHT_START)
        set(v) = store.putInt(KEY_NIGHT_START, v.coerceIn(0, 23))
    var nightEndHour: Int
        get() = store.getInt(KEY_NIGHT_END, DEFAULT_NIGHT_END)
        set(v) = store.putInt(KEY_NIGHT_END, v.coerceIn(0, 23))

    companion object {
        const val KEY_SOURCE = "frame_source"
        const val KEY_LOCAL_TREE = "frame_local_tree_uri"
        const val KEY_NC_URL = "frame_nc_share_url"
        const val KEY_SMB_HOST = "frame_smb_host"
        const val KEY_SMB_SHARE = "frame_smb_share"
        const val KEY_SMB_PATH = "frame_smb_path"
        const val KEY_SMB_USER = "frame_smb_user"
        const val KEY_SMB_DOMAIN = "frame_smb_domain"
        const val KEY_INTERVAL = "frame_interval_seconds"
        const val KEY_SHUFFLE = "frame_shuffle"
        const val KEY_FIT = "frame_scale_fit"
        const val KEY_FIT_MISMATCHED_ONLY = "frame_scale_fit_mismatched_only"
        const val KEY_REFRESH = "frame_refresh_minutes"
        const val KEY_NIGHT_ENABLED = "frame_night_enabled"
        const val KEY_NIGHT_START = "frame_night_start_hour"
        const val KEY_NIGHT_END = "frame_night_end_hour"

        // Passwords live in SecureStore (riko_secure, Keystore-encrypted):
        // KEY_FRAME_NC_PASS / KEY_FRAME_SMB_PASS — never in these plain prefs.

        const val SOURCE_NONE = "none"
        const val SOURCE_LOCAL = "local"
        const val SOURCE_NEXTCLOUD = "nextcloud"
        const val SOURCE_SMB = "smb"

        const val DEFAULT_INTERVAL_SECONDS = 30
        const val MIN_INTERVAL_SECONDS = 3
        const val DEFAULT_REFRESH_MINUTES = 120
        const val DEFAULT_NIGHT_START = 23
        const val DEFAULT_NIGHT_END = 7

        /** PhotoFrame offline-cache budget for remote sources (docs/ANDROID.md). */
        const val CACHE_MAX_BYTES = 512L * 1024 * 1024
    }
}
