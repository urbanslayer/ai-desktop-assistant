package com.sendspindroid.shared.log

// RIKO LOCAL CHANGE (third_party/sendspin/README.md): DEBUG/VERBOSE are
// dropped unless [debug] is set, so per-message protocol and clock-sync lines
// never flood the kiosk's logcat. INFO and above are unchanged.
actual object Log {
    @Volatile
    @JvmField
    var debug: Boolean = false

    actual fun v(tag: String, msg: String): Int = if (debug) android.util.Log.v(tag, msg) else 0
    actual fun d(tag: String, msg: String): Int = if (debug) android.util.Log.d(tag, msg) else 0
    actual fun i(tag: String, msg: String): Int = android.util.Log.i(tag, msg)
    actual fun w(tag: String, msg: String): Int = android.util.Log.w(tag, msg)
    actual fun w(tag: String, msg: String, tr: Throwable): Int = android.util.Log.w(tag, msg, tr)
    actual fun e(tag: String, msg: String): Int = android.util.Log.e(tag, msg)
    actual fun e(tag: String, msg: String, tr: Throwable): Int = android.util.Log.e(tag, msg, tr)
}
