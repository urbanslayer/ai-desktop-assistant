package dev.riko.companion.music

import android.app.ActivityManager
import android.content.ComponentCallbacks2
import android.content.Context
import android.content.res.Configuration
import dev.riko.companion.Riko
import dev.riko.companion.core.Diag
import dev.riko.companion.media.MediaWatch

/**
 * MEM1 process glue for the two memory rules (pure logic in
 * [IdlePlayerReaper] / [dev.riko.companion.kiosk.KioskReclaimPolicy]):
 *
 *  - idle players: MediaWatch's 15 s watchdog feeds [observe]/[evaluate];
 *    on memory trim (RikoApp.onTrimMemory RUNNING_LOW/CRITICAL) [onTrim]
 *    sweeps immediately, no 10-minute wait;
 *  - the reclaim policy only tracks session freshness here — the actual
 *    bring-Riko-back attempt lives in MediaWatch's tick.
 *
 * The kill uses `ActivityManager.killBackgroundProcesses` (normal permission,
 * declared at install time — no runtime grant).
 */
object MemWatch {

    val reaper = IdlePlayerReaper()
    val reclaim = dev.riko.companion.kiosk.KioskReclaimPolicy()

    private var lastHandoffSeen = 0L

    /** Feed the observed media-session table (pkg → playing). */
    fun observe(states: Map<String, Boolean>) {
        reaper.observe(states)
    }

    /** Feed the same table to the reclaim policy; picks up fresh hand-offs. */
    fun noteSessions(states: Map<String, Boolean>) {
        val h = TidalHandoff.lastHandoffAtMs
        if (h > lastHandoffSeen) {
            lastHandoffSeen = h
            reclaim.noteHandoff()
        }
        reclaim.onSessions(states)
    }

    fun reclaimDue(rikoInFront: Boolean): Boolean = reclaim.decide(rikoInFront)

    /**
     * Run the reaper and kill the winners. [force] = memory trim (ignores
     * the wait and the in-front rule; a PLAYING player is still spared by
     * the fresh per-package check). Returns the killed packages.
     */
    fun evaluate(context: Context, rikoInFront: Boolean, force: Boolean): List<String> {
        if (!Riko.settings.musicCloseIdle) return emptyList()
        val killed = reaper.reap(
            rikoInFront = rikoInFront,
            force = force,
            isPlayingNow = { pkg -> MediaWatch.isPlayingNow(context, pkg) },
        )
        if (killed.isEmpty()) return killed
        val am = context.getSystemService(Context.ACTIVITY_SERVICE) as? ActivityManager
            ?: return killed
        for (pkg in killed) {
            val ok = runCatching { am.killBackgroundProcesses(pkg) }.isSuccess
            Diag.event("mem", "killBackgroundProcesses($pkg) ok=$ok")
        }
        return killed
    }

    /** RikoApp.onTrimMemory: immediate sweep under memory pressure. */
    fun onTrim(context: Context, level: Int) {
        if (level != ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW &&
            level != ComponentCallbacks2.TRIM_MEMORY_RUNNING_CRITICAL
        ) return
        // fresh observations first, then the forced sweep
        observe(MediaWatch.sessionStates(context))
        evaluate(context, rikoInFront = true, force = true)
    }
}
