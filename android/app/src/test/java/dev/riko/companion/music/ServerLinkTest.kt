package dev.riko.companion.music

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * MA2b (docs/MUSIC_ASSISTANT.md "Round MA2b"): the Show finds and dials
 * Music Assistant by itself. Pure policy with a fake clock and fake I/O.
 */
class ServerLinkTest {

    private class FakeClock : ServerLink.Scheduler {
        var now = 0L
        private val jobs = mutableListOf<Triple<Long, Int, () -> Unit>>()
        private var seq = 0

        override fun schedule(delayMs: Long, block: () -> Unit): ServerLink.Cancellable {
            val job = Triple(now + delayMs, seq++, block)
            jobs += job
            return ServerLink.Cancellable { jobs.remove(job) }
        }

        fun advance(ms: Long) {
            val until = now + ms
            while (true) {
                val next = jobs.filter { it.first <= until }.minWithOrNull(compareBy({ it.first }, { it.second })) ?: break
                jobs.remove(next)
                now = next.first
                next.third()
            }
            now = until
        }

        val pending: Int get() = jobs.size
    }

    private class FakeIo : ServerLink.Io {
        var advertising = false
        val adverts = mutableListOf<Boolean>()
        val dials = mutableListOf<ServerLink.Target>()
        var cancels = 0
        val statuses = mutableListOf<String>()
        val status: String get() = statuses.last()

        override fun advertise(on: Boolean) { advertising = on; adverts += on }
        override fun dial(target: ServerLink.Target) { dials += target }
        override fun cancelDial() { cancels++ }
        override fun status(line: String) { statuses += line }
    }

    private val ma = ServerLink.Server(
        key = "Music Assistant (abc)", host = "192.0.2.10", port = 8927, path = "/sendspin",
        txtName = "Music Assistant (abc)",
    )
    private val other = ServerLink.Server(
        key = "kitchen", host = "192.0.2.20", port = 8927, path = "/sendspin", txtName = "test server",
    )

    private fun link(): Triple<ServerLink, FakeIo, FakeClock> {
        val io = FakeIo()
        val clock = FakeClock()
        return Triple(ServerLink(io, clock), io, clock)
    }

