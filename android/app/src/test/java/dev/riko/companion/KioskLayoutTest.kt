package dev.riko.companion

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import androidx.recyclerview.widget.RecyclerView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.pages.PageRegistry
import dev.riko.companion.settings.SettingsActivity
import dev.riko.companion.settings.SettingsRegistry
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * Regression tests for the A1 device crash (Echo Show 5, every launch):
 * `IllegalStateException: Pages must fill the whole ViewPager2` — pages were
 * inflated with a null parent, so their RecyclerView LayoutParams defaulted
 * to WRAP_CONTENT and ViewPager2 threw on attach. The existing unit suite
 * never laid out the real activity, so nothing caught it.
 *
 * These launch KioskActivity for real, force a measure/layout pass, swipe
 * every registered page, and walk every Settings section.
 */
@RunWith(RobolectricTestRunner::class)
abstract class KioskLayoutTestBase {

    /** First-launch state: blank hub URL, no keys, no PIN. */
    protected fun blankSettings() {
        Riko.settings.hubUrl = ""
        Riko.settings.asrUrl = ""
        Riko.settings.pinHash = ""
    }

    /** Robolectric does not lay out windows on its own — drive it manually. */
    protected fun forceLayout(activity: Activity) {
        val dm = activity.resources.displayMetrics
        val specW = View.MeasureSpec.makeMeasureSpec(dm.widthPixels, View.MeasureSpec.EXACTLY)
        val specH = View.MeasureSpec.makeMeasureSpec(dm.heightPixels, View.MeasureSpec.EXACTLY)
        val decor = activity.window.decorView
        decor.measure(specW, specH)
        decor.layout(0, 0, dm.widthPixels, dm.heightPixels)
        shadowOf(Looper.getMainLooper()).idle()
    }

    private fun pagerOf(activity: Activity): ViewPager2 =
        activity.findViewById(R.id.pager)

    /** The pager's internal RecyclerView (ViewPager2's only direct child). */
    private fun pagerRv(pager: ViewPager2): RecyclerView =
        pager.getChildAt(0) as RecyclerView

    /** Every attached page must fill the pager: MATCH_PARENT params + size. */
    private fun assertPageFillsPager(pager: ViewPager2, position: Int) {
        val rv = pagerRv(pager)
        assertTrue("page $position: no child attached", rv.childCount > 0)
        for (i in 0 until rv.childCount) {
            val page = rv.getChildAt(i)
            val lp = page.layoutParams
            assertNotNull("page $position: null LayoutParams", lp)
            assertEquals(
                "page $position: width must be MATCH_PARENT (ViewPager2 crash)",
                ViewGroup.LayoutParams.MATCH_PARENT, lp!!.width,
            )
            assertEquals(
                "page $position: height must be MATCH_PARENT (ViewPager2 crash)",
                ViewGroup.LayoutParams.MATCH_PARENT, lp.height,
            )
        }
    }

