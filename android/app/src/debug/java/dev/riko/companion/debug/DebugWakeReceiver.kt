package dev.riko.companion.debug

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import android.widget.Toast
import dev.riko.companion.KioskActivity

/**
 * MEM1 (debug builds only): inject a synthetic wake fire — with an optional
 * synthetic transcript the A7g verdict runs too (accept → deferred persona
 * switch + hub calls, reject → log line only) — while PSS is sampled with
 * `dumpsys meminfo dev.riko.companion`. Nothing here ships in release.
 */
class DebugWakeReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val persona = intent.getStringExtra("persona")?.ifBlank { null } ?: "debug"
        val transcript = intent.getStringExtra("transcript")
        val act = KioskActivity.live
        if (act == null) {
            Log.w("Riko.debug", "wake inject dropped: no live KioskActivity")
            Toast.makeText(context, "Riko kiosk not running", Toast.LENGTH_SHORT).show()
            return
        }
        Log.i("Riko.debug", "wake inject persona=$persona transcript=${transcript != null}")
        act.debugInjectWake(persona, transcript)
    }
}
