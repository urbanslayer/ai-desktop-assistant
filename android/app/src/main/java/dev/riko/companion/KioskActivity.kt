package dev.riko.companion

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import androidx.viewpager2.widget.ViewPager2
import dev.riko.companion.audio.AudioFrameSource
import dev.riko.companion.audio.MicRecorder
import dev.riko.companion.avatar.AvatarPane
import dev.riko.companion.core.AppSettings
import dev.riko.companion.core.Diag
import dev.riko.companion.core.PinHash
import dev.riko.companion.databinding.ActivityKioskBinding
import dev.riko.companion.hub.HubClient
import dev.riko.companion.kiosk.KioskLockdown
import dev.riko.companion.kiosk.ScreenDimmer
import dev.riko.companion.kiosk.ScreenDimmer.WakeReason
import dev.riko.companion.listen.AlwaysListenController
import dev.riko.companion.presence.Camera2Presence
import dev.riko.companion.presence.PresenceAnalyzer
import dev.riko.companion.presence.PresenceManager
import dev.riko.companion.presence.PresenceState
import dev.riko.companion.presence.RikoChip
import dev.riko.companion.listen.ListenController
import dev.riko.companion.listen.ListenMode
import dev.riko.companion.listen.ListenPolicy
import dev.riko.companion.listen.OwwFrontEnd
import dev.riko.companion.listen.OwwHead
import dev.riko.companion.listen.SileroVad
import dev.riko.companion.listen.VadConfig
import dev.riko.companion.listen.WakeClipStore
import dev.riko.companion.listen.WakeDetector
import dev.riko.companion.listen.WakePipeline
import dev.riko.companion.listen.WakeWindow
import dev.riko.companion.listen.createWakePipeline
import dev.riko.companion.listen.WakeWordStore
import dev.riko.companion.pages.PageHost
import dev.riko.companion.pages.PageRegistry
import dev.riko.companion.pages.frame.FrameController
import dev.riko.companion.settings.SettingsActivity

/**
 * The one always-on activity (docs/ANDROID.md "Kiosk / lock screen"):
 * HOME+MAIN+LAUNCHER, singleTask, show-over-lock + turn-screen-on,
 * immersive sticky, keep-screen-on while the setting says so.
 * Layout contract (A3 keeps it): avatar pane left/right/gone at
 * `avatar_width_pct` + content column (ViewPager2 down to the slim dots
 * row, floating mic at the column's outer bottom corner — A6c, never over
 * the pane) + bottom strip (bubble, chip).
 */