    /** Launch with mic permission state [granted], laid out, swiping all pages. */
    private fun launchKioskSwipeAllPages(granted: Boolean) {
        if (granted) {
            shadowOf(
                ApplicationProvider.getApplicationContext<android.app.Application>(),
            ).grantPermissions(Manifest.permission.RECORD_AUDIO)
        }
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                forceLayout(activity)
                val pager = pagerOf(activity)
                assertEquals(
                    "adapter item count must match PageRegistry",
                    PageRegistry.pages.size, pager.adapter!!.itemCount,
                )
                assertPageFillsPager(pager, 0)
                assertEquals(pager.measuredWidth, pagerRv(pager).getChildAt(0).measuredWidth)
                // Swipe to EVERY registered page, layout after each jump.
                for (pos in 1 until PageRegistry.pages.size) {
                    pager.setCurrentItem(pos, false)
                    forceLayout(activity)
                    assertEquals(
                        "pager must have settled on page $pos",
                        pos, pager.currentItem,
                    )
                    assertPageFillsPager(pager, pos)
                    assertEquals(
                        "page $pos must fill the pager width",
                        pager.measuredWidth, pagerRv(pager).getChildAt(0).measuredWidth,
                    )
                }
                // And back to page 0, like the owner swiping back on the device.
                pager.setCurrentItem(0, false)
                forceLayout(activity)
                assertPageFillsPager(pager, 0)
            }
        }
    }

    @Test
    fun firstLaunchBlankSettingsLaysOutAndSwipesEveryPage() {
        blankSettings()
        // Robolectric grants nothing by default: also covers the
        // missing-RECORD_AUDIO request path on first launch.
        launchKioskSwipeAllPages(granted = false)
    }

    @Test
    fun launchWithMicPermissionDoesNotCrash() {
        blankSettings()
        launchKioskSwipeAllPages(granted = true)
    }

    @Test
    fun hubUrlSetButUnreachableDoesNotCrashAndPagesStillFill() {
        blankSettings()
        // Port 1 on loopback: connection refused fast → the offline path of
        // the probe/greeting/events loop runs on real IO threads, no server.
        Riko.settings.hubUrl = "http://127.0.0.1:1"
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                forceLayout(activity)
                assertPageFillsPager(pagerOf(activity), 0)
                shadowOf(Looper.getMainLooper()).idle()
            }
        }
    }

    @Test
    fun longPressOnClockWithNoPinOpensSettings() {
        blankSettings()
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                forceLayout(activity)
                activity.openSettingsFromLongPress()
                val started = shadowOf(activity).nextStartedActivity
                assertNotNull("no PIN set → Settings must start directly", started)
                assertEquals(
                    SettingsActivity::class.java.name,
                    started.component?.className,
                )
            }
        }
    }

    @Test
    fun settingsActivityOpensEverySection() {
        blankSettings()
        ActivityScenario.launch(SettingsActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                forceLayout(activity)
                for (spec in SettingsRegistry.sections) {
                    activity.openSection(spec)
                    activity.supportFragmentManager.executePendingTransactions()
                    forceLayout(activity)
                    val fragment = activity.supportFragmentManager
                        .findFragmentById(R.id.settingsContainer)
                    assertNotNull("section ${spec.id} did not attach a fragment", fragment)
                    assertTrue(
                        "section ${spec.id} view not laid out",
                        fragment!!.view!!.width > 0 ||
                            fragment.view!!.measuredWidth > 0,
                    )
                    activity.onBackPressed() // pop back to root
                    forceLayout(activity)
                }
            }
        }
    }

    @Test
    fun micPermissionGrantedStateIsReflected() {
        blankSettings()
        val app = ApplicationProvider.getApplicationContext<android.app.Application>()
        shadowOf(app).grantPermissions(Manifest.permission.RECORD_AUDIO)
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                assertEquals(
                    PackageManager.PERMISSION_GRANTED,
                    activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO),
                )
                forceLayout(activity)
            }
        }
    }

    /**
     * A3 layout contract (docs/ANDROID.md): the pane is gone at side=off,
     * sits left/right at avatar_width_pct of the screen otherwise, and hosts
     * the WebView container + still-portrait + name panel fallback ladder.
     */
    @Test
    fun avatarPaneOffLeftRightKeepsLayoutContract() {
        blankSettings()
        Riko.settings.avatarSide = "off"
        ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
            scenario.onActivity { activity ->
                forceLayout(activity)
                assertEquals(
                    "side=off must hide the pane",
                    View.GONE, activity.findViewById<View>(R.id.avatarPane).visibility,
                )
            }
        }
        for (side in listOf("left", "right")) {
            Riko.settings.avatarSide = side
            ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
                scenario.onActivity { activity ->
                    forceLayout(activity)
                    val pane = activity.findViewById<View>(R.id.avatarPane)
                    val row = activity.findViewById<ViewGroup>(R.id.contentRow)
                    assertEquals("side=$side must show the pane", View.VISIBLE, pane.visibility)
                    assertEquals(
                        "side=$side pane position",
                        if (side == "right") 1 else 0,
                        row.indexOfChild(pane),
                    )
                    val expected = activity.resources.displayMetrics.widthPixels *
                        Riko.settings.avatarWidthPct / 100
                    assertEquals(
                        "pane width must be avatar_width_pct of the screen",
                        expected.toDouble(), pane.measuredWidth.toDouble(), 2.0,
                    )
                    // A3 fallback ladder pieces, before any persona arrives:
                    assertNotNull(activity.findViewById<View>(R.id.avatarWebHost))
                    assertNotNull(activity.findViewById<View>(R.id.avatarPortrait))
                    assertEquals(
                        "name panel carries the pane until she loads",
                        View.VISIBLE,
                        activity.findViewById<View>(R.id.avatarNamePanel).visibility,
                    )
                    assertEquals(
                        "no WebView before a persona/hub",
                        View.GONE,
                        activity.findViewById<View>(R.id.avatarWebHost).visibility,
                    )
                }
            }
        }
    }

    /**
     * A4 layout contract (docs/ANDROID.md, owner device review 28 Nov): the
     * avatar column is FULL height — its bottom edge sits just above the
     * status-chip row (on the Show it used to stop ~90 px above the chips,
     * at the pages row). The pager must NOT slide down: pages keep ending
     * at the dots row; only the column extends (dots may graze her edge and
     * draw on top of her, never under her).
     */
    @Test
    fun avatarColumnReachesJustAboveChipRow() {
        for (side in listOf("left", "right")) {
            blankSettings()
            Riko.settings.avatarSide = side
            ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
                scenario.onActivity { activity ->
                    forceLayout(activity) // first pass queues applyPaneReach
                    forceLayout(activity) // second pass applies the new margin
                    val pane = activity.findViewById<android.view.ViewGroup>(R.id.avatarPane)
                    val row = activity.findViewById<android.view.ViewGroup>(R.id.contentRow)
                    val chips = activity.findViewById<android.view.View>(R.id.chipRow)
                    val dots = activity.findViewById<android.view.View>(R.id.pageDots)
                    fun topInWindow(v: android.view.View): Int =
                        IntArray(2).also { v.getLocationInWindow(it) }[1]
                    val gap = (4 * activity.resources.displayMetrics.density).toInt()
                    val reach = -(pane.layoutParams as android.view.ViewGroup.MarginLayoutParams).bottomMargin
                    assertEquals(
                        "side=$side: pane height must be the row + the reach below it",
                        row.height + reach,
                        pane.height,
                    )
                    val paneBottom = topInWindow(pane) + pane.height
                    assertTrue(
                        "side=$side: column must extend past the pages row",
                        paneBottom > topInWindow(row) + row.height,
                    )
                    assertEquals(
                        "side=$side: column bottom must sit just above the chip row",
                        topInWindow(chips).toDouble(), paneBottom.toDouble() + gap, 2.0,
                    )
                    assertTrue(
                        "side=$side: column must not overlap the chips themselves",
                        paneBottom <= topInWindow(chips),
                    )
                    assertTrue(
                        "pages row must still end at the dots row (pager unchanged)",
                        topInWindow(activity.findViewById(R.id.pager)) +
                            activity.findViewById<View>(R.id.pager).height <= topInWindow(dots) + gap,
                    )
                }
            }
        }
    }

    /**
     * A6c + UI2 layout contract (docs/ANDROID.md "Pane layout"): the mic
     * floats in the SCREEN's outer bottom corner, 8 dp from the bottom and
     * side edges (owner: "move it into the bottom right corner, lower") —
     * still FOLLOWING the side (pane left → screen right, pane right →
     * mirrored left) and never intersecting the avatar pane. The gear rides
     * the dots row on the opposite end; the bottom strip keeps a mic-side
     * padding so the bubble and chips never sit under the mic. The idle
     * full-screen frame hides the floating mic (the photo owns the screen).
     */
    @Test
    fun micAndGearFollowTheContentColumnPerSide() {
        fun box(v: View): android.graphics.Rect {
            val loc = IntArray(2)
            v.getLocationInWindow(loc)
            return android.graphics.Rect(loc[0], loc[1], loc[0] + v.width, loc[1] + v.height)
        }
        fun overlap(a: android.graphics.Rect, b: android.graphics.Rect): Boolean =
            minOf(a.right, b.right) > maxOf(a.left, b.left) &&
                minOf(a.bottom, b.bottom) > maxOf(a.top, b.top)
        for (side in listOf("left", "right")) {
            blankSettings()
            Riko.settings.avatarSide = side
            ActivityScenario.launch(KioskActivity::class.java).use { scenario ->
                scenario.onActivity { activity ->
                    forceLayout(activity)
                    forceLayout(activity)
                    val dp = activity.resources.displayMetrics.density
                    val mic = activity.findViewById<View>(R.id.micBtn)
                    val gear = activity.findViewById<View>(R.id.gearBtn)
                    val pane = activity.findViewById<View>(R.id.avatarPane)
                    val col = box(activity.findViewById(R.id.contentCol))
                    val micR = box(mic)
                    val gearR = box(gear)
                    val paneR = box(pane)
                    assertEquals("side=$side: mic must be visible on the dashboard",
                        View.VISIBLE, mic.visibility)
                    // UI2: horizontally still inside the content column
                    // (never over the pane), anchored in the SCREEN's bottom
                    // corner: 8 dp margin from the screen's bottom edge.
                    assertTrue("side=$side: mic $micR outside the content column $col",
                        micR.left >= col.left && micR.right <= col.right)
                    val screenH = activity.resources.displayMetrics.heightPixels
                    assertTrue("side=$side: mic $micR not in the screen's bottom corner ($screenH)",
                        kotlin.math.abs(screenH - micR.bottom - (8 * dp).toInt()) <= 2)
                    if (side == "right") {
                        assertTrue("side=$side: mic $micR not at the column's left edge",
                            micR.left - col.left <= (14 * dp).toInt())
                        assertTrue("side=$side: gear $gearR not at the column's right edge",
                            col.right - gearR.right <= (4 * dp).toInt())
                    } else {
                        assertTrue("side=$side: mic $micR not at the column's right edge",
                            col.right - micR.right <= (14 * dp).toInt())
                        assertTrue("side=$side: gear $gearR not at the column's left edge",
                            gearR.left - col.left <= (16 * dp).toInt())
                    }
                    assertTrue("side=$side: mic ${micR.width()}x${micR.height()} < 96 dp",
                        micR.width() >= (96 * dp).toInt() - 2 &&
                            micR.height() >= (96 * dp).toInt() - 2)
                    // Never over the avatar (the whole point of A6c).
                    assertTrue("side=$side: mic $micR covers the pane $paneR", !overlap(micR, paneR))
                    assertTrue("side=$side: gear $gearR covers the pane $paneR", !overlap(gearR, paneR))
                    // UI2: the strip's mic-side padding keeps her last line,
                    // the chips and the page dots clear of the lowered mic.
                    val bubble = box(activity.findViewById(R.id.bubble))
                    val chips = box(activity.findViewById(R.id.chipRow))
                    val dots = box(activity.findViewById(R.id.pageDots))
                    assertTrue("side=$side: mic $micR covers her last line $bubble",
                        !overlap(micR, bubble))
                    assertTrue("side=$side: mic $micR covers the status chips $chips",
                        !overlap(micR, chips))
                    assertTrue("side=$side: mic $micR covers the page dots $dots",
                        !overlap(micR, dots))
                    assertTrue("side=$side: mic $micR overlaps the gear $gearR",
                        !overlap(micR, gearR))
                    // Idle full-screen frame: mic goes away, comes back.
                    activity.showFrameAsIdleScreen()
                    forceLayout(activity)
                    assertEquals("side=$side: idle frame must hide the mic",
                        View.GONE, mic.visibility)
                    dev.riko.companion.pages.frame.FrameController.applyIdleScreen(false)
                    forceLayout(activity)
                    assertEquals("side=$side: leaving the idle frame must show the mic again",
                        View.VISIBLE, mic.visibility)
                }
            }
        }
    }
}

/** The owner's device: Echo Show 5 1st gen — 960x480 landscape, ~mdpi. */
@Config(qualifiers = "w960dp-h480dp-land-mdpi")
class KioskLayoutEchoShowTest : KioskLayoutTestBase()

/** A normal phone, portrait, for the layout contract on other devices. */
@Config(qualifiers = "w411dp-h891dp-port-xxhdpi")
class KioskLayoutPhoneTest : KioskLayoutTestBase()
