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
 * DB2: `-e progress 30/214` shows a FAKE playing song on the now-playing
 * tile's progress bar only (30 s of 214 s, ticking), `-e progress off`
 * removes it — so the bar can be checked on the Show without touching the
 * owner's music. Nothing is played, paused or transferred.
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
        intent.getStringExtra("progress")?.let { arg ->
            val parts = arg.split('/')
            val pos = parts.getOrNull(0)?.toDoubleOrNull()
            val dur = parts.getOrNull(1)?.toDoubleOrNull()
            StripDebug.fakeProgress = if (pos != null && dur != null && dur > 0) {
                dev.riko.companion.pages.dashboard.LyricClock(
                    (pos * 1000).toLong(), android.os.SystemClock.elapsedRealtime(), true, (dur * 1000).toLong(),
                )
            } else {
                null
            }
            Log.i("Riko.debug", "progress inject ${StripDebug.fakeProgress ?: "off"}")
            if (!intent.hasExtra("mode")) return
        }
        StripDebug.force = mode
        Log.i("Riko.debug", "strip inject mode=${mode ?: "real"}")
    }
}