    @Test
    fun `discovery then dial - waits the grace for MA to connect, then dials the discovered server`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        assertTrue("advertises first (server-initiated)", io.advertising)
        assertTrue(io.status.startsWith("searching"))
        l.serverFound(ma)
        clock.advance(9_000)
        assertTrue("no dial inside the grace", io.dials.isEmpty())
        clock.advance(1_000)
        assertEquals(listOf(ServerLink.Target("192.0.2.10:8927", "/sendspin", "Music Assistant (abc)")), io.dials)
        assertFalse("never advertise while dialling (connection.md)", io.advertising)
        assertEquals("dialling Music Assistant (abc)", io.status)
        assertTrue(l.dialConnected("Music Assistant"))
        assertEquals("connected to Music Assistant", io.status)
        assertEquals(ServerLink.Link.DIAL_UP, l.link)
        assertEquals("nothing left to fire", 0, clock.pending)
    }

    @Test
    fun `a server that appears after the grace is dialled at once`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        clock.advance(30_000)
        assertTrue(io.dials.isEmpty())
        assertTrue("still advertising while nothing is found", io.advertising)
        l.serverFound(ma)
        assertEquals(1, io.dials.size)
        // the same instance re-resolved is not a new server: no second dial
        l.serverFound(ma)
        assertEquals(1, io.dials.size)
    }

    @Test
    fun `MA connecting to the advert inside the grace means no dial at all`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma)
        assertTrue(l.inboundConnected("Music Assistant"))
        clock.advance(60_000)
        assertTrue(io.dials.isEmpty())
        assertEquals("connected to Music Assistant", io.status)
    }

    @Test
    fun `backoff - 5 s doubling to a 60 s cap, reset by a connection`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma)
        clock.advance(10_000)
        assertEquals(1, io.dials.size)
        val gaps = mutableListOf<Long>()
        repeat(6) {
            l.dialEnded() // refused / failed
            val t0 = clock.now
            val before = io.dials.size
            while (io.dials.size == before) clock.advance(1_000)
            gaps += clock.now - t0
        }
        assertEquals(listOf(5_000L, 10_000L, 20_000L, 40_000L, 60_000L, 60_000L), gaps)
        assertTrue(io.statuses.any { it == "disconnected — dialling Music Assistant (abc) in 60 s" })
        assertTrue(l.dialConnected("Music Assistant"))
        l.dialEnded() // a dropped connection after a good one starts over at 5 s
        assertEquals(5_000L, l.pendingRetryMs)
    }

    @Test
    fun `a newly discovered server cuts the backoff short`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(other)
        clock.advance(10_000)
        l.dialEnded()
        l.dialEnded() // ignored: no dial in flight
        assertEquals(5_000L, l.pendingRetryMs)
        l.serverFound(ma)
        assertEquals(2, io.dials.size)
        assertEquals("Music Assistant (abc)", io.dials.last().label)
    }

    @Test
    fun `after another_server the client comes back to MA itself`() {
        // The 2026-12-02 incident: a test server connected to the advert and
        // MA was displaced with client/goodbye another_server, so MA "SHOULD
        // NOT auto-reconnect". When that server goes, the Show must dial MA.
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma)
        assertTrue(l.inboundConnected("Music Assistant"))
        // the test server displaces MA: still one admitted connection
        assertTrue(l.inboundConnected("test server"))
        assertEquals("connected to test server", io.status)
        clock.advance(120_000)
        assertTrue("no dial while a server holds the player", io.dials.isEmpty())
        l.inboundEnded() // the test server went away
        assertEquals(ServerLink.Link.NONE, l.link)
        clock.advance(4_999)
        assertTrue(io.dials.isEmpty())
        clock.advance(1)
        assertEquals("Music Assistant (abc)", io.dials.single().label)
        assertFalse(io.advertising)
    }

    @Test
    fun `a dialled connection that MA ends is redialled, the advert stays down`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma)
        clock.advance(10_000)
        assertTrue(l.dialConnected("Music Assistant"))
        l.dialEnded() // MA restarted
        assertFalse(io.advertising)
        clock.advance(5_000)
        assertEquals(2, io.dials.size)
    }

    @Test
    fun `server gone and nothing to dial - advertise again`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma)
        clock.advance(10_000)
        assertFalse(io.advertising)
        l.dialEnded()
        l.serverLost(ma.key)
        assertTrue("let servers find us again", io.advertising)
        clock.advance(5_000)
        assertEquals(1, io.dials.size)
        assertTrue(io.status.startsWith("searching"))
    }

    @Test
    fun `manual URL overrides discovery and never advertises`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "ws://192.0.2.99:8927/sendspin")
        assertEquals(listOf(ServerLink.Target("192.0.2.99:8927", "/sendspin", "192.0.2.99:8927")), io.dials)
        assertTrue(io.adverts.none { it })
        l.serverFound(ma)
        clock.advance(60_000)
        assertEquals(1, io.dials.size)
        l.dialEnded()
        clock.advance(5_000)
        assertEquals("192.0.2.99:8927", io.dials.last().hostPort)
        assertEquals(2, io.dials.size)
        assertTrue(io.adverts.none { it })
    }

    @Test
    fun `no double connection - first one up wins`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma)
        clock.advance(10_000)
        assertEquals(ServerLink.Link.DIALLING, l.link)
        // an inbound connection (accepted before the advert went down) is up first
        assertTrue(l.inboundConnected("Music Assistant"))
        assertEquals(1, io.cancels)
        assertFalse("the abandoned dial may not come up later", l.dialConnected("Music Assistant"))
        l.dialEnded() // its end is not ours
        assertEquals(ServerLink.Link.INBOUND_UP, l.link)
        assertEquals(0, clock.pending)

        // and the other way round: a dialled connection keeps the player
        val (l2, io2, clock2) = link()
        l2.start("Riko Show", "")
        l2.serverFound(ma)
        clock2.advance(10_000)
        assertTrue(l2.dialConnected("Music Assistant"))
        assertFalse(l2.inboundConnected("other"))
        assertEquals(ServerLink.Link.DIAL_UP, l2.link)
        l2.serverFound(other)
        assertEquals("no dial while connected", 1, io2.dials.size)
    }

    @Test
    fun `prefers the server that says Music Assistant`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(other)
        l.serverFound(ma.copy(txtName = "", key = "Music Assistant (x)"))
        clock.advance(10_000)
        assertEquals("Music Assistant (x)", io.dials.single().label)
    }

    @Test
    fun `loopback, link-local and relative paths are never dialled`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.serverFound(ma.copy(key = "a", host = "127.0.0.1"))
        l.serverFound(ma.copy(key = "b", host = "0.0.0.0"))
        l.serverFound(ma.copy(key = "c", path = "sendspin"))
        l.serverFound(ma.copy(key = "d", host = "fe80::1"))
        clock.advance(20_000)
        assertTrue(io.dials.isEmpty())
        assertNull(l.choice())
        l.serverFound(ma.copy(key = "e", host = "2001:db8::5"))
        assertEquals("[2001:db8::5]:8927", io.dials.single().hostPort)
    }

    @Test
    fun `stop cancels timers and withdraws the advert`() {
        val (l, io, clock) = link()
        l.start("Riko Show", "")
        l.stop()
        assertFalse(io.advertising)
        clock.advance(60_000)
        assertTrue(io.dials.isEmpty())
        l.serverFound(ma)
        assertTrue(io.dials.isEmpty())
    }
}
