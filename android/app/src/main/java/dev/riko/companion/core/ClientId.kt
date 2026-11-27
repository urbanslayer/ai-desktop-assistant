package dev.riko.companion.core

import java.util.Locale
import java.util.UUID

/**
 * Stable client registration id (docs/API.md, client tool channel):
 * `android-<8 hex>`, minted once and persisted, reused across restarts.
 * The hub accepts [A-Za-z0-9_-]{1,64} — `android-1a2b3c4d` fits.
 */
object ClientId {
    private val HEX8 = Regex("^android-[0-9a-f]{8}$")

    fun ensure(settings: AppSettings): String {
        val current = settings.clientId
        if (HEX8.matches(current)) return current
        val fresh = "android-" + UUID.randomUUID().toString().replace("-", "")
            .take(8).lowercase(Locale.ROOT)
        settings.clientId = fresh
        return fresh
    }
}
