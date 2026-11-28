package dev.riko.companion.avatar

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/** The persona-id + avatar_version keyed VRM cache with ETag re-validation. */
class AvatarStoreTest {

    @get:Rule
    val tmp = TemporaryFolder()

    private class FetchLog {
        val calls = mutableListOf<Triple<String, String?, File>>()
        var respond304 = false
        var bytes = ByteArray(4096) { 3 }

        fun fetch(personaId: String, etag: String?, dest: File): AvatarStore.Fetch {
            calls += Triple(personaId, etag, dest)
            if (respond304 && etag != null) return AvatarStore.Fetch.NotModified
            dest.writeBytes(bytes)
            return AvatarStore.Fetch.Changed("W/\"v-${calls.size}\"")
        }
    }

    @Test
    fun downloadsOncePerIdAndVersionThenServesFromCache() {
        val log = FetchLog()
        val store = AvatarStore(tmp.root, log::fetch)
        val f1 = store.ensure("jahoda", "3")
        assertTrue(f1.isFile)
        assertEquals("avatar-jahoda-3.vrm", f1.name)
        assertEquals(1, log.calls.size)
        val f2 = store.ensure("jahoda", "3")
        assertEquals(f1, f2)
        assertEquals("a new version key re-downloads, same key never does", 1, log.calls.size)
        store.ensure("jahoda", "4")
        assertEquals(2, log.calls.size)
        assertEquals("avatar-jahoda-4.vrm", store.ensure("jahoda", "4").name)
    }

    @Test
    fun etagRoundTripAndRevalidation() {
        val log = FetchLog()
        val store = AvatarStore(tmp.root, log::fetch)
        store.ensure("riko", "1")
        assertTrue(File(tmp.root, "etag-riko.txt").isFile)
        // file still present + version unchanged: never even asks the hub
        log.respond304 = true
        store.ensure("riko", "1")
        assertEquals(1, log.calls.size)
        // NEW version key: asks WITH the stored ETag; hub says unchanged →
        // we still have no file for the new key → refetch WITHOUT the ETag.
        val f2 = store.ensure("riko", "2")
        assertEquals(3, log.calls.size) // 1: fresh, 2: ETag probe, 3: blind refetch
        assertEquals("W/\"v-1\"", log.calls[1].second)
        assertEquals(null, log.calls[2].second)
        assertTrue(f2.isFile)
    }

    @Test
    fun truncatedCacheFileIsRedownloaded() {
        val log = FetchLog()
        val store = AvatarStore(tmp.root, log::fetch)
        val f = store.ensure("asuka", "0")
        f.writeBytes(ByteArray(10)) // truncated download
        log.bytes = ByteArray(8192) { 9 }
        val f2 = store.ensure("asuka", "0")
        assertEquals(2, log.calls.size)
        assertEquals(8192, f2.length())
    }

    @Test
    fun oddPersonaIdsNeverEscapeTheCacheDir() {
        val log = FetchLog()
        val store = AvatarStore(tmp.root, log::fetch)
        val f = store.ensure("../evil", "1")
        assertEquals("avatar-unknown-1.vrm", f.name)
        assertEquals(tmp.root, f.parentFile)
        assertNotEquals(File(tmp.root, "avatar-vrm"), f)
    }

    @Test
    fun changedDownloadGoesThroughATempFile() {
        val log = FetchLog()
        val store = AvatarStore(tmp.root, log::fetch)
        store.ensure("nicole", "2")
        assertEquals("avatar-nicole-2.vrm.part", log.calls[0].third.name)
        assertTrue(File(tmp.root, "avatar-nicole-2.vrm").isFile)
        assertTrue(".part must be renamed away", !File(tmp.root, "avatar-nicole-2.vrm.part").exists())
    }

    @Test
    fun evictForcesRedownload() {
        val log = FetchLog()
        val store = AvatarStore(tmp.root, log::fetch)
        store.ensure("jahoda", "3")
        store.evict("jahoda", "3")
        store.ensure("jahoda", "3")
        assertEquals(2, log.calls.size)
    }
}
