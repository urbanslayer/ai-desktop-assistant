package dev.riko.companion.avatar

import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * docs/ANDROID.md A3: the APK ships the SHARED client page via the
 * copyClientPage Gradle task (unit tests depend on that task, so this runs
 * after it). Fails if the assets copy or an entry file is missing.
 */
class AvatarAssetsTest {

    @Test
    fun clientPageIsCopiedIntoAssets() {
        val page = File("src/main/assets/page")
        assertTrue(
            "missing $page — the Gradle copyClientPage task must run before tests",
            page.isDirectory,
        )
        for (rel in listOf(
            "index.html",
            "js/voice_gate.js",
            "js/motion.js",
            "js/director.js",
            "vendor/three/build/three.module.js",
            "vendor/three/addons/controls/OrbitControls.js",
            "vendor/three-vrm/three-vrm.module.min.js",
            "vendor/three-vrm-animation/three-vrm-animation.module.js",
        )) {
            assertTrue("page/$rel missing from APK assets", File(page, rel).isFile)
        }
        val html = File(page, "index.html").readText()
        assertTrue("page must stay the shared client page", html.contains("voice_gate.js"))
    }
}
