package dev.riko.companion.pages

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import dev.riko.companion.R
import dev.riko.companion.databinding.PageHomeBinding
import dev.riko.companion.databinding.PageMoreBinding
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Anything a page may ask of the shell. KioskActivity implements it.
 */
interface PageHost {
    /** Long-press (1.5 s) on the clock → Settings (PIN gate first). */
    fun openSettingsFromLongPress()

    fun addPersonaListener(listener: (String) -> Unit)
    fun addConnectionListener(listener: (String) -> Unit)

    /** Last-known hub connection verdict: "online" | "offline" | "unauthorized" | "". */
    fun currentConnection(): String

    /** The active persona's display name ("" when unknown yet). */
    fun currentPersonaName(): String

    /**
     * A4: the photo-frame page asks the shell to show it fullscreen as the
     * idle screen (the entry point the A5 presence page drives).
     */
    fun showFrameAsIdleScreen() {}

    /**
     * A6: is dashboard page [page] (1-based) the current page while the shell
     * is started? A dashboard page polls ONLY while this is true
     * (docs/ANDROID.md "Dashboard widgets" — a hidden page does nothing).
     */
    fun dashboardVisible(page: Int): Boolean = true

    /**
     * MA3: is the page with [id] (a [PageSpec.id]) the current page while
     * the shell is started? Non-dashboard pages with a poll loop (Playlists)
     * gate on this the same way dashboards gate on [dashboardVisible].
     */
    fun pageVisible(id: String): Boolean = true

    /** MA3: one short status line in the shell's chip (e.g. the hub's
     *  "Playing … on Riko Show"). */
    fun showChip(text: String) {}

    /**
     * MA3: the floating chrome (mic, gear) in WINDOW coordinates, so a page
     * with a scrolling grid can keep its grid clear of it (the dashboard's
     * fixed grid insets its bottom row instead). Empty = nothing floats.
     */
    fun floatingChromeRects(): List<android.graphics.Rect> = emptyList()
}

/**
 * One swipeable page. Later rounds add a page by adding its own package plus
 * ONE line in [PageRegistry] (docs/ANDROID.md Architecture).
 *
 * [factory] receives the pager's RecyclerView [ViewGroup] as parent and MUST
 * inflate with `attachToRoot = false`: inflating with a null parent drops the
 * XML root's LayoutParams and ViewPager2 then kills the process on attach
 * ("Pages must fill the whole ViewPager2 (use match_parent)"). The adapter
 * also forces MATCH_PARENT as a second line of defence.
 */
data class PageSpec(
    val id: String,
    val title: String,
    val factory: (Context, PageHost, ViewGroup) -> View,
)

object PageRegistry {
    /** MA3 Playlists page id (PageHost.pageVisible key). */
    const val PLAYLISTS = "playlists"

    /**
     * home, then [Settings] dashboard pages 1..N (A6, 1–3 — more dashboard
     * pages = more swipes), then Playlists (MA3: right after the dashboard
     * block, so the dashboard pages stay contiguous), then the photo frame,
     * then More. Reads live
     * settings so KioskLayoutTest and the shell see the same list; the shell
     * snapshots it for the adapter and rebuilds when the size changes.
     */
    val pages: List<PageSpec>
        get() = pagesFor(
            if (dev.riko.companion.Riko.isReady) {
                dev.riko.companion.Riko.settings.dashboardPages
            } else {
                dev.riko.companion.core.AppSettings.DEFAULT_DASHBOARD_PAGES
            },
        )

