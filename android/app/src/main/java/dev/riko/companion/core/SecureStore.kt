package dev.riko.companion.core

/**
 * Secrets (hub key, ASR key) in Keystore-backed EncryptedSharedPreferences.
 * Write-only in the UI, never logged, never in the plain prefs file.
 * The KeyValueStore seam keeps this class JVM-testable too.
 */
class SecureStore(private val store: KeyValueStore) {

    var hubKey: String
        get() = store.getString(KEY_HUB_KEY, "")
        set(v) = store.putString(KEY_HUB_KEY, v)

    var asrKey: String
        get() = store.getString(KEY_ASR_KEY, "")
        set(v) = store.putString(KEY_ASR_KEY, v)

    fun hubKeySet(): Boolean = hubKey.isNotEmpty()
    fun asrKeySet(): Boolean = asrKey.isNotEmpty()

    companion object {
        const val KEY_HUB_KEY = "hub_key"
        const val KEY_ASR_KEY = "asr_key"
        const val PREFS_NAME = "riko_secure"
    }
}
