package dev.riko.companion.kiosk

import android.app.admin.DeviceAdminReceiver

/**
 * Device-admin entry point. The owner promotes it with
 * `adb shell dpm set-device-owner dev.riko.companion/.kiosk.KioskAdminReceiver`
 * (fails if the device already has a device owner or any account — see
 * android/README.md).
 */
class KioskAdminReceiver : DeviceAdminReceiver()
