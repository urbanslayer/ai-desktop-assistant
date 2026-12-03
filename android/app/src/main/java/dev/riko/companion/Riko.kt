package dev.riko.companion

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import dev.riko.companion.audio.MediaFocus
import dev.riko.companion.audio.VoicePlayer
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.FrameSettings
import dev.riko.companion.core.PrefsStore
import dev.riko.companion.core.SecureStore
import dev.riko.companion.listen.ListenController

/**
 * Process-wide singletons. The secure prefs build lazily (first touch can
 * cost ~100 ms on the Keystore).
 */
object Riko {
    lateinit var settings: AppSettings
        private set

    /** Pure-JVM tests (no Robolectric app) read PageRegistry.pages without init. */
    val isReady: Boolean
        get() = ::settings.isInitialized

    /** A4 photo-frame prefs (frame_* keys in the same plain store). */
    val frame: FrameSettings by lazy { FrameSettings(plainStore) }

    val secure: SecureStore by lazy {
        val ctx = appContext
        SecureStore(PrefsStore(securePrefs(ctx)))
    }

    val player: VoicePlayer by lazy {
        // A6: her clips duck whatever media app plays on the Show.
        VoicePlayer(appContext, MediaFocus(appContext))
    }

    /**
     * MA2: the in-process Music Assistant (Sendspin) player. Process-wide so
     * an activity re-create or Settings on top doesn't cut the music.
     */
    val sendspin: dev.riko.companion.music.SendspinPlayer by lazy {
        dev.riko.companion.music.SendspinPlayer(appContext, {
            dev.riko.companion.music.RikoSendspinHost(
                settings, secure, BuildConfig.VERSION_NAME,
                delayStore = plainStore,
            )
        })
    }

    /**
     * Test seam: Robolectric launches the real KioskActivity many times per
     * run; there the player (a Ktor listener socket + NSD) must not start.
     * Player behaviour has its own tests that build a SendspinPlayer directly.
     */
    @Volatile
    var musicPlayerAllowed: Boolean = android.os.Build.FINGERPRINT != "robolectric"

    /** Start/stop/restart the MA player from Settings > Music. Main thread. */
    fun applyMusicPlayer() {
        if (!isReady || !musicPlayerAllowed) return
        val s = settings
        runCatching {
            sendspin.apply(
                s.maPlayerOn,
                dev.riko.companion.music.SendspinPlayer.Config(s.maPlayerName, s.maServerUrl, s.maCodec),
            )
        }.onFailure {
            android.util.Log.e("Riko.music", "player start failed: ${it.javaClass.simpleName}: ${it.message}")
        }
    }

    fun stopMusicPlayer() {
        if (!isReady || !musicPlayerAllowed) return
        runCatching { sendspin.stop() }
    }

    private lateinit var appContext: Context
    private lateinit var plainStore: dev.riko.companion.core.KeyValueStore

    fun init(context: Context) {
        appContext = context.applicationContext
        plainStore = PrefsStore(appContext.getSharedPreferences("riko_prefs", Context.MODE_PRIVATE))
        settings = AppSettings(plainStore)
        settings.migrateMusicDefault()   // MA6b: the Spotify choice is gone
        // A7d: rolling listen-pipeline event log (files/diag/riko-events.log)
        dev.riko.companion.core.Diag.log =
            dev.riko.companion.core.DiagLog(java.io.File(appContext.filesDir, "diag"))
    }

    private fun securePrefs(context: Context) = try {
        // security-crypto 1.0.0 API: MasterKeys returns a Keystore ALIAS and
        // create() takes (fileName, alias, context, keyScheme, valueScheme).
        val alias = androidx.security.crypto.MasterKeys.getOrCreate(
            androidx.security.crypto.MasterKeys.AES256_GCM_SPEC,
        )
        androidx.security.crypto.EncryptedSharedPreferences.create(
            SecureStore.PREFS_NAME, alias, context,
            androidx.security.crypto.EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            androidx.security.crypto.EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    } catch (e: Exception) {
        // A broken Keystore must not brick the kiosk: fall back to plain
        // storage (still app-private) and keep running.
        context.getSharedPreferences(SecureStore.PREFS_NAME + "_plain", Context.MODE_PRIVATE)
    }
}

/** Once-per-process flags (docs/ANDROID.md greeting rule). */
object ProcessOnce {
    @Volatile
    var greeted = false
}

/** Callbacks the mic controller fires into (A2 reuses this seam). */
typealias ClipSink = (pcm16: ByteArray, source: String) -> Unit

fun ListenController.Callback(sink: ClipSink, onError: (String) -> Unit): ListenController.Callback =
    object : ListenController.Callback {
        override fun onClip(pcm16: ByteArray, source: String) = sink(pcm16, source)
        override fun onMicError(message: String) = onError(message)
    }
