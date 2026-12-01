package dev.riko.companion.music

import dev.riko.companion.core.Diag

/**
 * MEM1 (owner incident 2026-12-01 12:55Z): TIDAL sat in the background all
 * afternoon NOT playing, kept its MusicService foreground notification alive
 * (~135 MB PSS after its restart) and still ate the last swap a low-memory
 * kill needed — Riko itself (oom_adj 0, TOP) died instead, and TIDAL's
 * portrait phone UI took the Show. Riko holds KILL_BACKGROUND_PROCESSES
 * (normal permission, install-time) and evicts exactly those players:
 *
 *  - any package whose MediaSession Riko has seen, observed NOT playing for
 *    [idleMs] (default 10 min) while Riko is in front, is killed with
 *    `ActivityManager.killBackgroundProcesses(pkg)` — one log line
 *    `[mem] stopped idle <pkg> (idle Xm)` per kill;
 *  - on memory pressure (onTrimMemory RUNNING_LOW/CRITICAL) the same sweep
 *    runs immediately ([reap] with force=true), no 10-minute wait;
 *  - a package observed PLAYING (freshly re-checked at kill time) is NEVER
 *    killed; the idle timer resets on every PLAYING observation.
 *
 * Settings > Music "Close idle music apps" (default ON) switches the whole
 * behaviour; the caller checks it. Pure class (fake clock + fake isPlaying
 * in tests) — the Android glue lives in MediaWatch/RikoApp.
 */
class IdlePlayerReaper(
    val idleMs: Long = DEFAULT_IDLE_MS,
    val nowMs: () -> Long = System::currentTimeMillis,
    val log: (String) -> Unit = { Diag.event("mem", it) },
) {
    /** pkg → wall-clock ms it first sat observed not-playing */
    private val idleSince = HashMap<String, Long>()

    /** already evicted; re-armed when the package is seen PLAYING again */
    private val killed = HashSet<String>()

    /**
     * Feed every observed media session: pkg → playing right now. Riko's own
     * package is never a candidate. A PLAYING sighting re-arms the package.
     */
    fun observe(states: Map<String, Boolean>, selfPackage: String = "") {
        val now = nowMs()
        for ((pkg, playing) in states) {
            if (pkg.isBlank() || pkg == selfPackage) continue
            if (playing) {
                idleSince.remove(pkg)
                killed.remove(pkg)
            } else if (pkg !in idleSince) {
                // first sighting is idle too (installed-but-never-played, the
                // exact incident case: TIDAL opened by a link, never played)
                idleSince[pkg] = now
            }
        }
    }

    /**
     * Packages to kill NOW (and remember as killed). [rikoInFront] gates the
     * 10-minute rule (killing behind Riko's back would fight the owner);
     * [force] (memory trim) ignores both the wait and the front requirement.
     * [isPlayingNow] is the fresh last check before a kill — a package that
     * started playing since the last observation keeps its process.
     */
    fun reap(
        rikoInFront: Boolean,
        force: Boolean = false,
        isPlayingNow: (String) -> Boolean = { false },
    ): List<String> {
        val now = nowMs()
        val out = ArrayList<String>()
        for ((pkg, since) in idleSince.toSortedMap(compareBy { it })) {
            if (pkg in killed) continue
            if (!force) {
                if (!rikoInFront) continue
                if (now - since < idleMs) continue
            }
            if (isPlayingNow(pkg)) {
                // started playing since the last observation: re-arm
                idleSince.remove(pkg)
                continue
            }
            killed += pkg
            log("stopped idle $pkg (idle ${((now - since) / 60_000L).coerceAtLeast(0L)}m)")
            out += pkg
        }
        return out
    }

    /** For tests/status: packages currently on the idle list. */
    fun idlePackages(): Set<String> = idleSince.keys.toSet()

    companion object {
        const val DEFAULT_IDLE_MS = 10 * 60_000L
    }
}
