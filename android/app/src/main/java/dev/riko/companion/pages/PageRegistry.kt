package dev.riko.companion.pages

import android.content.Context
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import dev.riko.companion.databinding.PageMoreBinding

/**
 * Anything a page may ask of the shell. KioskActivity implements it.
 */
interface PageHost {
    /** Long-press (1.5 s) on the dashboard clock tile, or the gear →
     *  Settings (PIN gate first). */
    fun openSettingsFromLongPress()

    fun addPersonaListener(listener: (String) -> Unit)
    fun addConnectionListener(listener: (String) -> Unit)

    /** HOME1: pages subscribe on attach and MUST unsubscribe on detach
     *  (ViewPager2 recycles and Settings rebuilds pages) — no leaks. */
    fun removePersonaListener(listener: (String) -> Unit) {}
    fun removeConnectionListener(listener: (String) -> Unit) {}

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
     * [Settings] dashboard pages 1..N first (A6, 1–3 — more dashboard
     * pages = more swipes; HOME1: dashboard 1 IS the start page — the old
     * Home page is gone, its clock long-press and hub/persona status live
     * in the dashboard clock tile), then Playlists (MA3: right after the dashboard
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

/** A1 placeholder page: proves swiping + the dots work. */
object MorePage {
    fun create(context: Context, parent: ViewGroup): View =
        PageMoreBinding.inflate(LayoutInflater.from(context), parent, false).root
}
