package dev.riko.companion.music

/**
 * MA2b (docs/MUSIC_ASSISTANT.md "Round MA2b"): which Sendspin server the
 * Show's player talks to, and how it gets there — pure policy, no Android,
 * driven by [SendspinPlayer] on the main thread and by fakes in tests.
 *
 * Why: Music Assistant does not reliably dial the Show's `_sendspin._tcp`
 * advert. After a client says `client/goodbye another_server` the server
 * "SHOULD NOT auto-reconnect" (Sendspin `messaging.md`), and MA 2.10.15 keeps
 * the player "held elsewhere" until it wants to play on it; a force-stopped
 * app sends no goodbye at all. So the player must come back by itself.
 *
 * Two connection methods, never both at once (`connection.md`: "Clients MUST
 * use exactly one of the two methods at a time"; "MUST NOT advertise
 * `_sendspin._tcp` while using client-initiated connections"):
 *  - server-initiated: advertise + accept (the MA2 default; MA dials us);
 *  - client-initiated: browse `_sendspin-server._tcp` and dial the server.
 *
 * Policy:
 *  - a manual server URL (Settings > Music) overrides discovery: dial it,
 *    never advertise, redial with backoff after any end;
 *  - otherwise start advertising; if no server has connected within
 *    [graceMs] and a server is discovered, withdraw the advert and dial it;
 *    once the grace is over, a newly discovered server is dialled at once;
 *  - after any end of the connection (drop, server restart, a goodbye
 *    either way) wait [backoffMs] (5 s → 60 s cap, reset by a successful
 *    connection, cut short by a newly discovered server) and dial again —
 *    the client that left a server is the one that has to come back to it;
 *  - with no server discovered, the advert is back up, so a server that
 *    does not advertise itself can still dial the Show;
 *  - one connection at most: nothing is dialled while one is up or being
 *    dialled, and a connection that wins a race ends the other attempt
 *    (whichever is up first wins);
 *  - several servers: one whose TXT/instance name says "Music Assistant"
 *    first, else the first discovered; loopback/unspecified addresses and
 *    non-absolute paths are skipped (`connection.md` SHOULDs).
 */
