package dev.riko.companion.core

/**
 * Tiny key-value seam under [AppSettings] and [SecureStore] so the settings
 * model (defaults, clamping, migration) is testable on the plain JVM without
 * Robolectric. Production wraps SharedPreferences; tests use [MapStore].
 */
interface KeyValueStore {
    fun getString(key: String, default: String): String
    fun putString(key: String, value: String)
    fun getBoolean(key: String, default: Boolean): Boolean
    fun putBoolean(key: String, value: Boolean)
    fun getInt(key: String, default: Int): Int
    fun putInt(key: String, value: Int)
    fun remove(key: String)

    /** Pure-Kotlin backing for tests. */
    class MapStore : KeyValueStore {
        private val map = mutableMapOf<String, Any>()
        override fun getString(key: String, default: String) = map[key] as? String ?: default
        override fun putString(key: String, value: String) { map[key] = value }
        override fun getBoolean(key: String, default: Boolean) = map[key] as? Boolean ?: default
        override fun putBoolean(key: String, value: Boolean) { map[key] = value }
        override fun getInt(key: String, default: Int) = (map[key] as? Int) ?: default
        override fun putInt(key: String, value: Int) { map[key] = value }
        override fun remove(key: String) { map.remove(key) }
    }
}

/** SharedPreferences-backed store (Android). */
class PrefsStore(private val prefs: android.content.SharedPreferences) : KeyValueStore {
    override fun getString(key: String, default: String) = prefs.getString(key, default) ?: default
    override fun putString(key: String, value: String) =
        prefs.edit().putString(key, value).apply()

    override fun getBoolean(key: String, default: Boolean) = prefs.getBoolean(key, default)
    override fun putBoolean(key: String, value: Boolean) =
        prefs.edit().putBoolean(key, value).apply()

    override fun getInt(key: String, default: Int) = prefs.getInt(key, default)
    override fun putInt(key: String, value: Int) = prefs.edit().putInt(key, value).apply()

    override fun remove(key: String) = prefs.edit().remove(key).apply()
}
