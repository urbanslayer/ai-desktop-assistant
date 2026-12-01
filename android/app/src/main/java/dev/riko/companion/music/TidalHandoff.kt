package dev.riko.companion.music

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Handler
import android.os.Looper
import dev.riko.companion.KioskActivity
import dev.riko.companion.media.MediaWatch
import org.json.JSONObject

/**
 * T2 (docs/ANDROID.md "Android round T2", docs/API.md `tidal_play_local`):
 * play the hub-resolved TIDAL item ON the Show by handing it to the installed
 * TIDAL app (com.aspiro.tidal) through its `tidal.com` VIEW intent filter,
 * then try to START playback (the app opens the item but usually does not
 * auto-play): the granted notification listener gives a MediaController on
 * TIDAL's session (MediaWatch.playIfIdle), the AudioManager media-key route
 * is the no-permission fallback. Finally Riko's own UI comes back to the
 * front so the Show never strands in TIDAL's phone layout — playback rides on
 * the media session, not on TIDAL being visible.
 *
 * The result shape mirrors the desktop's T3 tool: `{line, link}` — the spoken
 * line never carries a URL, and "Playing" is claimed only after the effect
 * was verified on the session ("verify the effect", docs/API.md).
 */
object TidalHandoff {

    const val TIDAL_PACKAGE = "com.aspiro.tidal"

    /**
     * MEM1: wall-clock ms of the last started hand-off. MediaWatch's reclaim
     * policy reads it — TIDAL's own UI coming up right after a hand-off is
     * expected, and Riko returns to the front at T2 (PLAY_SETTLE later);
     * a PLAYING sighting with no recent hand-off is the "resumed without a
     * hand-off" case the 30 s reclaim rule waits on.
     */
    @Volatile
    var lastHandoffAtMs = 0L
        private set

    /** Call at the start of every hand-off (KioskActivity does it). */
    fun markHandoff() {
        lastHandoffAtMs = System.currentTimeMillis()
    }

    /** Kinds the TIDAL app browses by id (the hub contract adds none). */
    val BROWSE_KINDS = setOf("track", "album", "playlist", "mix", "artist")

    /** ms the TIDAL app gets to draw the item before we touch playback. */
    const val OPEN_SETTLE_MS = 1_500L

    /** ms between the play attempt and pulling Riko back to the front. */
    const val PLAY_SETTLE_MS = 1_200L

    /** budget/steps for verifying PLAYING on the media session afterwards. */
    const val VERIFY_BUDGET_MS = 5_000L
    const val VERIFY_STEP_MS = 500L

    /**
     * The seams [play] drives. The JVM tests run against a scripted fake, so
     * the whole decision flow (candidate order, play attempt, verify, bring
     * Riko back) is testable without a device.
     */
    interface Host {
        /** Hand one URL to the TIDAL app; false when the app refused it. */
        fun open(url: String): Boolean

        fun sleep(ms: Long)

        /** True when a media session on this device is PLAYING right now. */
        fun isPlaying(): Boolean

        /** Best-effort start on the active session; true when a route fired. */
        fun startPlayback(): Boolean

        /**
         * Last resort for the opened-but-idle case (device evidence 2026-12-01:
         * after a VIEW hand-off TIDAL shows the item with PlaybackState NONE,
         * and neither transport play() nor a dispatched media key starts it —
         * only MEDIA_PLAY_FROM_SEARCH, which the app also declares, queues
         * and plays). True when the intent was accepted.
         */
        fun playFromSearch(query: String): Boolean

        /** Bring Riko's own UI back to the front (the Show stays on Riko). */
        fun bringRikoFront()
    }

    /** `https://tidal.com/browse/<kind>/<id>` — the app's own item URL. */
    fun browseUrl(kind: String, id: String): String? {
        val k = kind.trim().lowercase()
        val i = id.trim()
        if (k !in BROWSE_KINDS || i.isEmpty()) return null
        return "https://tidal.com/browse/$k/$i"
    }

    /**
     * URLs to try, best first: the app's own `/browse/<kind>/<id>` form
     * (what the app generates internally), then the hub's sharing link
     * (`https://tidal.com/<kind-plural>/<id>`, what TIDAL's share menu
     * produces and the app's intent filter also receives).
     */
    fun urlCandidates(kind: String, id: String, url: String): List<String> {
        val out = LinkedHashSet<String>()
        browseUrl(kind, id)?.let { out.add(it) }
        val u = url.trim()
        if (u.isNotEmpty()) out.add(if (u.startsWith("http")) u else "https://$u")
        return out.toList()
    }

