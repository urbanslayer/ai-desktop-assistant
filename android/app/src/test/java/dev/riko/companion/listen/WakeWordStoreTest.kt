package dev.riko.companion.listen

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/**
 * A7 head cache rules (docs/ANDROID.md): hub advertisement drives the
 * cache; version change re-fetches with the stored ETag; 404 or a lost
 * advertisement drops the head (text gate fallback); a corrupt file is
 * removed with one log line; manual/ heads exist for debug builds only.
 */
class WakeWordStoreTest {

    @get:Rule
    val tmp = TemporaryFolder()

    private fun store() = WakeWordStore(tmp.root)

    private fun adv(id: String, version: String) =
        WakeWordStore.Advertised(id, "hey $id", version)

    private class Fetched(var calls: Int = 0) {
        var lastEtag: String? = null
        var lastEtagSeen = false
    }

    @Test
    fun `200 stores the head with version and etag, same version does not refetch`() {
        val s = store()
        val f = Fetched()
        val heads = s.sync(listOf(adv("p1", "v1"))) { _, etag ->
            f.calls++; f.lastEtag = etag; f.lastEtagSeen = true
            WakeWordStore.HubFetch(200, "W/\"abc\"", byteArrayOf(1, 2, 3))
        }
        assertEquals(1, f.calls)
        assertNull("first fetch has no etag", f.lastEtag)
        val h = heads["p1"]!!
        assertEquals("v1", h.version)
        assertEquals("W/\"abc\"", h.etag)
        assertArrayBytes(h)

        val heads2 = s.sync(listOf(adv("p1", "v1"))) { _, _ ->
            f.calls++; WakeWordStore.HubFetch(200, null, byteArrayOf(9))
        }
        assertEquals("version match must not hit the hub", 1, f.calls)
        assertEquals("v1", heads2["p1"]!!.version)
    }

    @Test
    fun `version change refetches and sends the stored etag`() {
        val s = store()
        s.sync(listOf(adv("p1", "v1"))) { _, _ ->
            WakeWordStore.HubFetch(200, "W/\"e1\"", byteArrayOf(1))
        }
        val f = Fetched()
        val heads = s.sync(listOf(adv("p1", "v2"))) { _, etag ->
            f.calls++; f.lastEtag = etag
            WakeWordStore.HubFetch(200, "W/\"e2\"", byteArrayOf(4, 5))
        }
        assertEquals(1, f.calls)
        assertEquals("W/\"e1\"", f.lastEtag)
        assertEquals("v2", heads["p1"]!!.version)
    }

    @Test
    fun `304 keeps the cached bytes`() {
        val s = store()
        s.sync(listOf(adv("p1", "v1"))) { _, _ ->
            WakeWordStore.HubFetch(200, "W/\"e1\"", byteArrayOf(7, 7))
        }
        // version bump advertised but hub answers 304 (identical bytes):
        // the stored file must survive untouched.
        val heads = s.sync(listOf(adv("p1", "v2"))) { _, etag ->
            assertEquals("W/\"e1\"", etag)
            WakeWordStore.HubFetch(304, null, null)
        }
        val h = heads["p1"]!!
        assertArrayEquals(byteArrayOf(7, 7), h.file.readBytes())
        assertEquals("v1", h.version)
    }

    @Test
    fun `hub 404 drops the cache and the persona falls back to the text gate`() {
        val s = store()
        s.sync(listOf(adv("p1", "v1"))) { _, _ ->
            WakeWordStore.HubFetch(200, null, byteArrayOf(1, 2))
        }
        assertEquals(1, s.heads().size)
        val heads = s.sync(listOf(adv("p1", "v2"))) { _, _ ->
            WakeWordStore.HubFetch(404, null, null)
        }
        assertTrue(heads.isEmpty())
        assertTrue(s.heads().isEmpty())
        assertFalse(java.io.File(tmp.root, "p1.onnx").exists())
    }

    @Test
    fun `a lost advertisement drops the head`() {
        val s = store()
        s.sync(listOf(adv("p1", "v1"), adv("p2", "v1"))) { id, _ ->
            WakeWordStore.HubFetch(200, null, if (id == "p1") byteArrayOf(1) else byteArrayOf(2, 2))
        }
        assertEquals(2, s.heads().size)
        s.sync(listOf(adv("p2", "v1"))) { _, _ -> WakeWordStore.HubFetch(304, null, null) }
        val heads = s.heads()
        assertEquals(setOf("p2"), heads.keys)
    }

    @Test
    fun `invalidate removes the corrupt file and its metadata`() {
        val s = store()
        s.sync(listOf(adv("p1", "v1"))) { _, _ ->
            WakeWordStore.HubFetch(200, null, byteArrayOf(1, 2, 3))
        }
        s.invalidate("p1", "bad magic bytes")
        assertTrue(s.heads().isEmpty())
        assertFalse(java.io.File(tmp.root, "p1.onnx").exists())
        // and the next sync re-fetches from scratch (no stale etag):
        var etagSeen = "unset"
        s.sync(listOf(adv("p1", "v1"))) { _, etag ->
            etagSeen = etag.toString()
            WakeWordStore.HubFetch(200, null, byteArrayOf(9, 9, 9, 9))
        }
        assertEquals("null", etagSeen)
        assertEquals(4, s.heads()["p1"]!!.file.readBytes().size)
    }

    @Test
    fun `manual heads appear flagged for debug builds`() {
        val manual = java.io.File(tmp.root, "manual").apply { mkdirs() }
        java.io.File(manual, "p9.onnx").writeBytes(byteArrayOf(5, 5))
        val s = store()
        val heads = s.sync(listOf(adv("p9", "v1"))) { _, _ ->
            WakeWordStore.HubFetch(404, null, null)
        }
        assertNotNull(heads["p9"])
        assertTrue("manual wins", heads["p9"]!!.manual)
    }

    @Test
    fun `hub outage keeps the last good head`() {
        val s = store()
        s.sync(listOf(adv("p1", "v1"))) { _, _ ->
            WakeWordStore.HubFetch(200, null, byteArrayOf(1, 1))
        }
        val heads = s.sync(listOf(adv("p1", "v2"))) { _, _ ->
            throw java.io.IOException("hub down")
        }
        assertEquals("v1", heads["p1"]!!.version)   // stale beats nothing
    }

    private fun assertArrayBytes(h: WakeWordStore.Head) =
        assertEquals(3, h.file.readBytes().size)
}
