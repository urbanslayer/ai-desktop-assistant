package dev.riko.companion

import android.app.Application
import android.content.ComponentCallbacks2
import dev.riko.companion.music.MemWatch

class RikoApp : Application() {
    override fun onCreate() {
        super.onCreate()
        Riko.init(this)
    }

    /**
     * MEM1: under real memory pressure (the 12:55Z incident killed Riko
     * ITSELF at oom_adj 0 while an idle TIDAL held ~135 MB) sweep idle,
     * not-playing music apps immediately — no 10-minute wait.
     */
    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        runCatching { MemWatch.onTrim(this, level) }
    }
}