class KioskActivity : AppCompatActivity(), PageHost, KioskSession.Ui,
    PresenceManager.Listener {

    private lateinit var binding: ActivityKioskBinding
    // TL1: tests drive the tap-to-stop seam against the real session.
    internal lateinit var session: KioskSession
    private val recorder = MicRecorder()

    /**
     * The controller for always / wake_word (A2); null while push-to-talk
     * runs — then `recorder` opens the mic per press. One owner of the mic
     * at a time: applyListenMode() stops the old controller before the next
     * one starts (voice-input skill: only the reader thread touches the
     * stream, and stop() joins that thread).
     */
    private var listen: ListenController? = null

    /** Dead AudioRecord this process: fall back to push-to-talk for good. */
    @Volatile
    private var micDead = false

    /** Guards a controller that finishes loading while Settings changed. */
    private var listenGen = 0

    private val personaListeners = mutableListOf<(String) -> Unit>()
    private val connectionListeners = mutableListOf<(String) -> Unit>()

    @Volatile
    private var personaName = ""

    @Volatile
    private var personaId = ""

    @Volatile
    private var personaVersion = "0"

    // Read from IO threads through avatarPane() (voice routing).
    @Volatile
    var avatarView: AvatarPane? = null
        internal set // tests inject a scripted pane (BubbleRoutingTest)

    /** MA6b: "her own MA player is playing" → the page dances (docs/DANCE.md). */
    private var showDance: dev.riko.companion.music.ShowDance? = null

    @Volatile
    private var connection = ""

    @Volatile
    private var busy = false
    private var cameraGranted = false
    private var presence: PresenceManager? = null
    private val presenceHandler = android.os.Handler(android.os.Looper.getMainLooper())
    private val presenceTicker = object : Runnable {
        override fun run() {
            presence?.onTick()
            // DIM1: the same 1 s pump drives the inactivity dimmer.
            applyKioskBrightness(dimmer.tick())
            presenceHandler.postDelayed(this, 1_000L)
        }
    }

    private var micGranted = false

    // ── DIM1 inactivity dimmer (docs/ANDROID.md "Round DIM1") ──
    /**
     * Pure state machine (kiosk.ScreenDimmer) with the wall clock; the 1 s
     * [presenceTicker] pumps its [ScreenDimmer.tick]. Music playing is NOT
     * an input — only touch, wake/ptt/vad clips, a voiced timer turn and
     * Settings change it. [applyKioskBrightness] is the ONE writer of
     * `window.attributes.screenBrightness` (night blank > dim > system).
     */
    private val dimmer = dev.riko.companion.kiosk.ScreenDimmer {
        android.os.SystemClock.elapsedRealtime()
    }

    /** Apply one dimmer change: log it under `Riko.dim` + own the brightness. */
    private fun applyKioskBrightness(
        change: dev.riko.companion.kiosk.ScreenDimmer.Change? = null,
    ) {
        when (change) {
            is dev.riko.companion.kiosk.ScreenDimmer.Change.DimOn ->
                android.util.Log.i("Riko.dim", "dim on after ${change.idleMs / 1000} s idle")
            is dev.riko.companion.kiosk.ScreenDimmer.Change.Undim ->
                android.util.Log.i("Riko.dim", "dim off: ${change.reason}")
            dev.riko.companion.kiosk.ScreenDimmer.Change.Reapply ->
                android.util.Log.i("Riko.dim", "re-apply: settings/blank change while dimmed")
            null -> Unit
        }
        val want = dimmer.brightness()
            ?: WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE
        // DIM1b: the override rides a dedicated 1x1 panel window, NOT the
        // activity window. On the owner's Show ROM (LineageOS 18.1) relaying
        // out the focused window while immersive re-arms the system-bar
        // touch catcher (`nav_input_consumer dismissed.` in the WM log): the
        // FIRST tap after any main-window write — including a dim — was
        // consumed by the system to flash the transient bars, so a tap on a
        // dimmed screen did nothing (proved with the debug.riko.immersive
        // A/B and the dimfix A/B on the device). The panel keeps the dim a
        // pure display-level change; the fallback covers devices where the
        // panel window cannot be added.
        if (!dimOverlayBroken) applyOverlayBrightness(want) else applyMainBrightness(want)
    }

    /** DIM1 fallback route: the activity window itself carries the override. */
    private fun applyMainBrightness(want: Float) {
        val lp = window.attributes
        if (lp.screenBrightness != want) {
            logBrightness(want)
            lp.screenBrightness = want
            window.attributes = lp
        }
    }

    /**
     * DIM1b: the 1x1 panel window that carries [applyKioskBrightness]'s
     * brightness override while dimmed (kept GONE while undimmed).
     */
    internal var dimOverlay: View? = null

    /** Effective kiosk brightness override (test seam, DIM1b). */
    internal fun kioskBrightness(): Float {
        val v = dimOverlay
        return if (v != null) {
            (v.layoutParams as WindowManager.LayoutParams).screenBrightness
        } else {
            window.attributes.screenBrightness
        }
    }

    private fun logBrightness(want: Float) {
        android.util.Log.i(
            "Riko.dim",
            "brightness -> " + if (want == WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE) {
                "system"
            } else {
                "%.2f".format(want)
            },
        )
    }

    private fun applyOverlayBrightness(want: Float) {
        val v = dimOverlay
        if (v == null) {
            if (want == WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE) {
                // DIM1c: a pre-attach deferral may still have the OLD want
                // parked on the main window; the want was retracted before
                // the hand-off ran → hand the screen back to the system.
                if (dimPendingPanel) {
                    dimPendingPanel = false
                    window.decorView.removeCallbacks(panelHandoff)
                    applyMainBrightness(WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE)
                }
                return
            }
            val token = panelToken()
            if (token == null) {
                // DIM1c: the activity window is not attached yet (night
                // blank or a dim landing in onCreate/early onStart) — an
                // addView here would throw BadTokenException, and latching
                // the fallback PERMANENTLY would put every later dim back
                // on the main window, i.e. re-introduce the DIM1b eaten-
                // first-tap bug on the Show. Carry the want on the main
                // window JUST until attach, then hand off to the panel.
                if (!dimPendingPanel) {
                    android.util.Log.i(
                        "Riko.dim",
                        "window not attached yet: main window carries the override until attach",
                    )
                }
                dimPendingPanel = true
                applyMainBrightness(want)
                window.decorView.removeCallbacks(panelHandoff)
                window.decorView.post(panelHandoff)
                return
            }
            val lp = WindowManager.LayoutParams(
                1,
                1,
                WindowManager.LayoutParams.TYPE_APPLICATION_PANEL,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                    WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                android.graphics.PixelFormat.TRANSLUCENT,
            )
            lp.gravity = android.view.Gravity.TOP or android.view.Gravity.START
            lp.token = token
            lp.screenBrightness = want
            lp.alpha = 0f
            try {
                logBrightness(want)
                val nv = View(this)
                windowManager.addView(nv, lp)
                dimOverlay = nv
            } catch (e: Exception) {
                // DIM1c: a GENUINE add failure with a real token — the only
                // thing allowed to latch the permanent main-window fallback.
                android.util.Log.w("Riko.dim", "overlay add failed: ${e.message}")
                dimOverlayBroken = true
                applyMainBrightness(want)
            }
            return
        } else {
            val lp = v.layoutParams as WindowManager.LayoutParams
            if (lp.screenBrightness != want) {
                logBrightness(want)
                lp.screenBrightness = want
                v.visibility =
                    if (want == WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE) {
                        View.GONE
                    } else {
                        View.VISIBLE
                    }
                windowManager.updateViewLayout(v, lp)
            }
        }
    }

    /** Set when the overlay window cannot be created (falls back to the main window). */
    private var dimOverlayBroken = false

    /**
     * DIM1c: true while an override lives on the MAIN window only because
     * the activity window was not attached when the want arrived (token
     * null). A [panelHandoff] is then posted; it moves the CURRENT want to
     * the panel and resets the main window, so exactly one route carries
     * the override once the window is up. This is NOT the broken latch.
     */
    private var dimPendingPanel = false

    private val panelHandoff = Runnable { handoffDimToPanel() }

    private fun handoffDimToPanel() {
        if (!dimPendingPanel) return
        if (isFinishing || isDestroyed) {
            dimPendingPanel = false
            return
        }
        if (panelToken() == null) {
            // dispatched before the token existed (shouldn't happen: decor
            // posts run AT attach) — wait for the next loop, don't latch.
            window.decorView.post(panelHandoff)
            return
        }
        val want = dimmer.brightness()
            ?: WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE
        applyOverlayBrightness(want) // builds the panel (or cancels cleanly)
        dimPendingPanel = false
        if (dimOverlay != null) {
            // the panel took it: the main window goes back to the system
            // so only the panel carries the override from here on.
            applyMainBrightness(WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE)
        }
    }

    /**
     * DIM1c test seam: the panel token source. Production reads the live
     * decor token (null until the window is attached); a Robolectric test
     * overrides it to reproduce the pre-attach state after setup() has
     * already attached the activity.
     */
    internal var panelTokenOverride: (() -> android.os.IBinder?)? = null

    private fun panelToken(): android.os.IBinder? {
        val o = panelTokenOverride
        return if (o != null) o() else window.decorView.windowToken
    }

    /** One interaction: undims (when dimmed), restarts the timer, logs. */
    private fun noteDimActivity(reason: dev.riko.companion.kiosk.ScreenDimmer.WakeReason) =
        applyKioskBrightness(dimmer.activity(reason))

    /** Clip source → wake reason for the dimmer (vad/ptt/wake clips). */
    private fun dimReasonForClip(source: String) = when (source) {
        "vad" -> dev.riko.companion.kiosk.ScreenDimmer.WakeReason.VAD
        "wake", "wake_follow" -> dev.riko.companion.kiosk.ScreenDimmer.WakeReason.WAKE
        else -> dev.riko.companion.kiosk.ScreenDimmer.WakeReason.PTT
    }

    /**
     * Re-read Settings > Kiosk dim rows (main thread). Called from onStart
     * and live from the Settings rows via [dimSettingsChanged] — the kiosk
     * applies a change without a restart.
     */
    private fun syncDimSettings() =
        applyKioskBrightness(
            dimmer.configure(
                Riko.settings.dimAfterMinutes * 60_000L,
                Riko.settings.dimBrightnessPct,
            ),
        )

    /** Settings > Kiosk edited the dim rows while the kiosk sits behind. */
    fun dimSettingsChanged() {
        runOnUiThread { syncDimSettings() }
    }

    /**
     * DEBUG-BUILD entry (src/debug's DebugDimReceiver): a short dim timeout
     * (seconds) IN MEMORY ONLY — never persisted; the next onStart or dim
     * Settings row restores the stored value.
     */
    fun debugSetDimTimeout(seconds: Long) {
        runOnUiThread {
            applyKioskBrightness(dimmer.setAfterMs(seconds * 1000L))
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        live = this   // MEM1: process-wide seam (debug injector, reclaim gate)
        dev.riko.companion.core.Diag.event(
            "app",
            "start mode=${Riko.settings.listenMode} avatar=${Riko.settings.avatarSide} " +
                "bubble=${Riko.settings.speechBubble}",
        )
        session = KioskSession(this, this)
        binding = ActivityKioskBinding.inflate(layoutInflater)
        setContentView(binding.root)

        applyLockScreenFlags()
        // UI2: the kiosk keeps its own orientation (default landscape on
        // naturally-landscape panels like the Show) — a stray system
        // auto-rotate can no longer spin the dashboard under her.
        dev.riko.companion.core.ScreenOrientation.applyTo(this)
        if (Riko.settings.keepScreenOn) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }

        setupPager()
        setupAvatarPane()
        applyAvatarPane()
        wireBottomStrip()
        // A4: when the strip relayouts (long reply grows the bubble and moves
        // the chips down), the pane must re-measure its reach.
        binding.bottomStrip.addOnLayoutChangeListener { _, _, top, _, bottom, _, oldTop, _, oldBottom ->
            if (top != oldTop || bottom != oldBottom) applyPaneReach()
        }
        // A4: the photo-frame page's hooks (night blanking + the A5 idle
        // screen entry point). Listeners live on FrameController so the frame
        // page never needs a reference to the shell.
        FrameController.blankListener = { on -> applyFrameBlank(on) }
        FrameController.idleListener = { on -> applyFrameIdleScreen(on) }
        binding.gearBtn.setOnClickListener { openSettingsFromLongPress() }
        // HOME app: a back press must never close the kiosk.
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() = Unit
            },
        )

        requestMicIfNeeded()
        requestCameraIfNeeded()
    }

    override fun onStart() {
        super.onStart()
        resumedTop = true   // MEM1: reclaim gate — Riko is the front screen
        applyLockScreenFlags()
        // UI2: re-assert our orientation every time the kiosk comes back
        // (also picks up a Settings > Kiosk change made while we were away).
        dev.riko.companion.core.ScreenOrientation.applyTo(this)
        applyAvatarPane()
        showDance?.evaluate()  // MA6b: Settings > Music dance switch/BPM may have changed
        applyListenMode()   // (re)build the A2 controller for the current mode
        // T2 mic revive: Android 11's while-in-use mic rule feeds the frozen
        // AudioRecord pure digital zeros once another app came to the front
        // (TIDAL hand-off, Aurora, …) and the stream STAYS at zeros when we
        // return — one rate-limited reopen of the recorder heals it.
        if (micRevive.onResume()) reviveMic("resume after background")
        session.start(lifecycleScope)
        updateFrameVisibility()
        refreshPagesIfNeeded()
        updateDashboardVisibility()
        startPresence()
        // DIM1: pick up Settings > Kiosk dim changes made while we were away
        // and start the inactivity timer FROM the return (the tick loop is
        // re-posted by startPresence(); onStop already removed it).
        syncDimSettings()
        applyKioskBrightness(dimmer.resume())
    }

    override fun onStop() {
        super.onStop()
        resumedTop = false  // MEM1: something else owns the screen now
        micRevive.onBackgrounded()   // T2: our AudioRecord may freeze at zeros
        // A4 memory rule: hidden ≠ decodes (docs/ANDROID.md "Photo frame").
        FrameController.frameVisible = false
        // A6: no page visible → no dashboard poll either.
        updateDashboardVisibility()
        // A5: screen truly off / settings on top → release the presence camera.
        presenceHandler.removeCallbacks(presenceTicker)
        presence?.onActivityStop()
        if (isFinishing) session.stop() // clean exit → DELETE /api/clients/<id>
    }

    override fun onDestroy() {
        presenceHandler.removeCallbacks(presenceTicker)
        presence = null
        if (live === this) live = null
        session.stop()
        listen?.stop()
        listen = null
        showDance?.detach()
        showDance = null
        avatarView?.release()
        avatarView = null
        Riko.player.stop()
        FrameController.blankListener = null
        FrameController.idleListener = null
        FrameController.frameVisible = false
        // DIM1b: release the brightness panel with its parent window.
        dimOverlay?.let {
            runCatching { windowManager.removeView(it) }
        }
        dimOverlay = null
        super.onDestroy()
    }

    // ── kiosk window mechanics ──────────────────────────────

    private fun applyLockScreenFlags() {
        if (!Riko.settings.showOverLock) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
                setShowWhenLocked(false)
                setTurnScreenOn(false)
            }
            return
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        } else {
            // API 26: the manifest attributes don't exist — window flags do.
            @Suppress("DEPRECATION")
            window.addFlags(
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                    WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON or
                    WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD,
            )
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) enterImmersive()
    }

    private fun enterImmersive() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            window.insetsController?.let {
                it.hide(android.view.WindowInsets.Type.systemBars())
                it.systemBarsBehavior =
                    android.view.WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            }
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                    or View.SYSTEM_UI_FLAG_FULLSCREEN
                    or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                    or View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                )
        }
    }

    // ── pager + pages ───────────────────────────────────────

    /** One page-change callback for the activity's lifetime: setupPager()
     *  runs again on every page-list rebuild, and ViewPager2 keeps
     *  callbacks across adapter swaps (re-registering stacked duplicates). */
    private val pageChange = object : ViewPager2.OnPageChangeCallback() {
        override fun onPageSelected(position: Int) {
            updateDots(position)
            val id = pagerPages.getOrNull(position)?.id
            framePageCurrent = id == "frame"
            updateFrameVisibility()
            // A6: the dashboard page id drives which page may poll.
            dashboardPageCurrent = id?.removePrefix("dashboard")?.toIntOrNull() ?: -1
            currentPageId = id.orEmpty() // MA3: generic page gate
        }
    }

    private fun setupPager() {
        pagerPages = PageRegistry.pages
        binding.pager.adapter = PageAdapter()
        binding.pager.unregisterOnPageChangeCallback(pageChange)
        binding.pager.registerOnPageChangeCallback(pageChange)
        updateDots(0)
    }

    /** Snapshot of the page list for the adapter (A6: page count is a setting). */
    internal var pagerPages = PageRegistry.pages

    /** A6: re-snapshot when Settings changed the dashboard page count.
     *  A6c: a pane-side flip also rebuilds the pages — dashboard pages
     *  reserve the mic corner on their bottom row and the frame page flips
     *  its idle-screen button, both read `avatar_side` at build time. */
    private var lastGridSide = ""

    private fun refreshPagesIfNeeded() {
        val side = Riko.settings.avatarSide
        if (PageRegistry.pages.size != pagerPages.size || side != lastGridSide) {
            binding.pager.setCurrentItem(0, false)
            setupPager()
        }
        lastGridSide = side
    }

    // ── A4 photo frame hooks ────────────────────────────────

    private var framePageCurrent = false

    /** A6: which dashboard page (1-based) is currently selected, -1 = none. */
    private var dashboardPageCurrent = -1

    /** MA3: the selected page's id (pageVisible). */
    private var currentPageId = ""

    /** The frame page decodes only when visible: current page AND started. */
    private fun updateFrameVisibility() {
        FrameController.frameVisible = framePageCurrent && lifecycle.currentState
            .isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)
    }

    /** A6: the same rule for the dashboard poll (hidden page → no polling). */
    private fun updateDashboardVisibility() {
        // DB3 device finding (screen off/on on the Show): the androidx
        // lifecycle registry is advanced by ReportFragment's fragment
        // callbacks and LAGS the framework during wake-up — onStart() ran
        // while it still read CREATED, this computed -1, nothing called it
        // again after the registry caught up, and the dashboard gate (ticker
        // + poll) stayed shut forever. A -1 from a stale-low registry only
        // ever sticks (a false 1 is harmless here: dashboardVisible() ANDs
        // the registry at use time, so a hidden page never polls), so a call
        // that arrives while the gate is already closed treats "we are in a
        // start path" as true — every real caller during STARTED/RESUMED or
        // the lagged wake-up computes the page id.
        val started = lifecycle.currentState
            .isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED) ||
            (dashboardPageCurrent < 0 && !isFinishing && !isDestroyed)
        dashboardPageCurrent = if (started) {
            pagerPages.getOrNull(binding.pager.currentItem)?.id
                ?.removePrefix("dashboard")?.toIntOrNull() ?: -1
        } else {
            -1
        }
    }

    /**
     * Night blanking (PhotoFrame sleep_*): black overlay + brightness off.
     * DIM1: the blank is an INPUT to the dimmer — [applyKioskBrightness]
     * stays the one writer of screenBrightness (blank > dim > system), and
     * when the blank ends the dimmer's own state is re-applied.
     */
    private fun applyFrameBlank(on: Boolean) {
        binding.nightOverlay.visibility = if (on) View.VISIBLE else View.GONE
        applyKioskBrightness(dimmer.setNightBlank(on))
    }

    /**
     * A5 entry point (docs/ANDROID.md Presence): the frame runs fullscreen
     * as the idle screen — pane and bottom strip out of the way. Any touch
     * (dispatchTouchEvent) hands control back to the normal kiosk.
     */
    private fun applyFrameIdleScreen(on: Boolean) {
        if (on) {
            binding.pager.setCurrentItem(
                PageRegistry.pages.indexOfFirst { it.id == "frame" }.coerceAtLeast(0),
                false,
            )
            binding.avatarPane.visibility = View.GONE
            binding.bottomStrip.visibility = View.GONE
            // A6c: the mic floats inside the content column now — the idle
            // full-screen frame hides it explicitly (the photo owns the screen).
            binding.micBtn.visibility = View.GONE
        } else {
            binding.bottomStrip.visibility = View.VISIBLE
            binding.micBtn.visibility = View.VISIBLE
            applyAvatarPane()
            binding.avatarPane.post { applyPaneReach() }
        }
    }

    override fun showFrameAsIdleScreen() {
        FrameController.applyIdleScreen(true)
    }

    /** Any touch: wake a blanked/dimmed screen, or leave the idle screen (consume). */
    override fun dispatchTouchEvent(ev: MotionEvent): Boolean {
        if (ev.actionMasked == MotionEvent.ACTION_DOWN) {
            presence?.onTouch() // A5: any touch is presence; may un-idle via effects
            // DIM1: every touch restarts the inactivity timer; a touch that
            // wakes a dimmed screen is CONSUMED — it must not press a tile
            // or the avatar (the owner taps again deliberately, awake).
            val wokeDim = dimmer.dimmed
            applyKioskBrightness(dimmer.activity(WakeReason.TOUCH))
            if (FrameController.blanked) {
                FrameController.requestBlank(false)
                return true
            }
            if (FrameController.idleScreen) {
                FrameController.applyIdleScreen(false)
                return true
            }
            if (wokeDim) return true
            // TL1 (owner: no way to stop her talking): while a clip plays, a
            // tap ON the avatar pane stops the playback (and the bubble) and
            // is consumed — it never starts a turn. With nothing playing the
            // tap keeps its old route. A tap that just woke a DIMMED screen
            // was consumed above, so on a dim screen: first tap wakes, second
            // tap stops — that is intended.
            if (stopSpeakingOnAvatarTap(ev)) return true
        }
        return super.dispatchTouchEvent(ev)
    }

    /**
     * TL1: eat an ACTION_DOWN on the visible avatar pane and cut her current
     * clip. False = the tap belongs to whatever is under it (unchanged path).
     */
    private fun stopSpeakingOnAvatarTap(ev: MotionEvent): Boolean {
        if (!::session.isInitialized || !::binding.isInitialized) return false
        if (!session.isSpeaking()) return false
        val pane = binding.avatarPane
        if (pane.visibility != View.VISIBLE || pane.width == 0 || pane.height == 0) return false
        val loc = IntArray(2)
        pane.getLocationInWindow(loc)
        val inside = ev.x >= loc[0] && ev.x < loc[0] + pane.width &&
            ev.y >= loc[1] && ev.y < loc[1] + pane.height
        if (!inside) return false
        if (!session.stopSpeaking()) return false
        clearBubbleNow() // "stop her (and the bubble)" — now, not 6 s later
        Diag.event("tl1", "avatar tap stopped her clip")
        return true
    }

    private fun updateDots(selected: Int) {
        val row = binding.pageDots
        if (row.childCount != PageRegistry.pages.size) {
            row.removeAllViews()
            PageRegistry.pages.forEach {
                val dot = View(this)
                val size = (8 * resources.displayMetrics.density).toInt()
                val params = android.widget.LinearLayout.LayoutParams(size, size)
                val margin = (6 * resources.displayMetrics.density).toInt()
                params.marginStart = margin
                params.marginEnd = margin
                dot.layoutParams = params
                dot.background = ContextCompat.getDrawable(this, R.drawable.dot_indicator)
                row.addView(dot)
            }
        }
        for (i in 0 until row.childCount) row.getChildAt(i).isSelected = i == selected
    }

    private inner class PageAdapter : androidx.recyclerview.widget.RecyclerView.Adapter<PageVH>() {
        override fun onCreateViewHolder(parent: android.view.ViewGroup, viewType: Int): PageVH {
            val page = pagerPages[viewType].factory(
                parent.context, this@KioskActivity, parent,
            )
            // Belt and braces: ViewPager2 throws IllegalStateException on attach
            // for any page that is not MATCH_PARENT x MATCH_PARENT (a null parent
            // inflate loses the XML LayoutParams → crash on every launch).
            // Forcing the params here makes ANY future registered page safe.
            page.layoutParams = androidx.recyclerview.widget.RecyclerView.LayoutParams(
                android.view.ViewGroup.LayoutParams.MATCH_PARENT,
                android.view.ViewGroup.LayoutParams.MATCH_PARENT,
            )
            return PageVH(page)
        }

        override fun onBindViewHolder(holder: PageVH, position: Int) {
            // Pages build themselves in the factory; nothing to rebind in A1.
        }

        override fun getItemCount() = pagerPages.size
        override fun getItemViewType(position: Int) = position
    }

    private class PageVH(view: View) : androidx.recyclerview.widget.RecyclerView.ViewHolder(view)

    // ── avatar pane (A3: the shared client page in ONE WebView) ──

    private fun setupAvatarPane() {
        avatarView = AvatarPane(
            applicationContext,
            AvatarPane.Views(
                binding.avatarPane,
                binding.avatarNamePanel,
                binding.avatarPersonaName,
                binding.avatarPortrait,
                binding.avatarWebHost,
            ),
            object : AvatarPane.Bridge {
                override fun hubConfigured(): Boolean = Riko.settings.hubUrl.isNotEmpty()
                override fun hub(): HubClient =
                    HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }

                override fun onBodyChanged(actions: List<String>, expressions: List<String>) {
                    // the hub prompt learns her real gesture library on the
                    // next registration (docs/API.md body field)
                    session.refreshNow()
                }

                override fun onSayFromPage(text: String) = session.sayFromPage(text)
            },
        )
        avatarView?.setPersona(personaId, personaVersion, personaName)
        // MA6b: the in-app MA player's state drives the dance verdict; the
        // pane forwards it to the page (and re-sends it on every page load).
        showDance?.detach()
        showDance = dev.riko.companion.music.ShowDance(
            dev.riko.companion.music.InAppNowPlaying.shared,
            enabled = { Riko.settings.danceOn },
            bpm = { Riko.settings.danceBpm },
            sink = { v -> avatarView?.setDance(v) },
        ).also { it.attach() }
    }

    private fun applyAvatarPane() {
        val side = Riko.settings.avatarSide
        val pane = binding.avatarPane
        val row = binding.contentRow
        applyMicCorner(side)
        if (side == AppSettings.AVATAR_OFF) {
            pane.visibility = View.GONE
            avatarView?.onSideChanged(AppSettings.AVATAR_OFF)
            return
        }
        pane.visibility = View.VISIBLE
        if (row.indexOfChild(pane) != (if (side == AppSettings.AVATAR_RIGHT) 1 else 0)) {
            row.removeView(pane)
            row.addView(pane, if (side == AppSettings.AVATAR_RIGHT) 1 else 0)
        }
        // Pane width = avatar_width_pct of the screen (layout contract).
        val pct = Riko.settings.avatarWidthPct
        val width = binding.root.width.let { if (it > 0) it else resources.displayMetrics.widthPixels }
        val lp = pane.layoutParams
        lp.width = width * pct / 100
        pane.layoutParams = lp
        binding.avatarPersonaName.text = personaName.ifEmpty { getString(R.string.avatar_frame_hint) }
        avatarView?.onSideChanged(side)
        pane.post { applyPaneReach() }
    }

    /**
     * A6c (owner review of the A6b device screenshots): the mic and the
     * gear live on the CONTENT side, never over the pane. UI2 (owner ask
     * 1 Dec): the mic now floats in the SCREEN's outer bottom corner
     * (root FrameLayout, 8 dp from the bottom and side edges — "lower it"),
     * still FOLLOWING the side: pane left/off → the screen's right corner,
     * pane right → mirrored to the left (a fixed bottom-right mic once sat
     * on her feet). The gear flips to the opposite end of the dots row, so
     * the page dots stay centred between the gear and the mic footprint
     * (mirrored with the side). The mic's band now overlaps the bottom
     * strip's outer edge, so the strip keeps a 112 dp
     * (8 margin + 96 mic + 8 clearance) padding on the mic's side: her
     * last line and the status chips never slide under it.
     */
    private fun applyMicCorner(side: String) {
        val micRight = side != AppSettings.AVATAR_RIGHT
        val micLp = binding.micBtn.layoutParams as android.widget.FrameLayout.LayoutParams
        val gravity = android.view.Gravity.BOTTOM or
            (if (micRight) android.view.Gravity.END else android.view.Gravity.START)
        if (micLp.gravity != gravity) {
            micLp.gravity = gravity
            binding.micBtn.layoutParams = micLp
        }
        // UI2: reserve the mic's screen-corner footprint inside the strip.
        val dp = resources.displayMetrics.density
        val base = (12 * dp).toInt()
        val reserve = (112 * dp).toInt()
        val strip = binding.bottomStrip
        val padStart = if (micRight) base else reserve
        val padEnd = if (micRight) reserve else base
        if (strip.paddingStart != padStart || strip.paddingEnd != padEnd) {
            strip.setPaddingRelative(
                padStart, strip.paddingTop, padEnd, strip.paddingBottom,
            )
        }
        val bar = binding.dotsBar
        val gear = binding.gearBtn
        val micSpace = binding.micSpace
        if ((bar.indexOfChild(gear) == 0) == micRight) return
        bar.removeView(gear)
        bar.removeView(micSpace)
        if (micRight) {
            bar.addView(gear, 0)
            bar.addView(micSpace, 2)
        } else {
            bar.addView(micSpace, 0)
            bar.addView(gear, 2)
        }
    }

    /**
     * A4 layout contract (owner device review, 28 Nov): the pane is a
     * FULL-height column — it must reach down to just above the status-chip
     * row, not stop at the pages row (on the 960x480 Show it ended ~90 px
     * above the chips). A negative bottom margin extends the pane over the
     * bottom strip; clipChildren=false lets it draw there. A6c: the dots,
     * gear and mic moved INTO the content column beside her column, so
     * nothing but the bubble/chip block can ever cover her (dots may graze
     * her lower edge where the column overlaps the strip — never the other
     * way). Re-applied whenever the strip relayouts (a long reply grows
     * the bubble and pushes the chips down).
     */
    fun applyPaneReach() {
        val pane = binding.avatarPane
        if (pane.visibility != View.VISIBLE) return
        val chipRow = binding.chipRow
        if (!chipRow.isLaidOut || !binding.contentRow.isLaidOut) {
            binding.root.post { applyPaneReach() }
            return
        }
        val gap = (4 * resources.displayMetrics.density).toInt()
        val chipLoc = IntArray(2).also { chipRow.getLocationInWindow(it) }
        val rowLoc = IntArray(2).also { binding.contentRow.getLocationInWindow(it) }
        val rowBottom = rowLoc[1] + binding.contentRow.height
        val extra = (chipLoc[1] - rowBottom - gap).coerceAtLeast(0)
        val lp = pane.layoutParams as android.widget.LinearLayout.LayoutParams
        if (lp.bottomMargin != -extra) {
            lp.bottomMargin = -extra
            pane.layoutParams = lp
        }
    }

    // ── bottom strip: bubble, chip, hold-to-talk ────────────

    /**
     * A2: (re)build the listen controller after a Settings change. The old
     * controller is stopped FIRST — its stop() joins the mic reader thread
     * and releases AudioRecord, so the new one never opens a second stream.
     * The Silero model load runs off the main thread and a generation
     * counter drops it if the user changed the mode again meanwhile.
     */
    /**
     * T2: T2 mic-reopen decision gate (see listen/MicRevive). The heal log
     * line `[mic] reopened after background (was silent Xs)` is written by
     * the controller when real samples return through the reopened stream.
     */
    private val micRevive = dev.riko.companion.listen.MicRevive()

    /**
     * T2 mic revive: reopen the possibly-frozen AudioRecord in place (the
     * controller + models stay warm). If the reopen itself dies, fall back
     * to the full controller rebuild.
     */
    private fun reviveMic(reason: String) {
        val l = listen as? dev.riko.companion.listen.AlwaysListenController ?: return
        try {
            l.reopenStream()
            dev.riko.companion.core.Diag.event("mic", "revive requested ($reason)")
        } catch (e: Exception) {
            dev.riko.companion.core.Diag.event(
                "mic", "revive failed ($reason): ${e.message} — rebuilding controller")
            applyListenMode(force = true)
        }
    }

    private fun applyListenMode(force: Boolean = false) {
        val mode = if (micDead) ListenMode.PUSH_TO_TALK
        else ListenPolicy.effectiveMode(Riko.settings.listenMode)
        if (!force && listen?.mode == mode) return
        dev.riko.companion.core.Diag.event(
            "listen",
            "mode change -> $mode (setting=${Riko.settings.listenMode} micDead=$micDead force=$force)",
        )
        listen?.stop()
        listen = null
        session.wakeActive = false
        listenGen++
        if (mode == ListenMode.PUSH_TO_TALK) return
        if (!micGranted) return   // permission callback calls this again
        val cfg = VadConfig(
            threshold = Riko.settings.vadThreshold.toDouble(),
            silenceMs = Riko.settings.vadSilenceMs.toDouble(),
        )
        val gen = listenGen
        val wakeLoaded = java.util.concurrent.atomic.AtomicBoolean(false)
        kotlin.concurrent.thread(name = "riko-vad-load") {
            val built: ListenController? = try {
                val model = assets.open("vad/silero_vad_v6.onnx").use { it.readBytes() }
                // A7: in wake_word mode also load the openWakeWord front end
                // + per-persona heads (files dir cache; text gate fallback
                // when none loaded). All of it runs on the reader thread.
                val wake = if (mode == ListenMode.WAKE_WORD) buildWakePipeline() else null
                wakeLoaded.set(wake != null)
                AlwaysListenController(
                    mode, AudioFrameSource(),
                    SileroVad.create(model), cfg, listenCallback,
                    wake = wake,
                    followUpOpen = { session.followUpOpen() },
                )
            } catch (e: Exception) {
                android.util.Log.w("Riko", "VAD load failed: ${e.message}")
                null
            }
            binding.root.post {
                if (gen != listenGen) {
                    built?.stop()   // mode changed while loading: drop it
                    dev.riko.companion.core.Diag.event("listen", "controller dropped: mode changed during load")
                    return@post
                }
                if (built == null) {
                    // AudioRecord/model dead: push-to-talk with one message
                    micDead = true
                    dev.riko.companion.core.Diag.event("listen", "build failed — falling back to push-to-talk")
                    binding.chip.text = getString(R.string.chip_mic_unavailable)
                    return@post
                }
                listen = try {
                    built.start()
                    built
                } catch (e: Exception) {
                    micDead = true
                    dev.riko.companion.core.Diag.event("listen", "start failed: ${e.javaClass.simpleName}")
                    binding.chip.text = getString(R.string.chip_mic_unavailable)
                    null
                }
                session.wakeActive = listen != null && wakeLoaded.get()
                dev.riko.companion.core.Diag.event(
                    "listen",
                    "controller up mode=$mode wakeActive=${session.wakeActive} micDead=$micDead",
                )
            }
        }
    }

    /**
     * A7: front end (APK assets, Apache-2.0 openWakeWord) + per-persona
     * heads (hub → files dir cache; the pretrained openWakeWord heads are
     * CC BY-NC-SA and never ship). Null = no head anywhere → the caller
     * keeps the A2 text name gate. A corrupt cached head is dropped with one
     * log line and the persona falls back to the text gate (docs/ANDROID.md).
     */
    private fun buildWakePipeline(): WakePipeline? = try {
        val front = OwwFrontEnd.create(
            assets.open("wakeword/melspectrogram.onnx").use { it.readBytes() },
            assets.open("wakeword/embedding_model.onnx").use { it.readBytes() },
        )
        val store = WakeWordStore(java.io.File(filesDir, "wakeword"))
        val hub = HubClient(Riko.settings.hubUrl) { Riko.secure.hubKey }
        val personas = if (hub.configured) try { hub.personas() } catch (e: Exception) {
            android.util.Log.w("Riko", "wakeword sync skipped: ${e.message}"); emptyList()
        } else emptyList()
        val advertised = personas.filter { it.wakeword != null }
            .map { WakeWordStore.Advertised(it.id, it.wakeword!!.phrase, it.wakeword!!.version) }
        val heads = store.sync(advertised) { id, etag ->
            val r = hub.fetchWakewordHead(id, etag)
            WakeWordStore.HubFetch(r.status, r.etag, r.bytes)
        }
        // A7b: the threshold travels with the head (wakeword.threshold); the
        // Settings sensitivity slider offsets from whichever base applies.
        val offset = Riko.settings.wakeSensitivity
        val fallback = Riko.settings.wakeThreshold
        val headThresholds = personas.filter { it.wakeword?.threshold != null }
            .associate { it.id to WakeDetector.effectiveThreshold(it.wakeword!!.threshold, fallback, offset) }
        val loaded = ArrayList<OwwHead>()
        for ((personaId, head) in heads.toSortedMap()) {
            if (head.manual && !dev.riko.companion.BuildConfig.DEBUG) continue
            try {
                loaded += OwwHead.create(personaId, head.file.readBytes())
            } catch (e: Exception) {
                store.invalidate(personaId, e.message ?: "load failed")
            }
        }
        if (loaded.isEmpty()) {
            front.close()
            android.util.Log.i("Riko", "wake_word mode: no persona heads — text name gate fallback")
            dev.riko.companion.core.Diag.event("wake", "pipeline: no persona heads — text name gate fallback")
            null
        } else {
            android.util.Log.i("Riko", "wake pipeline: ${loaded.joinToString { it.personaId }}")
            dev.riko.companion.core.Diag.event(
                "wake",
                "pipeline start heads=[${loaded.joinToString { it.personaId }}] " +
                    "thresholds=[${headThresholds.entries.joinToString { "${it.key}=${it.value}" }}] " +
                    "fallback=${WakeDetector.effectiveThreshold(null, fallback, offset)}",
            )
            val detector = WakeDetector(
                loaded.map { it.personaId },
                threshold = WakeDetector.effectiveThreshold(null, fallback, offset),
                thresholds = headThresholds,
            )
            // A7f: every above-threshold score that does NOT fire writes one
            // rate-limited diag line explaining itself (patience / refractory
            // / warm-up — the owner's "max 0.70/0.52 but no fire" window).
            detector.onSuppression = { personaId, score, reason ->
                dev.riko.companion.core.Diag.event(
                    "wake",
                    "fire suppressed: $reason persona=$personaId score=%.2f".format(score),
                )
            }
            // A7e: ONE summary line per gated window (max head score vs the
            // threshold in force, whatever the value) so a missed "hey
            // <name>" leaves evidence. The optional WAV store is opt-in
            // (Settings > Voice, default OFF) and local-only — never uploaded.
            val window = WakeWindow(loaded.map { it.personaId }, detector::thresholdFor)
            val clipDir = java.io.File(filesDir, "diag/wake")
            // A7g: a window that CONTAINED a head fire is parked until the
            // session's ASR-name verdict, then stored tagged accepted/rejected
            // (hard negatives for retraining). Unfired windows store untagged.
            wakeClipTagger = dev.riko.companion.listen.WakeClipTagger(
                dev.riko.companion.listen.WakeClipStore(clipDir),
                saveEnabled = { Riko.settings.wakeSaveClips },
            )
            window.onClose = { summary, pcm ->
                dev.riko.companion.core.Diag.event("wake", summary.line())
                if (Riko.settings.wakeSaveClips && pcm.isNotEmpty()) {
                    if (summary.firePersona != null) {
                        wakeClipTagger?.onFireWindow(summary, pcm)
                    } else {
                        val f = WakeClipStore(clipDir)
                            .save(pcm, summary, System.currentTimeMillis())
                        if (f == null) android.util.Log.w("Riko", "wake clip save failed")
                    }
                }
            }
            createWakePipeline(front, loaded, detector, window = window)
        }
    } catch (e: Exception) {
        android.util.Log.w("Riko", "wake pipeline load failed: ${e.message}")
        null
    }

    private val listenCallback = object : ListenController.Callback {
        override fun onSpeechStart() {
            // A5: VAD heard a human start talking — presence wake (reader
            // thread -> main). UX1 latency: a turn is coming, warm the hub
            // (debounced per source inside KioskSession, fire-and-forget).
            binding.root.post { presence?.onSpeech(); session.prewarm("vad") }
        }

        override fun onClip(pcm16: ByteArray, source: String, voicedSeconds: Double, meanProb: Double) {
            // vad clips: KioskSession filters on evidence before any status;
            // ptt taps keep their chips (source decides, never the mode)
            binding.root.post { presence?.onSpeech() }
            // DIM1: a submitted voice clip wakes/restarts the dimmer.
            binding.root.post { noteDimActivity(dimReasonForClip(source)) }
            session.submitClip(pcm16, source, voicedSeconds, meanProb)
        }

        override fun onClip(pcm16: ByteArray, source: String) {
            binding.root.post { presence?.onSpeech() }
            binding.root.post { noteDimActivity(dimReasonForClip(source)) }
            session.submitClip(pcm16, source)
        }

        override fun onMicError(message: String) {
            binding.root.post {
                if (micDead) return@post
                micDead = true
                applyListenMode()   // rebuild on push-to-talk
                binding.chip.text = getString(R.string.chip_mic_unavailable)
            }
        }

        override fun onMutedChanged(muted: Boolean) {
            binding.root.post {
                binding.micMutedChip.visibility = if (muted) View.VISIBLE else View.GONE
                // T2 mic revive: a zero-stream while Riko is in front is
                // indistinguishable from a hardware mute by samples alone,
                // so just try one rate-limited reopen (MicRevive >= 10 s).
                if (muted && !micDead && micGranted &&
                    lifecycle.currentState.isAtLeast(
                        androidx.lifecycle.Lifecycle.State.RESUMED) &&
                    micRevive.onSilence()
                ) reviveMic("digital silence while resumed")
            }
        }

        override fun onWake(personaId: String, score: Float) {
            // A7 (reader thread): a persona's head fired. MEM1: the session
            // only RECORDS the fire here (persona + score for the A7g name
            // check) — no persona switch, no avatar reload, no controller
            // rebuild, no prewarm of another persona — until the ASR
            // transcript verified the name; KioskSession switches only after
            // acceptance. The armed capture runs inside the controller.
            // UX1 latency: the request follows the wake in a breath — prewarm
            // the CURRENT persona (fire and forget, never a different one).
            binding.root.post {
                session.onWakeAddressed(personaId, score)
                session.prewarm("wake")
                // DIM1: a wake fire wakes a dimmed screen (docs/ANDROID.md).
                noteDimActivity(WakeReason.WAKE)
            }
        }

        override fun onWakeNothing(personaId: String) {
            binding.root.post { showYesPrompt() }
        }
    }

    /** A7: session asks for the "yes?" response (phrase, nothing after). */
    override fun onYesPrompt() = showYesPrompt()

    /** DIM1: a timer turn she voices wakes the dim screen (owner sees it ring). */
    override fun onTimerTurnVoiced() = noteDimActivity(WakeReason.TIMER)

    /**
     * A7g: the session verdicted a wake fire (ASR transcript names her or
     * not) — the parked wake window becomes a tagged WAV in the tuning ring.
     */
    override fun onWakeVerdict(personaId: String, accepted: Boolean) {
        wakeClipTagger?.onVerdict(personaId, accepted)
    }

    /** A7g: parked fire windows between window-close and session verdict. */
    private var wakeClipTagger: dev.riko.companion.listen.WakeClipTagger? = null

    private var wakeChime: android.media.MediaPlayer? = null

    /** "yes?" bubble + short chime + listen window for the actual request. */
    private fun showYesPrompt() {
        dev.riko.companion.core.Diag.event(
            "wake",
            "yes-prompt shown + %.0f s listen window".format(
                dev.riko.companion.listen.AlwaysListenController.WAKE_LISTEN_WINDOW_MS / 1000.0,
            ),
        )
        // UX1: a wake prompt, not reply text — the Speech-bubble switch does
        // not silence it, and the page never shows it (no double bubble).
        showNativeBubble(getString(R.string.wake_yes))
        try {
            wakeChime?.release()
            wakeChime = android.media.MediaPlayer.create(this, R.raw.wake_chime)?.apply {
                setOnCompletionListener { mp -> mp.release(); if (wakeChime === mp) wakeChime = null }
                start()
            }
        } catch (e: Exception) {
            android.util.Log.w("Riko", "wake chime: ${e.message}")
        }
        listen?.allowNextUtterance(
            dev.riko.companion.listen.AlwaysListenController.WAKE_LISTEN_WINDOW_MS,
        )
    }

    private fun wireBottomStrip() {
        val mic = binding.micBtn
        mic.setOnTouchListener { v, event ->
            when (event.actionMasked) {
                android.view.MotionEvent.ACTION_DOWN -> {
                    v.performClick()
                    startHold()
                    true
                }

                android.view.MotionEvent.ACTION_UP,
                android.view.MotionEvent.ACTION_CANCEL,
                -> {
                    endHold(event.actionMasked == android.view.MotionEvent.ACTION_UP)
                    true
                }

                else -> false
            }
        }
    }

    private fun startHold() {
        if (!micGranted) return
        if (busy) {
            // A7d (owner: PTT "didn't really respond"): a press while a turn
            // is in flight used to vanish without a sound. Answer it visibly.
            binding.chip.text = getString(R.string.chip_still_thinking)
            dev.riko.companion.core.Diag.event("ptt", "press ignored — turn in flight")
            return
        }
        // UX1 latency: the press-down IS the intent to talk — warm the hub so
        // the LLM spin-up overlaps her speech (debounced in KioskSession).
        session.prewarm("ptt")
        // DIM1: a push/hold-to-talk start wakes/restarts the dimmer.
        noteDimActivity(WakeReason.PTT)
        binding.chip.text = getString(R.string.chip_listening)
        binding.micBtn.setBackgroundResource(R.drawable.bg_mic_active)
        try {
            val l = listen
            if (l != null) l.startPttTap() else recorder.start()
        } catch (e: Exception) {
            dev.riko.companion.core.Diag.event("ptt", "capture start failed: ${e.javaClass.simpleName}")
            binding.chip.text = getString(R.string.chip_mic_muted)
        }
    }

    private fun endHold(submit: Boolean) {
        binding.micBtn.setBackgroundResource(R.drawable.bg_mic)
        if (!micGranted) return
        val l = listen
        if (l != null) {
            // hold-to-talk taps the always-listen stream (one mic owner); its
            // clip is source="ptt": never gated, keeps its chips.
            // A7d: ALWAYS stop the tap first (it used to return early while
            // busy, leaving pttTapping latched and the buffer growing).
            val pcm = l.stopPttTap()
            if (!submit) return
            if (busy) {
                binding.chip.text = getString(R.string.chip_still_thinking)
                dev.riko.companion.core.Diag.event("ptt", "release dropped — turn in flight")
                return
            }
            session.submitClip(pcm, source = "ptt")
            return
        }
        recorder.stop()
        if (!submit) return
        if (busy) {
            binding.chip.text = getString(R.string.chip_still_thinking)
            dev.riko.companion.core.Diag.event("ptt", "release dropped — turn in flight")
            return
        }
        session.submitClip(recorder.pendingPcm, source = "ptt")
    }

    private fun requestMicIfNeeded() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
            == PackageManager.PERMISSION_GRANTED
        ) {
            micGranted = true
            return
        }
        if (shouldShowRequestPermissionRationale(Manifest.permission.RECORD_AUDIO)) {
            binding.chip.text = getString(R.string.mic_rationale)
        }
        androidx.core.app.ActivityCompat.requestPermissions(
            this, arrayOf(Manifest.permission.RECORD_AUDIO), REQ_MIC,
        )
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_CAMERA) {
            cameraGranted = grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED
            if (!cameraGranted) {
                binding.chip.text = getString(R.string.camera_denied)
            }
            return
        }
        if (requestCode == REQ_MIC) {
            micGranted = grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED
            if (!micGranted) {
                binding.chip.text = getString(R.string.mic_denied)
            } else {
                applyListenMode()   // always/wake can finally open the mic
            }
        }
    }

    // ── Settings entry (long-press / gear, PIN first) ───────

    override fun openSettingsFromLongPress() {
        val pin = Riko.settings.pinHash
        if (pin.isEmpty()) {
            openSettings()
            return
        }
        val input = android.widget.EditText(this).apply {
            inputType = android.text.InputType.TYPE_CLASS_NUMBER or
                android.text.InputType.TYPE_NUMBER_VARIATION_PASSWORD
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.pin_prompt)
            .setView(input)
            .setPositiveButton(android.R.string.ok) { _, _ ->
                if (PinHash.verify(input.text.toString(), pin)) {
                    openSettings()
                } else {
                    binding.chip.text = getString(R.string.pin_wrong)
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun openSettings() {
        startActivity(Intent(this, SettingsActivity::class.java))
    }

    // ── PageHost ────────────────────────────────────────────

    override fun addPersonaListener(listener: (String) -> Unit) {
        personaListeners += listener
    }

    override fun addConnectionListener(listener: (String) -> Unit) {
        connectionListeners += listener
    }

    override fun removePersonaListener(listener: (String) -> Unit) {
        personaListeners -= listener
    }

    override fun removeConnectionListener(listener: (String) -> Unit) {
        connectionListeners -= listener
    }

    /** HOME1 tests: listeners currently registered (leak check). */
    internal val statusListenerCount: Int
        get() = personaListeners.size + connectionListeners.size

    override fun currentConnection() = connection
    override fun currentPersonaName() = personaName

    /** A6: dashboard page [page] polls only while it is the visible page. */
    override fun dashboardVisible(page: Int): Boolean =
        dashboardPageCurrent == page && lifecycle.currentState
            .isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)

    /** MA3: the same rule for any page by id (Playlists). */
    override fun pageVisible(id: String): Boolean =
        (pagerPages.getOrNull(binding.pager.currentItem)?.id ?: currentPageId) == id &&
            lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)

    override fun showChip(text: String) = onChip(text)

    /** MA3: mic + gear in window coordinates (visible ones only). */
    override fun floatingChromeRects(): List<android.graphics.Rect> =
        listOf(binding.micBtn, binding.gearBtn)
            .filter { it.visibility == View.VISIBLE && it.width > 0 && it.height > 0 }
            .map { v ->
                val loc = IntArray(2).also { v.getLocationInWindow(it) }
                android.graphics.Rect(loc[0], loc[1], loc[0] + v.width, loc[1] + v.height)
            }

    // ── KioskSession.Ui (already on the main thread) ────────

    /** The one scheduled hide for the bubble (see BubbleTiming). */
    private val hideBubble = Runnable { binding.bubble.visibility = View.INVISIBLE }

    /**
     * UX1 (owner: two bubbles per reply — the strip's AND the page's): while
     * the pane is LIVE the page's own bubble is the one and only reply text;
     * the native strip bubble is the fallback display for pane off / still
     * portrait / still loading. Settings > Avatar > "Speech bubble" OFF hides
     * reply text in BOTH (voice only) — chips and the "yes?" prompt are not
     * reply text and stay.
     */
    private fun bubbleBelongsToPage(): Boolean =
        avatarView?.state == AvatarPane.State.LIVE &&
            Riko.settings.avatarSide != AppSettings.AVATAR_OFF

    override fun onBubble(text: String) {
        if (!Riko.settings.speechBubble) return // OFF: voice only
        if (bubbleBelongsToPage()) return // the page bubbles this line itself
        showNativeBubble(text)
    }

    /** The strip bubble + its text-only hide timer (see BubbleTiming). */
    private fun showNativeBubble(text: String) {
        // a new line replaces the old one immediately and re-arms the timer
        val b = binding.bubble
        b.removeCallbacks(hideBubble)
        b.text = text
        b.visibility = View.VISIBLE
        b.postDelayed(hideBubble, BubbleTiming.textOnlyDelayMs(text))
    }

    /**
     * UX1: the pane's page has taken over the line (its say event is on the
     * way) — retire the strip bubble so only the page's shows, even when the
     * line first went native during pane loading.
     */
    override fun onBubbleTakenByPage() = clearBubbleNow()

    override fun onBubbleVoiceStart() {
        // her voice is playing for this line: no text-only hide
        binding.bubble.removeCallbacks(hideBubble)
    }

    override fun onBubbleVoiceEnd() {
        val b = binding.bubble
        b.removeCallbacks(hideBubble)
        b.postDelayed(hideBubble, BubbleTiming.AFTER_VOICE_MS)
    }

    /** Persona changed: an old persona's line never sits under a new avatar. */
    private fun clearBubbleNow() {
        binding.bubble.removeCallbacks(hideBubble)
        binding.bubble.visibility = View.INVISIBLE
    }

    override fun onChip(text: String) {
        binding.chip.text = text
    }

    override fun onPersona(name: String, personaId: String) {
        val changed = personaId != this.personaId
        if (changed) clearBubbleNow()
        personaName = name
        this.personaId = personaId
        personaListeners.toList().forEach { it(name) }
        binding.avatarPersonaName.text = name.ifEmpty { getString(R.string.avatar_frame_hint) }
        avatarView?.setPersona(personaId, personaVersion, name)
        if (changed && listen != null &&
            ListenPolicy.effectiveMode(Riko.settings.listenMode) == ListenMode.WAKE_WORD
        ) {
            // A7: heads are per persona and the cache tracks the hub's
            // advertisements — rebuild the wake pipeline on the new roster.
            applyListenMode(force = true)
        }
    }

    /** A3: avatar_version arrives with the state refresh (docs/ANDROID.md). */
    override fun onPersonaVersion(version: Int) {
        personaVersion = version.toString()
        avatarView?.setPersona(personaId, personaVersion, personaName)
    }

    /**
     * A3 voice routing: her reply/greeting clips go THROUGH the page (she
     * lip-syncs, bubbles, performs the reply actions — docs/ANDROID.md)
     * whenever the pane is running: LIVE plays at once, LOADING lets
     * KioskSession's gate wait catch the page as it comes up (a greeting
     * that fires mid-load otherwise misses her mouth). Null when off /
     * loading never finished / portrait-name fallback → KioskSession keeps
     * MediaPlayer (its await fails on those states immediately).
     */
    override fun avatarPane(): AvatarPane? =
        avatarView?.takeIf {
            it.state == AvatarPane.State.LIVE || it.state == AvatarPane.State.LOADING
        }

    override fun onConnection(state: String) {
        connection = state
        Riko.settings.lastConnection = state
        connectionListeners.toList().forEach { it(state) }
    }

    /**
     * A7d busy watchdog (owner: nothing responded until an app refresh): a
     * busy flag that sticks — a page that never reports /done, a terminal
     * lost to a WebView renderer kill — kept the mic held and the PTT button
     * dead forever. If no terminal arrives within the timeout, force the
     * release (chat's own OkHttp read timeout is 300 s; audio clips are
     * bounded well below this) and say so.
     */
    private val busyTimeoutMs = 180_000L
    private val busyHandler = android.os.Handler(android.os.Looper.getMainLooper())
    private val busyWatchdog = Runnable {
        if (busy) {
            android.util.Log.w("Riko", "busy stuck %.0fs — forcing release".format(busyTimeoutMs / 1000.0))
            dev.riko.companion.core.Diag.event("turn", "busy stuck ${busyTimeoutMs}ms — forcing release")
            onBusy(false)
            binding.chip.text = getString(R.string.chip_no_answer)
            Riko.player.stop()   // a wedged clip counts as ended after the reset
        }
    }

    override fun onBusy(busy: Boolean) {
        this.busy = busy
        if (busy) {
            busyHandler.removeCallbacks(busyWatchdog)
            busyHandler.postDelayed(busyWatchdog, busyTimeoutMs)
        } else {
            busyHandler.removeCallbacks(busyWatchdog)
            binding.chip.text = getString(R.string.chip_idle)
        }
        // A2 echo rule: hold the ears while she thinks/speaks (mic stays
        // warm); onBusy(false) IS her clip's terminal (page /done or
        // MediaPlayer end) — the controller resumes after echo_tail_ms
        listen?.setHeld(busy)
        presence?.onBusy(busy) // A5: never go away while she thinks/speaks
        if (!busy) avatarView?.pushStatus("idle") // A7d: the page mirrors the shell
    }

    // ── A5 presence ─────────────────────────────────────────

    /** Built once per activity; the camera may only run while started. */
    private fun startPresence() {
        val mgr = presence ?: PresenceManager(
            Riko.settings,
            Riko.frame,
            Camera2Presence(this),
            PresenceAnalyzer(),
            permission = {
                ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
            },
            mainPost = { r -> binding.root.post { r() } },
            listener = this,
        ).also { presence = it }
        mgr.onActivityResume()
        presenceHandler.removeCallbacks(presenceTicker)
        presenceHandler.postDelayed(presenceTicker, 1_000L)
    }

    /** Runtime camera permission with a visible rationale (mic pattern). */
    private fun requestCameraIfNeeded() {
        if (!Riko.settings.presenceCameraOn) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
            == PackageManager.PERMISSION_GRANTED
        ) {
            cameraGranted = true
            return
        }
        if (shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)) {
            binding.chip.text = getString(R.string.camera_rationale)
        }
        androidx.core.app.ActivityCompat.requestPermissions(
            this, arrayOf(Manifest.permission.CAMERA), REQ_CAMERA,
        )
    }

    override fun onGreetingShown() {
        // The startup greeting starts the presence greet cooldown (persisted).
        presence?.noteGreeting()
    }

    override fun onEffects(effects: List<PresenceState.Effect>) {
        for (e in effects) when (e) {
            is PresenceState.Effect.IdleScreen -> FrameController.applyIdleScreen(e.on)
            is PresenceState.Effect.Blank -> FrameController.requestBlank(e.on)
            is PresenceState.Effect.Wake -> {
                // UX1 latency: an arrival means a turn is likely right after
                // — warm the hub before the greeting/first request lands.
                session.prewarm("presence")
                if (e.greet) {
                    presence?.noteGreeting()
                    session.greetNow()
                }
            }
            is PresenceState.Effect.CameraChip -> {
                binding.chip.text = if (e.covered) {
                    getString(R.string.chip_camera_covered)
                } else {
                    getString(R.string.chip_idle)
                }
            }
        }
        if (effects.any { it is PresenceState.Effect.Wake }) {
            // Wake = back to the dashboard (docs/ANDROID.md Presence).
            binding.pager.setCurrentItem(0, false)
        }
    }

    override fun onChip(chip: RikoChip) {
        binding.chip.text = getString(
            when (chip) {
                RikoChip.CAMERA_DENIED -> R.string.camera_denied
                RikoChip.CAMERA_BROKEN -> R.string.chip_camera_broken
            },
        )
    }

    override fun onPresenceLog(line: String) {
        android.util.Log.i("Riko.presence", line)
    }

    override fun onDebugLine(line: String?) {
        val v = binding.presenceDebug
        if (line == null) {
            if (v.visibility != android.view.View.GONE) v.visibility = android.view.View.GONE
            return
        }
        v.visibility = android.view.View.VISIBLE
        v.text = line
    }

    companion object {
        private const val REQ_MIC = 41
        private const val REQ_CAMERA = 42

        /**
         * MEM1: live kiosk shell for process-wide helpers (the debug wake
         * injector, media watchdog reclaim decisions). Set in onCreate,
         * cleared in onDestroy — a singleTask kiosk, one instance at a time.
         */
        @Volatile
        var live: KioskActivity? = null

        /** True while the kiosk UI is resumed (in front, interactive). */
        @Volatile
        var resumedTop = false
            internal set
    }

    /**
     * MEM1 debug entry (debug builds only — see src/debug's DebugWakeReceiver):
     * replay a wake fire, optionally with a synthetic transcript so the A7g
     * verdict path (accept → persona switch, reject → log only) can be
     * exercised on device while PSS is sampled. No audio, no ASR call.
     */
    /**
     * MA6b debug entry (debug builds only — src/debug's DebugDanceReceiver):
     * force the dance verdict on/off for an on-device perf measurement
     * WITHOUT playing music (the Show's MA volume is the owner's); null =
     * back to the real "her MA player is playing" verdict. The next player
     * state change also restores the real verdict.
     */
    fun debugForceDance(on: Boolean?) {
        runOnUiThread {
            if (on == null) {
                showDance?.evaluate(force = true)
            } else {
                avatarView?.setDance(
                    dev.riko.companion.music.ShowDance.Verdict(on, Riko.settings.danceBpm, "debug"),
                )
            }
        }
    }

    fun debugInjectWake(personaId: String, transcript: String?) {
        runOnUiThread {
            session.onWakeAddressed(personaId, 0.90f)
            session.prewarm("wake")
            if (transcript != null) session.debugWakeVerdict(transcript)
        }
    }
}
