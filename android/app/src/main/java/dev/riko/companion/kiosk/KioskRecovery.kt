package dev.riko.companion.kiosk

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Settings
import dev.riko.companion.KioskActivity
import dev.riko.companion.Riko
import dev.riko.companion.core.Diag
import dev.riko.companion.media.MediaWatch

/**
 * MEM1 (owner incident: after the low-memory kill the Show showed TIDAL's
 * portrait phone UI instead of Riko): try to bring the kiosk back to the
 * front. On this ROM (LineageOS 18.1, API 30) a background app may start
 * activities only through a background-activity-start exemption — a system
 * rebinding of the NotificationListenerService (MediaWatch) or a system
 * broadcast (USER_PRESENT) are the exemption candidates on stock rules; an
 * app holding "Display over other apps" (SYSTEM_ALERT_WINDOW) is exempt in
 * general. The owner decided NOT to grant the overlay: the code therefore
 * reports through [Settings.canDrawOverlays] which path applies, and the
 * periodic (timer-driven) attempt — the one without any other exemption — is
 * gated on it. The Settings > Kiosk row explains it and opens the system
 * screen for the owner.
 */
object KioskRecovery {

    /**
     * Attempt to raise KioskActivity. [needsExemption] = the caller has no
     * other background-start exemption (periodic timer): then the attempt
     * requires the overlay permission. Triggers that ARE exempt (listener
     * reconnect from the system, USER_PRESENT broadcast) pass false and
     * attempt regardless — the system silently drops a blocked start, the
     * diag line plus `am_activity_start` in logcat tell who won.
     */
    fun bringToFront(context: Context, reason: String, needsExemption: Boolean): Boolean {
        if (KioskActivity.resumedTop) return false
        val overlay = runCatching { Settings.canDrawOverlays(context) }.getOrDefault(false)
        if (needsExemption && !overlay) {
            Diag.event(
                "mem",
                "kiosk recovery skipped ($reason): blocked without 'Display over other apps'",
            )
            return false
        }
        Diag.event("mem", "kiosk recovery: bring-to-front ($reason, overlay=$overlay)")
        return runCatching {
            context.startActivity(
                Intent(context, KioskActivity::class.java)
                    .addFlags(
                        Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_REORDER_TO_FRONT,
                    ),
            )
            true
        }.getOrElse {
            Diag.event("mem", "kiosk recovery failed ($reason): ${it.javaClass.simpleName}")
            false
        }
    }
}

/**
 * MEM1: ACTION_USER_PRESENT is exempt from the background-broadcast ban and
 * still reaches a manifest receiver after a process kill (the system starts
 * the process for it). When the owner wakes the Show and the screen belongs
 * to something else with nothing playing, Riko tries to take it back.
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
