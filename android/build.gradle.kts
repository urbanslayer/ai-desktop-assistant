plugins {
    // MA2: bumped from AGP 8.5.2 / Kotlin 1.9.24 for the vendored Sendspin
    // library (Kotlin 2.x + KMP, compileSdk 36). targetSdk stays 30.
    id("com.android.application") version "8.13.1" apply false
    id("com.android.library") version "8.13.1" apply false
    id("org.jetbrains.kotlin.android") version "2.2.21" apply false
    id("org.jetbrains.kotlin.multiplatform") version "2.2.21" apply false
    id("org.jetbrains.kotlin.plugin.serialization") version "2.2.21" apply false
}
