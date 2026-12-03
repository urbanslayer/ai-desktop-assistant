package dev.riko.companion.debug

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import dev.riko.companion.pages.dashboard.StripDebug

/**
 * DB1 (debug builds only): force the dashboard info strip's content so its
 * cost can be measured on the Show (fps / PSS / CPU) while the deployed hub
 * has no headlines/lyrics routes yet:
 *
 *   adb shell am broadcast -n dev.riko.companion/dev.riko.companion.debug.DebugStripReceiver -e mode headlines
 *   ... -e mode empty    (lane empty, no chips: the "off" baseline)
 *   ... -e mode real     (back to the hub's data)
 *
 * Same lock as DebugWakeReceiver: android:permission=DUMP, so only adb
 * shell / the system can reach it. It only changes what the strip shows.
 */
class DebugStripReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val mode = when (intent.getStringExtra("mode")) {
            StripDebug.EMPTY -> StripDebug.EMPTY
            StripDebug.HEADLINES -> StripDebug.HEADLINES
            else -> null
        }
        StripDebug.force = mode
        Log.i("Riko.debug", "strip inject mode=${mode ?: "real"}")
    }
}
