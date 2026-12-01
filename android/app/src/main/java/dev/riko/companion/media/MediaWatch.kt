package dev.riko.companion.media

import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.media.MediaMetadata
import android.media.session.MediaController
import android.media.session.MediaSessionManager
import android.media.session.PlaybackState
import android.os.SystemClock
import android.provider.Settings
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import dev.riko.companion.KioskActivity
import dev.riko.companion.Riko
import dev.riko.companion.kiosk.KioskPresentReceiver
import dev.riko.companion.kiosk.KioskRecovery
import dev.riko.companion.music.MemWatch
import dev.riko.companion.pages.dashboard.LocalMedia
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong

/**
 * A6 layer 2 of docs/ANDROID.md "Music on the Show": whatever plays ON the
 * Show (Spotify app, Tidal app, Bluetooth audio…) through the platform's
 * media sessions. A NotificationListenerService is the only way to reach
 * `MediaSessionManager.getActiveSessions`, so this service is the grant
 * anchor; the dashboard tile reads [snapshot] and drives [transport].
 *
 * The owner grants it once (Settings shows the status row + this command):
 * `adb shell cmd notification allow_listener dev.riko.companion/dev.riko.companion.media.MediaWatch`
 *
 * No per-service SDKs, no controls of our own beyond transport.
 */
class MediaWatch : NotificationListenerService() {

    /** MEM1 watchdog: one scheduled poll for reaper + reclaim while granted. */
    private var watchdog: java.util.concurrent.ScheduledFuture<*>? = null

    /** MEM1: runtime USER_PRESENT receiver (manifest variant is banned in bg). */
    private var unlockReceiver: BroadcastReceiver? = null

    override fun onListenerConnected() {
        refresh(applicationContext, force = true)
        if (unlockReceiver == null) {
            unlockReceiver = KioskPresentReceiver()
            runCatching {
                androidx.core.content.ContextCompat.registerReceiver(
                    applicationContext, unlockReceiver!!,
                    android.content.IntentFilter(Intent.ACTION_USER_PRESENT),
                    androidx.core.content.ContextCompat.RECEIVER_NOT_EXPORTED,
                )
            }
        }
        // MEM1: the system rebinds this service within ~1 min after a
        // low-memory kill and restarts the process for it (measured on the
        // Show: am_proc_start "for service MediaWatch", ~20 s). From that
        // restarted process a DIRECT activity start is dropped
        // (BOUND_FOREGROUND_SERVICE is not an exemption on this ROM) —
        // KioskRecovery therefore resumes the HOME task (Riko is the
        // default HOME app) when nothing is playing.
        if (!KioskActivity.resumedTop &&
            Riko.settings.kioskRecoveryOn &&
            SystemClock.elapsedRealtime() - PROCESS_STARTED_AT < RECONNECT_WINDOW_MS &&
            !isPlayingNow(applicationContext)
        ) {
            KioskRecovery.bringToFront(applicationContext, "listener-reconnect", needsExemption = false)
        }
        watchdog?.cancel(false)
        watchdog = watchThread.scheduleWithFixedDelay(
            { tick(applicationContext) },
            WATCH_TICK_MS, WATCH_TICK_MS, java.util.concurrent.TimeUnit.MILLISECONDS,
        )
    }

    override fun onListenerDisconnected() {
        watchdog?.cancel(false)
        watchdog = null
        unlockReceiver?.let { runCatching { unregisterReceiver(it) } }
        unlockReceiver = null
    }

    /**
     * MEM1 periodic pass (watchdog thread): observe every media session for
     * the idle-player reaper (Settings > Music, default ON) and let the
     * reclaim policy raise the kiosk when a silent player owns the screen.
     */
    private fun tick(ctx: Context) = runCatching {
        val states = sessionStates(ctx)
        MemWatch.observe(states)
        MemWatch.evaluate(ctx, rikoInFront = KioskActivity.resumedTop, force = false)
        if (Riko.settings.kioskRecoveryOn) {
            MemWatch.noteSessions(states)
            if (MemWatch.reclaimDue(KioskActivity.resumedTop)) {
                KioskRecovery.bringToFront(ctx, "idle-player-watchdog", needsExemption = true)
            }
        }
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        scheduledRefresh()
    }

    override fun onNotificationRemoved(sbn: StatusBarNotification?) {
        scheduledRefresh()
    }

    private fun scheduledRefresh() = refresh(applicationContext)

