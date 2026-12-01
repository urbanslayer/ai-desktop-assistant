package dev.riko.companion.kiosk

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.provider.Settings
import dev.riko.companion.KioskActivity
import dev.riko.companion.Riko
import dev.riko.companion.core.Diag
import dev.riko.companion.media.MediaWatch

/**
 * MEM1 (owner incident: after the low-memory kill the Show showed TIDAL's
 * portrait phone UI instead of Riko): try to bring the kiosk back to the
 * front. Measured on this ROM (LineageOS 18.1 / API 30, G0911B0592620T24):
 *
 *  - the system rebinds MediaWatch ~20 s after the kill and RESTARTS the
 *    process (`am_proc_start ... for service MediaWatch`) — the restart is
 *    free; a plain startActivity from it is NOT: `Background activity
 *    start [callingUidProcState: BOUND_FOREGROUND_SERVICE;
 *    isBgStartWhitelisted: false]` and the start is dropped;
 *  - a manifest USER_PRESENT receiver is never delivered while the app is
 *    in the background (`BroadcastQueue: Background execution not allowed`)
 *    — so the unlock receiver is registered at RUNTIME inside MediaWatch
 *    (runtime receivers are exempt from the implicit-broadcast ban);
 *  - what remains without "Display over other apps": starting the HOME
 *    intent. Riko IS the default HOME app on the Show, and resuming the
 *    home task is what pressing the HOME button does — allowed. When Riko
 *    is NOT the resolved default home (phone use), the direct
 *    KioskActivity start is used instead, and the timer-driven attempt —
 *    the one with no other exemption — is gated on
 *    [Settings.canDrawOverlays]. The owner chose NOT to grant the overlay;
 *    Settings > Kiosk shows its status and opens the system screen.
 */
object KioskRecovery {

    /** True when the default HOME app resolves to Riko's own kiosk. */
    fun isDefaultHome(context: Context): Boolean {
        val who = runCatching {
            context.packageManager.resolveActivity(homeIntent(), PackageManager.MATCH_DEFAULT_ONLY)
                ?.activityInfo
        }.getOrNull()
        return who?.packageName == context.packageName && who?.name == KioskActivity::class.java.name
    }

    private fun homeIntent(): Intent =
        Intent(Intent.ACTION_MAIN)
            .addCategory(Intent.CATEGORY_HOME)
            // from an application/service context NEW_TASK is mandatory —
            // and it is exactly what the HOME button does: resume the home
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)

    /**
     * Attempt to raise the kiosk. [needsExemption] = the caller has no other
     * background-start exemption (periodic timer): then the DIRECT start
     * requires the overlay permission — unless Riko is the default HOME, in
     * which case the home-intent resume is the exemption. Triggers that ARE
     * exempt (listener reconnect, runtime USER_PRESENT receiver) attempt
     * regardless; a blocked start is silently dropped by the system, the
     * diag line plus `Background activity start` in logcat tell who won.
     */
    fun bringToFront(context: Context, reason: String, needsExemption: Boolean): Boolean {
        if (KioskActivity.resumedTop) return false
        val overlay = runCatching { Settings.canDrawOverlays(context) }.getOrDefault(false)
        val viaHome = isDefaultHome(context)
        if (needsExemption && !overlay && !viaHome) {
            Diag.event(
                "mem",
                "kiosk recovery skipped ($reason): blocked without 'Display over other apps'",
            )
            return false
        }
        Diag.event(
            "mem",
            "kiosk recovery: bring-to-front ($reason, home=$viaHome, overlay=$overlay)",
        )
        return runCatching {
            val intent = if (viaHome) {
                homeIntent()
            } else {
                Intent(context, KioskActivity::class.java)
                    .addFlags(
                        Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_REORDER_TO_FRONT,
                    )
            }
            context.startActivity(intent)
            true
        }.getOrElse {
            Diag.event("mem", "kiosk recovery failed ($reason): ${it.javaClass.simpleName}")
            false
        }
    }
}

/**
 * MEM1: runtime receiver for ACTION_USER_PRESENT (registered by MediaWatch
 * while its process lives — runtime receivers are not subject to the
 * implicit-broadcast ban that kills the manifest variant on this ROM). When
 * the owner wakes the Show and the screen belongs to something else with
 * nothing playing, Riko tries to take it back.
 */
class KioskPresentReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_USER_PRESENT) return
        if (KioskActivity.resumedTop) return
        if (!Riko.settings.kioskRecoveryOn) return
        // never yank a screen that carries live playback
        if (MediaWatch.isPlayingNow(context)) return
        KioskRecovery.bringToFront(context, "user-present", needsExemption = false)
    }
}
