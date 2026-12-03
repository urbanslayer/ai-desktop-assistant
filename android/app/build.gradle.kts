plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "dev.riko.companion"
    compileSdk = 36

    defaultConfig {
        applicationId = "dev.riko.companion"
        // Android 8: the oldest device we support (docs/ANDROID.md owner decision).
        minSdk = 26
        // Deliberately 30: the Echo Show 5 runs LineageOS 18.1 (Android 11),
        // like PhotoFrame. Targeting higher buys us nothing but new constraints.
        targetSdk = 30
        versionCode = 1
        versionName = "0.1"
        // APK named riko-android-<versionName> (AGP appends -<buildType>).
        setProperty("archivesBaseName", "riko-android-$versionName")
        // A2: on-device Silero VAD ships ONNX Runtime natives. The target
        // device (Echo Show 5, LineageOS 18.1) is 32-bit ARM only; arm64
        // keeps future phones working. x86 would only bloat the APK.
        ndk {
            abiFilters += listOf("armeabi-v7a", "arm64-v8a")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures {
        viewBinding = true
        buildConfig = true
    }
    testOptions {
        unitTests {
            isIncludeAndroidResources = true
            // A2 listen classes log via android.util.Log on plain JVM tests
            isReturnDefaultValues = true
        }
    }
    lint {
        // Kiosk sideload, never Google Play: targetSdk 30 is the owner's
        // deliberate choice (Echo Show 5 = Android 11), so this check is noise.
        disable += "ExpiredTargetSdkVersion"
        // A4: jcifs-ng references Kerberos/JNDI classes that don't exist on
        // Android. They're never reached unless you use Kerberos auth
        // (same disable as the owner's PhotoFrame app).
        disable += "InvalidPackage"
    }
    packaging {
        // jcifs-ng drags META-INF licence files that collide at merge time
        // (PhotoFrame's working excludes, kept verbatim).
        resources.excludes += setOf(
            "META-INF/DEPENDENCIES",
            "META-INF/LICENSE*",
            "META-INF/NOTICE*",
            "META-INF/versions/9/OSGI-INF/MANIFEST.MF",
        )
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.preference:preference-ktx:1.2.1")
    implementation("androidx.viewpager2:viewpager2:1.1.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.4")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")

    // Hub + ASR HTTP. Also needed later (WebDAV for the photo frame, A4).
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    // Keystore-backed storage for the hub key and the ASR key.
    implementation("androidx.security:security-crypto:1.0.0")
    // A2: on-device Silero VAD (assets/vad/silero_vad_v6.onnx, MIT — see
    // android/README.md NOTICE). 1.17.3 still ships armeabi-v7a natives.
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.17.3")

    // A4 photo frame (docs/ANDROID.md): EXIF orientation of ported photos.
    implementation("androidx.exifinterface:exifinterface:1.3.7")
    // A4 SMB source (ported from PhotoFrame). LGPL-2.1, see android/README.md;
    // pulls slf4j-api and bouncycastle transitively (both licence-clean for us).
    implementation("eu.agno3.jcifs:jcifs-ng:2.1.10")

    // MA2 (docs/MUSIC_ASSISTANT.md): vendored Sendspin player (MIT,
    // third_party/sendspin/README.md) so Music Assistant can stream here.
    implementation(project(":sendspin-player"))

    testImplementation("junit:junit:4.13.2")
    // Real org.json on the JVM test classpath (Android's copy is stubbed there).
    testImplementation("org.json:json:20240303")
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.8.1")
    testImplementation("org.robolectric:robolectric:4.12.2")
    testImplementation("androidx.test:core:1.5.0")
    // Real-speech VAD test: the JVM desktop build of ONNX Runtime runs the
    // same silero_vad_v6.onnx over a real WAV (see RealVadTest). The Android
    // aar is excluded from the unit-test classpath below so its core classes
    // cannot shadow these ones.
    testImplementation("com.microsoft.onnxruntime:onnxruntime:1.17.3")
}

// The JVM VAD test must see the desktop onnxruntime, not the Android aar's
// copy of the same ai.onnxruntime classes.
configurations.matching { it.name.endsWith("UnitTestRuntimeClasspath") }.all {
    exclude(group = "com.microsoft.onnxruntime", module = "onnxruntime-android")
}

// A7 parity tests: the reference hey_jarvis head lives outside the repo
// (CC BY-NC-SA weights are never committed). Pass it with
// -Driko.oww.head=/path/to/hey_jarvis_v0.1.onnx or RIKO_OWW_HEAD=…;
// the tests skip themselves when unset. A7c adds optional front-end model
// overrides (-Driko.oww.mel/-Driko.oww.emb, RIKO_OWW_MEL/RIKO_OWW_EMB) so a
// quantized/optimized front-end build can be scored against the same fixture.
tasks.withType<org.gradle.api.tasks.testing.Test>().configureEach {
    // MA3: five PlaylistsLayout density sandboxes + the other Robolectric
    // classes blow the default 512 MB test heap (OutOfMemoryError kills the
    // whole executor). Heap alone still OOMs late in the run (measured:
    // ViewerServerTest); bigger heap + a fresh JVM every 8 classes is green.
    maxHeapSize = "1536m"
    setForkEvery(8L)
    listOf(
        "riko.oww.head" to "RIKO_OWW_HEAD",
        "riko.oww.mel" to "RIKO_OWW_MEL",
        "riko.oww.emb" to "RIKO_OWW_EMB",
    ).forEach { (prop, envName) ->
        val value = providers.systemProperty(prop).orNull
            ?: providers.environmentVariable(envName).orNull
        if (!value.isNullOrEmpty()) systemProperty(prop, value)
    }
}

// Copy finished APKs to ~/Applications/riko-android/ after assemble (as PhotoFrame does).
val exportApks by tasks.registering(Copy::class) {
    from(layout.buildDirectory.dir("outputs/apk")) {
        include("**/*.apk")
    }
    into(File(System.getProperty("user.home"), "Applications/riko-android"))
    eachFile {
        // Flatten debug/<name>.apk -> <name>.apk
        relativePath = RelativePath(true, name)
    }
    includeEmptyDirs = false
}

// A3 (docs/ANDROID.md): the avatar pane hosts the SAME page as the desktop —
// copy client/ into the assets at build time (gitignored; never duplicated
// in git) under "page/", the subset the WebView needs, and fail the build if
// an entry file is missing so a broken copy can never ship silently.
val copyClientPage by tasks.registering(Sync::class) {
    val clientDir = rootProject.layout.projectDirectory.dir("../client")
    from(clientDir.dir("js")) {
        include("*.js")
        into("js")
    }
    from(clientDir.dir("vendor")) { into("vendor") }
    from(clientDir.file("index.html")) { into("") }
    into(layout.projectDirectory.dir("src/main/assets/page"))
    inputs.dir(clientDir.dir("js"))
    inputs.dir(clientDir.dir("vendor"))
    inputs.file(clientDir.file("index.html"))
    doLast {
        val page = layout.projectDirectory.dir("src/main/assets/page").asFile
        listOf(
            "index.html",
            "js/voice_gate.js",
            "vendor/three/build/three.module.js",
            "vendor/three-vrm/three-vrm.module.min.js",
        ).forEach { rel ->
            val f = File(page, rel)
            if (!f.isFile || f.length() == 0L) {
                throw GradleException("client page copy incomplete: page/$rel missing")
            }
        }
    }
}

tasks.matching {
    it.name == "preBuild" || it.name == "preDebugBuild" || it.name == "preReleaseBuild"
}.configureEach { dependsOn(copyClientPage) }

tasks.matching { it.name == "assembleDebug" || it.name == "assembleRelease" }
    .configureEach { finalizedBy(exportApks) }

// Opt-in cross-system probe: -PcrossSystem=true (paired with -PprobeUrl=http://…
// and -PprobeKey=…) passes the scratch hub's URL + key to the JVM tests;
// without it the probe test is skipped.
tasks.withType(Test::class).configureEach {
    if (project.hasProperty("crossSystem")) {
        systemProperty("riko.probe.url", project.findProperty("probeUrl")?.toString() ?: "")
        systemProperty("riko.probe.key", project.findProperty("probeKey")?.toString() ?: "")
    }
}

// AvatarAssetsTest checks the copied page, so every test run needs it first.
tasks.withType(Test::class).configureEach { dependsOn(copyClientPage) }
