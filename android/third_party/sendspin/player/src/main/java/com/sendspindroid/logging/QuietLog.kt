package com.sendspindroid.logging

/**
 * RIKO LOCAL CHANGE (third_party/sendspin/README.md): the player's
 * `android.util.Log` calls go through here so DEBUG/VERBOSE lines (every
 * received protocol message, every time-sync burst) stay out of logcat on
 * the kiosk, whose small buffer they would rotate within minutes. INFO and
 * above pass through unchanged. Flip [debug] (debugger/tests) to see them.
 */
object QuietLog {
    @Volatile
    @JvmField
    var debug: Boolean = false

    fun v(tag: String, msg: String): Int = if (debug) android.util.Log.v(tag, msg) else 0
    fun v(tag: String, msg: String, tr: Throwable): Int = if (debug) android.util.Log.v(tag, msg, tr) else 0
    fun d(tag: String, msg: String): Int = if (debug) android.util.Log.d(tag, msg) else 0
    fun d(tag: String, msg: String, tr: Throwable): Int = if (debug) android.util.Log.d(tag, msg, tr) else 0
    fun i(tag: String, msg: String): Int = android.util.Log.i(tag, msg)
    fun i(tag: String, msg: String, tr: Throwable): Int = android.util.Log.i(tag, msg, tr)
    fun w(tag: String, msg: String): Int = android.util.Log.w(tag, msg)
    fun w(tag: String, msg: String, tr: Throwable?): Int = android.util.Log.w(tag, msg, tr)
    fun w(tag: String, tr: Throwable): Int = android.util.Log.w(tag, tr)
    fun e(tag: String, msg: String): Int = android.util.Log.e(tag, msg)
    fun e(tag: String, msg: String, tr: Throwable?): Int = android.util.Log.e(tag, msg, tr)
}
