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
 * switch, reject → log line only) — while PSS is sampled with
 * `dumpsys meminfo dev.riko.companion`. Nothing here ships in release.
 *
 * MEM1 SECURITY (owner: the debug build is the Show's daily app): any app
 * used to be able to broadcast DEBUG_WAKE and drive her (a fake transcript
 * reached Home Assistant control). Three layers now:
 *  1. the manifest pins android:permission=DUMP on the receiver — only
 *     adb shell / the system may broadcast into it (still exported, so
 *     `adb shell am broadcast` works);
 *  2. this class drops any `transcript` extra unless `allow_turn=true` is
 *     also set, so a stray broadcast can at most fire the wake head;
 *  3. even an allow_turn transcript only runs the A7g verdict path —
 *     KioskSession.debugWakeVerdict stops before HubClient chat
 *     (`[debug] injected verdict=..., chat skipped`), never a real turn.
 */
class DebugWakeReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val persona = intent.getStringExtra("persona")?.ifBlank { null } ?: "debug"
        val transcript = intent.getStringExtra("transcript")
        if (transcript != null && !intent.getBooleanExtra("allow_turn", false)) {
            Log.w(
                "Riko.debug",
                "wake inject transcript dropped: add --ez allow_turn true to run the verdict",
            )
            return
        }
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
