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

    /** A4: Nextcloud public-share password (photo frame). Never plain prefs. */
    var ncSharePassword: String
        get() = store.getString(KEY_FRAME_NC_PASS, "")
        set(v) {
            store.putString(KEY_FRAME_NC_PASS, v)
            passwordEpoch = passwordEpoch + 1
        }

    /** A4: SMB password (photo frame). Never plain prefs, never logged. */
    var smbPassword: String
        get() = store.getString(KEY_FRAME_SMB_PASS, "")
        set(v) {
            store.putString(KEY_FRAME_SMB_PASS, v)
            passwordEpoch = passwordEpoch + 1
        }

    /**
     * Bumped whenever a source password is saved, so the photo-frame page can
     * notice "the password changed" through a source-rebuild fingerprint
     * without ever reading the secret itself.
     */
    var passwordEpoch: Int
        get() = store.getInt(KEY_PASS_EPOCH, 0)
        internal set(v) = store.putInt(KEY_PASS_EPOCH, v)

    /**
     * MA2 Sendspin secrets (music.RikoSendspinHost): the Curve25519 private
     * key whose public half is the player's `client_id` in Music Assistant
     * (must survive restarts, or MA sees a new player), the per-device
     * Pairing PSK, and the encoded long-term PSK records of paired servers.
     */
    var sendspinIdentity: String
        get() = store.getString(KEY_SENDSPIN_IDENTITY, "")
        set(v) = store.putString(KEY_SENDSPIN_IDENTITY, v)

    var sendspinPairingPsk: String
        get() = store.getString(KEY_SENDSPIN_PAIRING_PSK, "")
        set(v) = store.putString(KEY_SENDSPIN_PAIRING_PSK, v)

    var sendspinTrust: String
        get() = store.getString(KEY_SENDSPIN_TRUST, "")
        set(v) = store.putString(KEY_SENDSPIN_TRUST, v)

    fun hubKeySet(): Boolean = hubKey.isNotEmpty()
    fun asrKeySet(): Boolean = asrKey.isNotEmpty()
    fun ncSharePasswordSet(): Boolean = ncSharePassword.isNotEmpty()
    fun smbPasswordSet(): Boolean = smbPassword.isNotEmpty()

    companion object {
        const val KEY_HUB_KEY = "hub_key"
        const val KEY_ASR_KEY = "asr_key"
        const val KEY_FRAME_NC_PASS = "frame_nc_password"
        const val KEY_FRAME_SMB_PASS = "frame_smb_password"
        const val KEY_PASS_EPOCH = "pass_epoch"
        const val KEY_SENDSPIN_IDENTITY = "sendspin_identity"
        const val KEY_SENDSPIN_PAIRING_PSK = "sendspin_pairing_psk"
        const val KEY_SENDSPIN_TRUST = "sendspin_trust"
        const val PREFS_NAME = "riko_secure"
    }
}
