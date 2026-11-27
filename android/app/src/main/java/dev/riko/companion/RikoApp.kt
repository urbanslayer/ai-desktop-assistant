package dev.riko.companion

import android.app.Application

class RikoApp : Application() {
    override fun onCreate() {
        super.onCreate()
        Riko.init(this)
    }
}