class ServerLink(
    private val io: Io,
    private val scheduler: Scheduler,
    private val graceMs: Long = GRACE_MS,
    private val backoffMs: LongArray = BACKOFF_MS,
) {
    /** A `_sendspin-server._tcp` instance, resolved. [key] = instance name. */
    data class Server(
        val key: String,
        val host: String,
        val port: Int,
        val path: String,
        val txtName: String = "",
    ) {
        val label: String get() = txtName.ifEmpty { key }
        val isMusicAssistant: Boolean
            get() = MA_RE.containsMatchIn(txtName) || MA_RE.containsMatchIn(key)
    }

    /** Where to dial: `host:port` + WebSocket path, and a name for the status row. */
    data class Target(val hostPort: String, val path: String, val label: String)

    interface Io {
        /** Advert + accepting inbound connections on/off. */
        fun advertise(on: Boolean)
        fun dial(target: Target)
        /** Abandon a dial that has not connected (no goodbye: nothing was activated). */
        fun cancelDial()
        fun status(line: String)
        fun log(line: String) {}
    }

    fun interface Cancellable { fun cancel() }

    fun interface Scheduler { fun schedule(delayMs: Long, block: () -> Unit): Cancellable }

    enum class Link { NONE, DIALLING, DIAL_UP, INBOUND_UP }

    var link: Link = Link.NONE
        private set
    var advertising: Boolean = false
        private set
    var running: Boolean = false
        private set

    /** Delay of the pending redial, or -1 (tests, status). */
    var pendingRetryMs: Long = -1
        private set

    private var manual: Target? = null
    private var playerName = ""
    private val servers = LinkedHashMap<String, Server>()
    private var graceOver = false
    private var timer: Cancellable? = null
    private var attempt = 0
    private var dialling: Target? = null

    fun start(name: String, manualUrl: String) {
        stop()
        running = true
        playerName = name
        manual = SendspinPlayer.parseServerUrl(manualUrl)?.let { (hp, path) -> Target(hp, path, hp) }
        val m = manual
        if (m != null) {
            graceOver = true
            dial(m)
            return
        }
        setAdvertising(true)
        io.status(searchingLine())
        timer = scheduler.schedule(graceMs) {
            timer = null
            graceOver = true
            maybeDial()
        }
    }

    fun stop() {
        if (!running) return
        running = false
        cancelTimer()
        servers.clear()
        manual = null
        graceOver = false
        attempt = 0
        dialling = null
        link = Link.NONE
        if (advertising) setAdvertising(false)
    }

    /** NSD resolved (or re-resolved) a `_sendspin-server._tcp` instance. */
    fun serverFound(s: Server) {
        if (!running) return
        if (!usable(s)) {
            io.log("ignoring server '${s.label}' (${s.host}, path ${s.path})")
            return
        }
        val isNew = servers[s.key] != s
        servers[s.key] = s
        if (!isNew || manual != null) return
        io.log("found server '${s.label}' at ${hostPort(s)}${s.path}")
        // "immediately when a server appears": also cuts a backoff wait short
        if (link == Link.NONE && graceOver) {
            cancelTimer()
            maybeDial()
        }
    }

    fun serverLost(key: String) {
        if (!running || servers.remove(key) == null) return
        io.log("server '$key' gone")
        if (manual == null && link == Link.NONE && servers.isEmpty()) {
            setAdvertising(true)
            if (pendingRetryMs < 0) io.status(searchingLine())
        }
    }

    /**
     * A server-initiated connection was admitted. Returns false when it lost
     * to a dialled connection already up (the caller ends it).
     */
    fun inboundConnected(serverName: String): Boolean {
        if (!running) return false
        if (link == Link.DIAL_UP) return false
        if (link == Link.DIALLING) {
            io.log("inbound connection first; abandoning the dial to ${dialling?.label}")
            io.cancelDial()
            dialling = null
        }
        up(Link.INBOUND_UP, serverName)
        return true
    }

    fun inboundEnded() {
        if (link != Link.INBOUND_UP) return
        down()
    }

    /** The dialled connection is up. False = it lost a race; the caller ends it. */
    fun dialConnected(serverName: String): Boolean {
        if (!running || link != Link.DIALLING) return false
        dialling = null
        up(Link.DIAL_UP, serverName)
        return true
    }

    /** The dial failed, or the dialled connection ended (any reason). */
    fun dialEnded() {
        if (link != Link.DIALLING && link != Link.DIAL_UP) return
        dialling = null
        down()
    }

    /** The server we would dial now (manual first), or null. */
    fun choice(): Target? = manual ?: best()?.let { Target(hostPort(it), it.path, it.label) }

    private fun best(): Server? =
        servers.values.firstOrNull { it.isMusicAssistant } ?: servers.values.firstOrNull()

    private fun up(kind: Link, serverName: String) {
        cancelTimer()
        graceOver = true
        attempt = 0
        link = kind
        val name = serverName.ifEmpty { "Music Assistant" }
        io.log("connected to $name (${if (kind == Link.DIAL_UP) "dialled" else "server-initiated"})")
        io.status("connected to $name")
    }

    private fun down() {
        link = Link.NONE
        graceOver = true
        val delay = backoffMs[attempt.coerceAtMost(backoffMs.size - 1)]
        attempt++
        val next = choice()
        if (next == null) {
            // nothing to dial: let a server find us meanwhile
            setAdvertising(true)
        }
        io.status(
            if (next != null) "disconnected — dialling ${next.label} in ${delay / 1000} s"
            else "${searchingLine()} — retrying in ${delay / 1000} s",
        )
        cancelTimer()
        pendingRetryMs = delay
        timer = scheduler.schedule(delay) {
            timer = null
            pendingRetryMs = -1
            maybeDial()
        }
    }

    private fun maybeDial() {
        if (!running || link != Link.NONE || timer != null) return
        val t = choice()
        if (t == null) {
            setAdvertising(true)
            io.status(searchingLine())
            return
        }
        dial(t)
    }

    private fun dial(t: Target) {
        cancelTimer()
        // never advertise while using a client-initiated connection
        setAdvertising(false)
        link = Link.DIALLING
        dialling = t
        io.log("dialling ${t.label} at ${t.hostPort}${t.path}")
        io.status("dialling ${t.label}")
        io.dial(t)
    }

    private fun setAdvertising(on: Boolean) {
        if (advertising == on) return
        advertising = on
        io.advertise(on)
    }

    private fun cancelTimer() {
        timer?.cancel()
        timer = null
        pendingRetryMs = -1
    }

    private fun searchingLine(): String =
        if (advertising) "searching for Music Assistant (advertised as '$playerName')"
        else "searching for Music Assistant"

    companion object {
        const val GRACE_MS = 10_000L

        /** Redial backoff after any end: 5 s doubling to a 60 s cap. */
        val BACKOFF_MS = longArrayOf(5_000, 10_000, 20_000, 40_000, 60_000)

        private val MA_RE = Regex("music\\s*assistant", RegexOption.IGNORE_CASE)

        fun hostPort(s: Server): String =
            if (s.host.contains(':')) "[${s.host.substringBefore('%')}]:${s.port}" else "${s.host}:${s.port}"

        /** `connection.md`: no loopback/unspecified address; path must be `path-absolute`. */
        fun usable(s: Server): Boolean {
            if (s.port !in 1..65535 || s.host.isEmpty()) return false
            val h = s.host.lowercase().substringBefore('%')
            if (h.startsWith("127.") || h == "0.0.0.0" || h == "::" || h == "::1" ||
                h == "0:0:0:0:0:0:0:0" || h == "0:0:0:0:0:0:0:1" || h == "localhost" ||
                h.startsWith("fe80:") // link-local without a usable scope id
            ) return false
            return s.path.startsWith("/") && !s.path.startsWith("//")
        }
    }
}
