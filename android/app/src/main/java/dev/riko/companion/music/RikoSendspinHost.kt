package dev.riko.companion.music

import android.util.Log
import com.sendspindroid.sendspin.SendSpinHost
import com.sendspindroid.sendspin.crypto.Base64Url
import com.sendspindroid.sendspin.crypto.ClientIdentity
import com.sendspindroid.sendspin.crypto.InMemoryTrustStore
import com.sendspindroid.sendspin.crypto.PairingConfig
import com.sendspindroid.sendspin.crypto.PairingConfigStore
import com.sendspindroid.sendspin.crypto.Psk
import com.sendspindroid.sendspin.crypto.PskId
import com.sendspindroid.sendspin.crypto.PskRecordCodec
import com.sendspindroid.sendspin.crypto.TrustStore
import com.sendspindroid.sendspin.crypto.secureRandomBytes
import com.sendspindroid.sendspin.pairing.PairingOutcome
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.KeyValueStore
import dev.riko.companion.core.SecureStore

/**
 * What the vendored Sendspin client needs from Riko (MA2,
 * docs/MUSIC_ASSISTANT.md): settings from [AppSettings], secrets from the
 * Keystore-backed [SecureStore]. Nothing here is ever logged except the
 * public `client_id`.
 *
 * Acceptance by Music Assistant (verified against MA 2.10.15's sendspin
 * provider): the client advertises `unpaired_access.enabled = true` in
 * `client/hello`, and MA's `_auto_trust_guest_access` approves such a
 * playback-only device with no owner step. No pairing record is needed;
 * the trust store stays empty unless a server pairs later.
 */
class RikoSendspinHost(
    private val settings: AppSettings,
    private val secure: SecureStore,
    override val softwareVersion: String,
    /** Codec chosen for this player run (Settings > Music, flac|opus). */
    private val codec: () -> String = { settings.maCodec },
    /** Server-set output delay; per process (an external amp delay, rare). */
    private val delayStore: KeyValueStore? = null,
) : SendSpinHost {

    /** 1 GB device: 16-bit PCM cap and a ~10 s decoded queue. */
    override val lowMemoryMode: Boolean get() = true

    override val highPowerMode: Boolean get() = false

    override val serverColors: Boolean get() = false

    /**
     * MA2c: the dashboard tile shows the album cover, so claim `artwork@v1`
     * even in low-memory mode (upstream drops it there), at the tile's size
     * ([InAppNowPlaying.ART_MAX_PX], ~10 KB JPEG instead of 500 px), and
     * skip the artist-image channel the tile never shows.
     */
    override val artworkRole: Boolean get() = true

    override val artworkSizePx: Int get() = InAppNowPlaying.ART_MAX_PX

    override val artistArtwork: Boolean get() = false

    override fun preferredCodec(): String = codec()

    override fun outputDelayMs(): Int = delayStore?.getInt(KEY_DELAY, 0) ?: memDelay

    override fun setOutputDelayMs(delayMs: Int) {
        memDelay = delayMs
        delayStore?.putInt(KEY_DELAY, delayMs)
    }

    @Volatile
    private var memDelay = 0

    @Volatile
    private var identity: ClientIdentity? = null

    /**
     * The long-term key pair; its public half is the MA player id, so it is
     * minted once and kept. An unreadable stored key is replaced (logged):
     * on a kiosk with no pairing UI a new MA player is better than none.
     */
    override fun clientIdentity(): ClientIdentity {
        identity?.let { return it }
        synchronized(this) {
            identity?.let { return it }
            val stored = secure.sendspinIdentity
            val restored = if (stored.isNotEmpty()) ClientIdentity.fromStoredKey(stored) else null
            val id = restored ?: ClientIdentity.generate().also {
                if (stored.isNotEmpty()) Log.w(TAG, "stored Sendspin identity unreadable; minted a new one")
                secure.sendspinIdentity = ClientIdentity.encodeForStorage(it)
                Log.i(TAG, "Sendspin identity ${it.clientId}")
            }
            identity = id
            return id
        }
    }

    private val pairing = object : PairingConfigStore {
        @Volatile
        private var cached: ByteArray? = null

        override fun load(): PairingConfig {
            val psk = cached ?: synchronized(this) {
                cached ?: loadOrMint().also { cached = it }
            }
            return PairingConfig(
                pairingPsk = psk,
                // guest access: what lets MA approve the player unattended
                unpairedAccessEnabled = true,
                dynamicPairingCodeEnabled = false,
            )
        }

        private fun loadOrMint(): ByteArray {
            Base64Url.decodeOrNull(secure.sendspinPairingPsk)
                ?.takeIf { it.size == Psk.PSK_SIZE }
                ?.let { return it }
            val fresh = secureRandomBytes(Psk.PSK_SIZE)
            secure.sendspinPairingPsk = Base64Url.encode(fresh)
            return fresh
        }

        // Unpaired access is fixed ON for the kiosk (no pairing UI here).
        override fun setUnpairedAccess(enabled: Boolean): Boolean = false

        override fun rotatePairingPsk(
            newPsk: ByteArray,
            claimedPskIds: Set<String>,
        ): PairingConfigStore.RotateResult {
            if (newPsk.size != Psk.PSK_SIZE) return PairingConfigStore.RotateResult.Invalid
            if (PskId.derive(newPsk) in claimedPskIds) return PairingConfigStore.RotateResult.AlreadyExists
            synchronized(this) {
                secure.sendspinPairingPsk = Base64Url.encode(newPsk)
                cached = newPsk.copyOf()
            }
            return PairingConfigStore.RotateResult.Ok
        }
    }

    override fun pairingConfigStore(): PairingConfigStore = pairing

    private val trust: TrustStore by lazy {
        val initial = runCatching {
            secure.sendspinTrust.takeIf { it.isNotEmpty() }?.let { PskRecordCodec.decode(it) }
        }.getOrNull().orEmpty()
        object : InMemoryTrustStore(initial, pairing.load().pairingPskId) {
            override fun onChanged(): Boolean {
                secure.sendspinTrust = PskRecordCodec.encode(listRecords())
                return true
            }
        }
    }

    override fun trustStore(): TrustStore = trust

    @Volatile
    private var codeFailures = 0

    override fun pairingCodeFailures(): Int = codeFailures

    override fun setPairingCodeFailures(value: Int) {
        codeFailures = value
    }

    override fun rememberServerName(serverId: String, name: String) {}

    override fun forgetServerName(serverId: String) {}

    override fun onPairingOutcome(outcome: PairingOutcome) {
        Log.i(TAG, "pairing outcome: ${outcome.javaClass.simpleName}")
    }

    private companion object {
        const val TAG = "Riko.music"
        const val KEY_DELAY = "ma_output_delay_ms"
    }
}