    /** The exact VIEW intent handed to TIDAL (explicit package, new task). */
    fun buildViewIntent(url: String): Intent =
        Intent(Intent.ACTION_VIEW, Uri.parse(url))
            .setPackage(TIDAL_PACKAGE)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)

    /**
     * The whole tool, seams injected. Returns the client-tool result object
     * `{line, link}` — every path answers (the hub waits ≤20 s).
     */
    fun play(args: JSONObject, host: Host): JSONObject {
        val kind = args.optString("kind").trim().lowercase()
        val id = args.optString("id").trim()
        val url = args.optString("url").trim()
        val title = args.optString("title").trim()
        val artist = args.optString("artist").trim()
        val candidates = urlCandidates(kind, id, url)
        val link = candidates.firstOrNull { it.contains("tidal.com") } ?: url
        val what = title.ifBlank { if (id.isNotEmpty()) "$kind $id" else "that" }
        if (candidates.isEmpty()) {
            return result("I don't have a playable TIDAL id for $what", link)
        }
        var opened = false
        for (u in candidates) {
            if (host.open(u)) {
                opened = true
                break
            }
        }
        if (!opened) {
            return result("TIDAL didn't open $what on this device", link)
        }
        host.sleep(OPEN_SETTLE_MS)
        // TIDAL usually opens the item WITHOUT auto-playing; only then nudge.
        var query = title.ifBlank { "" }
        if (query.isNotEmpty() && artist.isNotBlank()) query = "$query $artist"
        if (!host.isPlaying()) {
            host.startPlayback()
            host.sleep(600L)
            if (!host.isPlaying() && query.isNotEmpty()) host.playFromSearch(query)
        }
        host.sleep(PLAY_SETTLE_MS)
        host.bringRikoFront()
        var waited = 0L
        var playing = host.isPlaying()
        while (!playing && waited < VERIFY_BUDGET_MS) {
            host.sleep(VERIFY_STEP_MS)
            waited += VERIFY_STEP_MS
            playing = host.isPlaying()
        }
        val line = if (playing) {
            if (artist.isNotEmpty()) "Playing $what — $artist" else "Playing $what"
        } else {
            "Opened $what in TIDAL — I could not confirm playback"
        }
        return result(line, link)
    }

    private fun result(line: String, link: String): JSONObject =
        JSONObject().put("line", line).put("link", link)

    /** The device seams: real intents, real sleeps, real media sessions. */
    class DeviceHost(private val context: Context) : Host {
        override fun playFromSearch(query: String): Boolean = try {
            // TIDAL 2.220.1 declares android.media.action.MEDIA_PLAY_FROM_SEARCH
            context.startActivity(
                Intent("android.media.action.MEDIA_PLAY_FROM_SEARCH")
                    .setPackage(TIDAL_PACKAGE)
                    .putExtra("android.intent.extra.MEDIA_SEARCH", query)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            )
            true
        } catch (e: Exception) {
            false
        }

        override fun open(url: String): Boolean = try {
            context.startActivity(buildViewIntent(url))
            true
        } catch (e: ActivityNotFoundException) {
            false
        } catch (e: Exception) {
            false // security/SDK quirks: treat as "this URL did not work"
        }

        override fun sleep(ms: Long) {
            try {
                Thread.sleep(ms)
            } catch (e: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }

        override fun isPlaying(): Boolean = MediaWatch.isPlayingNow(context)

        override fun startPlayback(): Boolean =
            MediaWatch.playIfIdle() || MediaKeys.dispatch(context, "play")

        override fun bringRikoFront() {
            Handler(Looper.getMainLooper()).post {
                runCatching {
                    context.startActivity(
                        Intent(context, KioskActivity::class.java)
                            .addFlags(
                                Intent.FLAG_ACTIVITY_NEW_TASK or
                                    Intent.FLAG_ACTIVITY_REORDER_TO_FRONT,
                            ),
                    )
                }
            }
        }
    }

    /** True when the TIDAL app is installed (drives tool registration T2). */
    fun isInstalled(context: Context): Boolean = try {
        context.packageManager.getPackageInfo(TIDAL_PACKAGE, 0)
        true
    } catch (e: Exception) {
        false
    }

    fun playOnDevice(context: Context, args: JSONObject): JSONObject =
        play(args, DeviceHost(context))
}
