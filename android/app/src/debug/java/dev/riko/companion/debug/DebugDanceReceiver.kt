package dev.riko.companion.debug

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import dev.riko.companion.KioskActivity

/**
 * MA6b (debug builds only): force the avatar's dance on/off so its cost can
 * be measured on the Show (fps / PSS / CPU) without starting music:
 *
 *   adb shell am broadcast -n dev.riko.companion/dev.riko.companion.debug.DebugDanceReceiver --ez on true
 *   ... --ez on false   (or -e on real = back to the real player verdict)
 *
 * Same lock as DebugWakeReceiver: android:permission=DUMP, so only adb
 * shell / the system can reach it. It only changes the page's groove.
 */
class DebugDanceReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val raw = intent.extras?.get("on")
        val on: Boolean? = when (raw) {
            is Boolean -> raw
            is String -> raw.toBooleanStrictOrNull()
            else -> null
        }
        val act = KioskActivity.live
        if (act == null) {
            Log.w("Riko.debug", "dance inject dropped: no live KioskActivity")
            return
        }
        Log.i("Riko.debug", "dance inject on=${on ?: "real"}")
        act.debugForceDance(on)
    }
}
