package dev.riko.companion.debug

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import android.widget.Toast
import dev.riko.companion.KioskActivity

/**
 * DIM1 (debug builds only): set a SHORT screen-dim timeout (seconds, default
 * 20) IN MEMORY ONLY so the dim/wake cycle can be proven on the device
 * without waiting 10 minutes:
 *
 *   adb shell am broadcast -n dev.riko.companion/dev.riko.companion.debug.DebugDimReceiver \
 *     -el after_seconds 20
 *
 * The value never reaches AppSettings (the owner's stored Settings > Kiosk
 * dim rows stay untouched); the next onStart or a dim Settings edit restores
 * the persisted values. Same DUMP lock as the other debug receivers, so
 * only adb shell / the system may broadcast into it.
 */
class DebugDimReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val seconds = intent.getLongExtra("after_seconds", 20L).coerceIn(1L, 3600L)
        val act = KioskActivity.live
        if (act == null) {
            Log.w("Riko.debug", "dim timeout inject dropped: no live KioskActivity")
            Toast.makeText(context, "Riko kiosk not running", Toast.LENGTH_SHORT).show()
            return
        }
        Log.i("Riko.debug", "dim timeout set to ${seconds}s (memory only)")
        act.debugSetDimTimeout(seconds)
    }
}
