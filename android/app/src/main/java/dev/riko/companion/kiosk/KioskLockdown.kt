package dev.riko.companion.kiosk

import android.app.admin.DevicePolicyManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.Build
import android.provider.Settings
import dev.riko.companion.KioskActivity

/**
 * The optional full lockdown (docs/ANDROID.md "Kiosk / lock screen"), only
 * available when the app is DEVICE OWNER. Everything here is guarded by
 * [isDeviceOwner]; the Settings page falls back to explaining the adb command
 * and offering plain screen pinning.
 */
object KioskLockdown {

    fun adminComponent(context: Context): ComponentName =
        ComponentName(context, KioskAdminReceiver::class.java)

    private fun dpm(context: Context): DevicePolicyManager =
        context.getSystemService(Context.DEVICE_POLICY_SERVICE) as DevicePolicyManager

    fun isDeviceOwner(context: Context): Boolean =
        dpm(context).isDeviceOwnerApp(context.packageName)

    /**
     * Lock the device to Riko: lock-task packages (Riko + Android Settings so
     * the owner can still reach Wi-Fi etc. while PIN-protected inside Riko's
     * own settings), Riko as the persistent HOME choice, keyguard off, status
     * bar off, stay awake while plugged in. Call from an Activity for
     * [startLockTask] to affect the screen.
     */
    fun enableLockdown(context: Context) {
        val dpm = dpm(context)
        val admin = adminComponent(context)
        if (!dpm.isDeviceOwnerApp(context.packageName)) return

        val packages = mutableListOf(context.packageName, ANDROID_SETTINGS_PACKAGE)
        dpm.setLockTaskPackages(admin, packages.toTypedArray())

        // Riko is the home app for every HOME intent, no chooser.
        dpm.addPersistentPreferredActivity(
            admin,
            IntentFilter(Intent.ACTION_MAIN).apply { addCategory(Intent.CATEGORY_HOME) },
            ComponentName(context, KioskActivity::class.java),
        )

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            dpm.setKeyguardDisabled(admin, true)
            dpm.setStatusBarDisabled(admin, true)
        }
        // Kiosk displays stay charged and lit.
        dpm.setGlobalSetting(admin, Settings.Global.STAY_ON_WHILE_PLUGGED_IN, "1")

        if (context is android.app.Activity) {
            try { context.startLockTask() } catch (e: Exception) { /* already */ }
        }
        lockedFlag(context, true)
    }

    fun disableLockdown(context: Context) {
        val dpm = dpm(context)
        val admin = adminComponent(context)
        if (!dpm.isDeviceOwnerApp(context.packageName)) return
        if (context is android.app.Activity) {
            try { context.stopLockTask() } catch (e: Exception) { /* not pinned */ }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            dpm.setKeyguardDisabled(admin, false)
            dpm.setStatusBarDisabled(admin, false)
        }
        dpm.setGlobalSetting(admin, Settings.Global.STAY_ON_WHILE_PLUGGED_IN, null)
        dpm.clearPackagePersistentPreferredActivities(admin, context.packageName)
        dpm.setLockTaskPackages(admin, emptyArray())
        lockedFlag(context, false)
    }

    /**
     * There is no public "is lock task running" API without permissions, so we
     * remember what WE asked for (the only case the Settings switch shows).
     */
    fun isLocked(context: Context): Boolean =
        isDeviceOwner(context) && lockedFlag(context, null) == true

    /** Plain screen pinning when we are NOT device owner (any API 26 app can). */
    fun startScreenPin(activity: android.app.Activity) {
        try { activity.startLockTask() } catch (e: Exception) { /* ignore */ }
        pinnedFlag(activity, true)
    }

    fun stopScreenPin(activity: android.app.Activity) {
        try { activity.stopLockTask() } catch (e: Exception) { /* ignore */ }
        pinnedFlag(activity, false)
    }

    fun isScreenPinActive(context: Context): Boolean = pinnedFlag(context, null) == true

    /** Device-owner: enter/leave lock task for the current activity. */
    fun startLockTask(activity: android.app.Activity) {
        try { activity.startLockTask() } catch (e: Exception) { /* ignore */ }
    }

    fun stopLockTask(activity: android.app.Activity) {
        try { activity.stopLockTask() } catch (e: Exception) { /* ignore */ }
    }

    private fun lockedFlag(context: Context, value: Boolean?): Boolean? =
        flag(context, "lockdown_on", value)

    private fun pinnedFlag(context: Context, value: Boolean?): Boolean? =
        flag(context, "screen_pin_on", value)

    private fun flag(context: Context, key: String, value: Boolean?): Boolean? {
        val prefs = context.getSharedPreferences("riko_kiosk", Context.MODE_PRIVATE)
        if (value != null) prefs.edit().putBoolean(key, value).apply()
        return if (prefs.contains(key)) prefs.getBoolean(key, false) else null
    }

    private const val ANDROID_SETTINGS_PACKAGE = "com.android.settings"
}