    fun pagesFor(dashboardPages: Int): List<PageSpec> = buildList {
        add(PageSpec("home", "Home") { ctx, host, parent -> HomePage.create(ctx, host, parent) })
        for (p in 1..dashboardPages.coerceIn(1, dev.riko.companion.core.AppSettings.MAX_DASHBOARD_PAGES)) {
            add(
                PageSpec(
                    "dashboard$p",
                    "Dashboard $p",
                ) { _, host, parent -> dev.riko.companion.pages.dashboard.DashboardPage.create(host, parent, p) },
            )
        }
        add(PageSpec(PLAYLISTS, "Playlists") { _, host, parent ->
            dev.riko.companion.pages.playlists.PlaylistsPage.create(host, parent)
        })
        add(PageSpec("frame", "Photo frame") { _, host, parent ->
            dev.riko.companion.pages.frame.FramePage.create(host, parent)
        })
        add(PageSpec("more", "More") { ctx, _, parent -> MorePage.create(ctx, parent) })
    }
}

/** Home: big clock + date, the persona's name, the hub connection state. */
object HomePage {
    fun create(context: Context, host: PageHost, parent: ViewGroup): View {
        val b = PageHomeBinding.inflate(LayoutInflater.from(context), parent, false)
        tickClock(b)

        // Long-press 1.5 s on the clock (docs/ANDROID.md: a slow touch panel
        // shouldn't open Settings on an accidental hold).
        installLongPress(b.clock) { host.openSettingsFromLongPress() }

        b.personaName.text = host.currentPersonaName().ifEmpty {
            context.getString(R.string.persona_unknown)
        }
        b.hubState.text = connectionLabel(context, host.currentConnection())
        host.addPersonaListener { name ->
            b.personaName.text = name.ifEmpty { context.getString(R.string.persona_unknown) }
        }
        host.addConnectionListener { state ->
            b.hubState.text = connectionLabel(context, state)
        }
        return b.root
    }

    private fun connectionLabel(context: Context, state: String) = when (state) {
        "online" -> context.getString(R.string.conn_online)
        "offline" -> context.getString(R.string.conn_offline)
        "unauthorized" -> context.getString(R.string.conn_unauthorized)
        else -> context.getString(R.string.conn_unknown)
    }

    private val timeFmt = SimpleDateFormat("HH:mm", Locale.getDefault())
    private val dateFmt = SimpleDateFormat("EEEE, d MMMM yyyy", Locale.getDefault())

    private fun tickClock(b: PageHomeBinding) {
        val handler = Handler(Looper.getMainLooper())
        val runnable = object : Runnable {
            override fun run() {
                val now = Date()
                b.clock.text = timeFmt.format(now)
                b.dateLine.text = dateFmt.format(now)
                if (b.root.isAttachedToWindow) {
                    // wake at the next whole minute (+ a little slack)
                    handler.postDelayed(this, 60_000L - System.currentTimeMillis() % 60_000L + 50)
                }
            }
        }
        b.root.addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(v: View) = runnable.run()
            override fun onViewDetachedFromWindow(v: View) = handler.removeCallbacks(runnable)
        })
    }

    /**
     * A press that survives 1500 ms fires [action] (and swallows the click);
     * anything shorter is not a long-press at all.
     */
    internal fun installLongPress(view: View, action: () -> Unit) {
        val handler = Handler(Looper.getMainLooper())
        var fired = false
        val fire = Runnable {
            fired = true
            action()
        }
        view.isLongClickable = true
        view.setOnTouchListener { v, event ->
            when (event.actionMasked) {
                android.view.MotionEvent.ACTION_DOWN -> {
                    fired = false
                    handler.postDelayed(fire, LONG_PRESS_MS)
                    v.performClick() // accessibility: announce the long-press
                    false
                }

                android.view.MotionEvent.ACTION_UP,
                android.view.MotionEvent.ACTION_CANCEL,
                -> {
                    handler.removeCallbacks(fire)
                    fired // a completed long-press consumes the gesture
                }

                else -> false
            }
        }
    }

    private const val LONG_PRESS_MS = 1_500L
}

/** A1 placeholder page: proves swiping + the dots work. */
object MorePage {
    fun create(context: Context, parent: ViewGroup): View =
        PageMoreBinding.inflate(LayoutInflater.from(context), parent, false).root
}
