// Vendored from SendSpinDroid android/shared (see ../README.md). Local
// changes: Android-only KMP (androidTarget via com.android.library instead
// of the AGP 9 KMP library plugin), no jvm()/test targets, JVM 17 bytecode
// to match the Riko app.
plugins {
    id("org.jetbrains.kotlin.multiplatform")
    id("com.android.library")
    id("org.jetbrains.kotlin.plugin.serialization")
}

android {
    namespace = "com.sendspindroid.shared"
    compileSdk = 36
    defaultConfig {
        minSdk = 26
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    androidTarget {
        compilerOptions {
            jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
        }
    }
    applyDefaultHierarchyTemplate()

    sourceSets {
        // Upstream shares the BouncyCastle Noise code between android and a
        // desktop jvm target through this group; only android is built here.
        val jvmShared = create("jvmShared") {
            dependsOn(commonMain.get())
            dependencies {
                implementation("org.bouncycastle:bcprov-jdk18on:1.80")
            }
        }
        androidMain.get().dependsOn(jvmShared)

        commonMain.dependencies {
            implementation("org.jetbrains.kotlinx:kotlinx-coroutines-core:1.10.2")
            implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.8.0")
            implementation("io.ktor:ktor-client-core:3.1.1")
            implementation("io.ktor:ktor-client-websockets:3.1.1")
            // Listener for server-initiated connections; upstream's excludes
            // (kotlin-reflect, jansi: never reached by embeddedServer{}).
            listOf("io.ktor:ktor-server-cio:3.1.1", "io.ktor:ktor-server-websockets:3.1.1").forEach {
                implementation(it) {
                    exclude(group = "org.jetbrains.kotlin", module = "kotlin-reflect")
                    exclude(group = "org.fusesource.jansi", module = "jansi")
                }
            }
        }
        androidMain.dependencies {
            implementation("io.ktor:ktor-client-okhttp:3.1.1")
        }
    }

    compilerOptions {
        freeCompilerArgs.add("-Xexpect-actual-classes")
    }
}