    companion object {

        /** Component strings for the grant command (Settings status row). */
        fun listenerComponent(context: Context): String =
            "${context.packageName}/${MediaWatch::class.java.name}"

        /** True when the owner granted notification access to MediaWatch. */
        fun isGranted(context: Context): Boolean {
            val listeners = Settings.Secure.getString(
                context.contentResolver, "enabled_notification_listeners",
            ) ?: return false
            val mine = listenerComponent(context)
            return listeners.split(":").any { it.trim() == mine } ||
                listeners.split(":").any {
                    it.trim() == "${context.packageName}/${MediaWatch::class.java.simpleName}"
                }
        }

        /** Open the Android notification-access screen (Settings row tap). */
        fun openAccessSettings(context: Context) {
            runCatching {
                context.startActivity(
                    Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                )
            }
        }

        @Volatile
        private var snapshot: LocalMedia? = null

        /** Title/artist/play-state of the local session, null when none. */
        fun snapshot(): LocalMedia? = snapshot

        @Volatile
        private var controller: MediaController? = null

        private val io = Executors.newSingleThreadExecutor {
            Thread(it, "RikoMediaWatch").apply { isDaemon = true }
        }
        private val lastQuery = AtomicLong(0)

        /**
         * Re-read the active sessions (throttled to one binder round-trip per
         * [MIN_QUERY_MS]); safe from any thread, never throws — without the
         * grant getActiveSessions answers SecurityException, which means
         * "no local media layer".
         */
        fun refresh(context: Context, force: Boolean = false): LocalMedia? {
            val now = System.currentTimeMillis()
            if (!force && now - lastQuery.get() < MIN_QUERY_MS) return snapshot
            lastQuery.set(now)
            return try {
                io.execute { query(context) }
                snapshot
            } catch (e: Exception) {
                null
            }
        }

        /** Blocking variant for the dashboard's IO poll. */
        fun refreshNow(context: Context): LocalMedia? {
            lastQuery.set(System.currentTimeMillis())
            return try {
                query(context)
            } catch (e: Exception) {
                snapshot
            }
        }

        private fun query(context: Context): LocalMedia? {
            val mgr = context.getSystemService(Context.MEDIA_SESSION_SERVICE) as? MediaSessionManager
                ?: return null
            val name = ComponentName(context, MediaWatch::class.java)
            val controllers = try {
                mgr.getActiveSessions(name)
            } catch (e: SecurityException) {
                null
            } catch (e: Exception) {
                null
            }
            if (controllers.isNullOrEmpty()) {
                snapshot = null
                closeController()
                return null
            }
            // The active session wins; a playing one beats a merely-connected
            // one (a paused background app must not mask real playback).
            fun state(c: MediaController): Int = c.playbackState?.state ?: PlaybackState.STATE_NONE
            val best = controllers.firstOrNull { state(it) == PlaybackState.STATE_PLAYING }
                ?: controllers.firstOrNull { it.metadata?.description?.title != null }
                ?: controllers.first()
            val meta = best.metadata
            val title = meta?.description?.title?.toString().orEmpty()
            if (title.isEmpty() && meta?.description == null) {
                snapshot = null
                setController(best)
                return null
            }

            val artist = artistOf(meta)
            val playing = state(best) == PlaybackState.STATE_PLAYING
            setController(best)
            val media = LocalMedia(
                title = title,
                artist = artist,
                playing = playing,
                packageName = best.packageName ?: "",
            )
            snapshot = if (title.isNotBlank() || playing) media else null
            return snapshot
        }

        private fun artistOf(meta: MediaMetadata?): String =
            meta?.getString(MediaMetadata.METADATA_KEY_ARTIST).orEmpty()
                .ifBlank { meta?.description?.subtitle?.toString().orEmpty() }

        /** True when a local session is PLAYING right now (fresh query —
         *  T2 verifies TIDAL playback after the hand-off). */
        fun isPlayingNow(context: Context): Boolean =
            refreshNow(context)?.playing == true

        /** Fresh per-package answer for the idle reaper (never kills these). */
        fun isPlayingNow(context: Context, packageName: String): Boolean =
            sessionStates(context)[packageName] == true

        /**
         * MEM1: every media session on the device as pkg → playing, Riko's
         * own package excluded. Empty without the notification-listener grant
         * (SecurityException) or without sessions.
         */
        fun sessionStates(context: Context): Map<String, Boolean> {
            val mgr = context.getSystemService(Context.MEDIA_SESSION_SERVICE) as? MediaSessionManager
                ?: return emptyMap()
            val name = ComponentName(context, MediaWatch::class.java)
            val controllers: List<MediaController> = try {
                mgr.getActiveSessions(name)
            } catch (e: Exception) {
                emptyList()
            }
            val out = LinkedHashMap<String, Boolean>()
            for (c in controllers) {
                val pkg = c.packageName ?: continue
                if (pkg == context.packageName) continue
                val playing = c.playbackState?.state == PlaybackState.STATE_PLAYING
                out[pkg] = (out[pkg] == true) || playing
            }
            return out
        }

        // ── MEM1 watchdog plumbing ─────────────────────────────
        /** Process lifetime anchor: a listener reconnect right after a start
         *  means the SYSTEM restarted this process (e.g. after an lmkd kill). */
        private val PROCESS_STARTED_AT = SystemClock.elapsedRealtime()
        private const val RECONNECT_WINDOW_MS = 5 * 60_000L
        private const val WATCH_TICK_MS = 15_000L

        private val watchThread by lazy {
            Executors.newSingleThreadScheduledExecutor {
                Thread(it, "RikoMemWatch").apply { isDaemon = true }
            }
        }

        /**
         * Start playback on the active session WITHOUT ever pausing it
         * (T2: after the TIDAL hand-off). True when a session answered (or
         * was already playing), false with no session / no grant — the
         * caller falls back to the media-key route ([MediaKeys]).
         */
        fun playIfIdle(): Boolean {
            val c = controller ?: return false
            return try {
                if (c.playbackState?.state == PlaybackState.STATE_PLAYING) true
                else {
                    c.transportControls.play()
                    true
                }
            } catch (e: Exception) {
                false
            }
        }

        /**
         * play_pause | next | prev on the active session (the now-playing
         * tile's buttons when the source is LOCAL). False with no session.
         */
        fun transport(action: String): Boolean {
            val c = controller ?: return false
            return try {
                when (action) {
                    "play_pause" -> {
                        val s = c.playbackState?.state
                        if (s == PlaybackState.STATE_PLAYING) c.transportControls.pause()
                        else c.transportControls.play()
                    }

                    "next" -> c.transportControls.skipToNext()
                    "prev" -> c.transportControls.skipToPrevious()
                    else -> return false
                }
                true
            } catch (e: Exception) {
                false
            }
        }

        private fun setController(c: MediaController) {
            controller = c // framework controllers are cheap handles, nothing to close
        }

        private fun closeController() {
            controller = null
        }

        /** Binder round-trip budget for the 10 s tile poll + listener events. */
        private const val MIN_QUERY_MS = 1_000L
    }
}
