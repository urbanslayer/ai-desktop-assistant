"""Riko on your desktop: a borderless, see-through window where she just hovers.

    uv run desktop.py

Keys (only while her window is focused — app-specific, and never the Super/Win
key, which belongs to your window manager). Configure them under
desktop.shortcuts in character_config.yaml; defaults:
    Enter or /               type to her (Enter sends, Esc closes)
    Space (hold)             talk, release to send (push-to-talk, your local mic)
    W                        she waves at you
    P                        next persona
    H                        hide her (the tray icon brings her back)
    L                        push-to-talk <-> always listen (hands-free VAD)
    Ctrl+Shift+Backspace     forget the chat (press again within 3 s to confirm)
    Ctrl+Q                   quit (also in the tray menu)
With the mouse:
    drag            move the window          right-drag  turn her around
    shift-drag      move her inside it       scroll      size her up/down
                                                  (the window grows with her,
                                                   feet stay put, fits the
                                                   monitor; remembered per
                                                   persona)
    Ctrl+scroll     camera close-up          dblclick    reset size + camera
                                                  (the tray has Reset size too)

Want the same from any window? Those are optional, not part of the app:
bin/riko-ctl hits her local port from a keybind or script (see its --help),
and desktop/hyprland/ ships example Hyprland binds that stay off Super too.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from typing import Callable, Optional

from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QGuiApplication,
                           QIcon, QPainter, QPixmap, QRegion)
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (QApplication, QInputDialog, QLineEdit, QMenu,
                               QSystemTrayIcon)

from riko import appstate, asr, avatar_scale, client_tools, hub_client, memdiag, memtuning, shortcuts, touch_desk
from riko import tts, viewer
from riko import roam as roam_state
from riko.config import load_config
from riko.music import oauth_local as music_oauth
from riko.music import ma_companion as music_ma
from riko.music import mpris as music_mpris
from riko.music import soloist as music_soloist
from riko.music import spotifyd as music_spotifyd
from riko.music import tidal_hifi as music_tidal
from riko.session import Session

APP_ID = "riko"  # Wayland app_id / X11 class; window rules match on these

# ── Chromium/QtWebEngine memory options (docs/CONFIG.md, desktop.webengine) ──
# QTWEBENGINE_CHROMIUM_FLAGS is read when QtWebEngine boots the engine, i.e.
# at/after QApplication creation — so it must be in the environment BEFORE
# QApplication is built (Qt docs, "Qt WebEngine Debugging and Profiling":
# the variable may even be set with qputenv "if called before" the engine
# initializes). Every default is documented upstream and touches neither
# WebGL nor WebAudio:
#   --renderer-process-limit=2
#       content/public/common/content_switches.cc (kRendererProcessLimit):
#       hard cap on renderer processes; this app shows one page, 2 leaves
#       headroom without letting extra renderers (each ~1.6 GB RSS here)
#       spawn unnoticed.
#   --disable-background-networking
#       kDisableBackgroundNetworking: no browser-process background network
#       loops; QtWebEngine ships none of the Chrome components that use it.
WEBENGINE_FLAG_DEFAULTS = [
    "--renderer-process-limit=2",
    "--disable-background-networking",
]


def apply_webengine_flags(cfg, env=None):
    """Merge desktop.webengine.chromium_flags into QTWEBENGINE_CHROMIUM_FLAGS.

    Returns the effective flag string ("" = engine keeps Qt's own defaults
    only). The owner's already-exported QTWEBENGINE_CHROMIUM_FLAGS value is
    APPENDED after the configured ones, never overwritten; an explicit
    empty list disables the defaults but still keeps whatever the
    environment carries. Must be called before QApplication is built.
    """
    env = os.environ if env is None else env
    section = ((cfg.get("desktop") or {}).get("webengine") or {})
    flags = section.get("chromium_flags", None)
    if flags is None:
        flags = list(WEBENGINE_FLAG_DEFAULTS)
    elif not isinstance(flags, list):
        print(f"[desktop] desktop.webengine.chromium_flags must be a list, "
              f"got {type(flags).__name__} — using the defaults", flush=True)
        flags = list(WEBENGINE_FLAG_DEFAULTS)
    ours = " ".join(str(f) for f in flags if str(f).strip())
    existing = (env.get("QTWEBENGINE_CHROMIUM_FLAGS") or "").strip()
    merged = f"{ours} {existing}".strip()
    if merged:
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = merged
    return merged


# ── desktop.memory allocator shaping (docs/CONFIG.md) ──────────────────────
# malloc_arena_max: glibc allows 8 x ncpu malloc arenas by default, each with
#   a private 64 MB-aligned heap; the round-2 live evidence found 15 such
#   heaps in the browser process (8 grown to 7-30 MB RSS), fed by the ~90
#   small long-lived threads (OpenBLAS pool, Mesa GL/shader pools, Chromium
#   in-process pools, riko workers). Capping arenas consolidates the heaps —
#   glibc mallopt(3) M_ARENA_MAX, the documented in-process form of the
#   MALLOC_ARENA_MAX env var, so it also covers the forked QtWebEngine zygote.
# blas_threads: numpy's OpenBLAS spawns nproc-1 idle pool threads on first
#   use (measured: 15 threads idling on a futex forever on this 16-core
#   host); the app only touches numpy for small audio/VAD arrays, where the
#   pool buys nothing and costs threads + arenas. OPENBLAS_NUM_THREADS /
#   OMP_NUM_THREADS / MKL_NUM_THREADS are the documented knobs (OpenBLAS
#   set_config(3), libgomp(7)); they must precede numpy's first import,
#   which is why they are set here, right after load_config (numpy itself is
#   a lazy module in riko/asr.py + riko/vad.py).
MEMORY_DEFAULTS = {"malloc_arena_max": 4, "blas_threads": 1}


def apply_memory_tuning(cfg):
    """Apply desktop.memory allocator knobs; returns a summary for logging.

    Call right after load_config(), before viewer.start()/Session(): the BLAS
    env caps must precede any numpy import and mallopt must precede the
    thread explosion. Values <= 0 leave each knob untouched.
    """
    mem = {**MEMORY_DEFAULTS,
           **(((cfg or {}).get("desktop") or {}).get("memory") or {})}
    summary = {"blas": memdiag.apply_blas_thread_limits(cfg or {})}
    applied, detail = memdiag.set_malloc_arena_max(mem.get("malloc_arena_max", 0))
    if applied:  # also covers exec'd children (the zygote is forked; mallopt state carries)
        # setdefault via memtuning: an MALLOC_ARENA_MAX the owner exported
        # stays hers; one WE added is recorded so owner-facing launches
        # strip it again (riko/memtuning.py).
        memtuning.setdefault(os.environ, "MALLOC_ARENA_MAX",
                             mem.get("malloc_arena_max", 0))
    summary["arenas"] = detail
    return summary


def apply_http_cache_settings(cfg):
    """Optional cap for the default QWebEngineProfile's HTTP cache.

    The default profile's HTTP cache is a DISK cache (QtWebEngine default,
    QWebEngineProfile::DefaultCache), so it does not sit in RSS; this key
    only bounds its on-disk growth when set. Unset = engine default, i.e.
    nothing changes unless the operator opts in. Needs the QApplication to
    exist (QtWebEngine binds profiles to it) — called from main() after
    QApplication(). Returns (applied, detail).
    """
    w = (((cfg or {}).get("desktop") or {}).get("webengine") or {})
    n = w.get("http_cache_max_bytes")
    if not n or int(n) <= 0:
        return False, "http_cache_max_bytes unset (QtWebEngine default: disk cache)"
    try:
        from PySide6.QtWebEngineCore import QWebEngineProfile

        QWebEngineProfile.defaultProfile().setHttpCacheMaximumSize(int(n))
        return True, f"http cache capped at {int(n)} bytes"
    except Exception as exc:  # noqa: BLE001 - QtWebEngine missing / app not yet up
        return False, f"http cache cap failed: {exc!r}"

# ── avatar texture cap (docs/CONFIG.md, desktop.avatar_texture_max) ─────────
# The page downscales oversized textures into canvases BEFORE their first
# GPU upload (?texmax in client/index.html — round-2 contact sheets at the
# owner's live framing were indistinguishable at 1024, so that ships as the
# default). 0 = native resolution: raise the cap or set 0 when zooming her
# large. We only build the URL; the page owns the downscale.
TEXTURE_MAX_DEFAULT = 1024


def avatar_texture_max(cfg):
    """desktop.avatar_texture_max, validated: non-int/negative warns and
    falls back to TEXTURE_MAX_DEFAULT (0 = native is valid)."""
    v = ((cfg or {}).get("desktop") or {}).get("avatar_texture_max",
                                               TEXTURE_MAX_DEFAULT)
    if v is None:  # key present but empty in the YAML: just use the default
        return TEXTURE_MAX_DEFAULT
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        print(f"[desktop] desktop.avatar_texture_max must be a non-negative "
              f"integer, got {v!r} — using {TEXTURE_MAX_DEFAULT}", flush=True)
        return TEXTURE_MAX_DEFAULT
    return v


def avatar_page_url(cfg, host=None, port=None):
    """The avatar page URL: desktop=1 plus the configured texture cap.

    Pure string builder (host/port injectable for tests); the live call
    uses viewer.HOST/PORT exactly like the old f-string did.
    """
    host = viewer.HOST if host is None else host
    port = viewer.PORT if port is None else port
    return f"http://{host}:{port}/?desktop=1&texmax={avatar_texture_max(cfg)}"


# Commands that need the Qt thread (they poke the page or the window). 'wave'
# asks the page's director for a social wave (same one the W shortcut fires).
PAGE_CMDS = {"type", "hide-input", "toggle", "show", "hide", "quit", "wave", "reset-size"}
# kinds the page's recogniser may POST /control/touch with (docs/TOUCH.md;
# sit/stand arrive from the sit-edge watcher, not the page)
TOUCH_KINDS = {"pat", "poke", "tickle", "grab", "hold", "release", "action",
               "sit", "stand"}
WAVE_JS = "window.riko && riko.requestWave && riko.requestWave()"


class Bridge(QObject):
    """Carries commands from the HTTP thread (riko-ctl, the page) onto the Qt thread."""
    command = Signal(str)


def make_approval_key_handler(win, runtime):
    """Answer an open approval from her window on key RELEASE, not press.

    The owner approves with the physical Enter ('Enter = yes, Esc = no').
    The Wayland seat tracks pressed keycodes across ALL keyboards: if the
    approval resolves on the press, the typing engine re-focuses the target
    and injects a virtual Enter within milliseconds — while the physical
    keycode 28 is still down — and the seat merges them away, so the
    terminal sees 'focus entered with Enter already down' and the command
    never runs (owner failure 2026-11-09). Resolving on the RELEASE puts
    the physical key up before the engine's settle even starts, and the
    engine waits a further settle delay before it types.

    The raw Qt events reach us through the eventFilter the window already
    installs on the render widget; swallowing the press here means the page
    never sees these keys while an approval is open (its keydown Enter→yes
    fallback stays for the no-Qt/web case). Returns True = event consumed.
    """
    def handler(event) -> bool:
        if runtime is None or getattr(win, "input_open", False):
            return False            # the text box owns its own keys
        key = event.key()
        if key not in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape):
            return False
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                | Qt.KeyboardModifier.AltModifier
                                | Qt.KeyboardModifier.MetaModifier):
            return False
        if runtime.pending_approval() is None:
            return False
        if event.type() == QEvent.Type.KeyPress:
            return True             # swallow: the answer waits for the release
        if key == Qt.Key.Key_Escape:
            runtime.deny_hook()
        else:
            runtime.approve_hook()
        return True
    return handler


class AvatarPage(QWebEnginePage):
    """Repeats the page's console in our terminal, so a broken script here is visible there."""

    NAMES = {"InfoMessageLevel": "log", "WarningMessageLevel": "warning", "ErrorMessageLevel": "error"}

    def javaScriptConsoleMessage(self, level, message, line, source):
        name = self.NAMES.get(getattr(level, "name", ""), "log")
        print(f"[js:{name}] {message}  ({source}:{line})", flush=True)


class AvatarWindow(QWebEngineView):
    def __init__(self, cfg, scale: float = avatar_scale.SCALE_DEFAULT,
                 headroom: int = 0):
        super().__init__()
        # setPage() rather than the QWebEngineView(page) constructor: through the
        # constructor PySide6 keeps the view's own default page and our console
        # forwarding below never runs.
        self.setPage(AvatarPage(self))
        d = cfg.get("desktop") or {}
        self.input_open = False
        self.approval_keys: Optional[Callable[[object], bool]] = None  # set by main(): answer approvals on RELEASE
        self._drag_target = None
        # touch & posing (docs/TOUCH.md): pure press-arbitration machine
        # (riko/touch_desk.py) + the latest /control/bbox post (parts rects,
        # hips_y) + main()'s sit-edge poller arm hook.
        self._arb = touch_desk.PressArbiter()
        self.last_bbox: dict = {}
        # Permanent speech-bubble band above her head, px (docs/TOUCH.md
        # "Speech bubble headroom"): the window is body-size + this, from
        # launch, ALWAYS. The empty band is masked out of input so clicks
        # land on the windows behind, except over the bubble itself; main()
        # rebuilds the mask whenever a /control/bbox post lands (band_dirty).
        self.headroom = max(0, int(headroom))
        self.band_dirty = False
        self.sit_state: dict = {"sitting": None}
        self.sit_watch: Optional[Callable[[], None]] = None
        self.sit_release: Optional[Callable[[], None]] = None  # drag release -> SitEdgeMonitor.released
        self.on_focus: Optional[Callable[[], None]] = None  # chat.read report on focus (docs/TIMERS.md D)

        self.setWindowTitle("Riko")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # Without this the render widget gets its own native window, which breaks
        # the translucent background and leaves a black strip on resized Wayland windows.
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        # Open at the persona's saved scroll-to-size (avatar_scale.json):
        # base window x scale, same mapping the page's wheel drives later,
        # PLUS the permanent bubble band on top (never scaled, never
        # persisted as px — the feet line is what anchors the window).
        s = avatar_scale.clamp_scale(scale)
        self.resize(round(int(d.get("width", 420)) * s),
                    avatar_scale.window_height(int(d.get("height", 680)), s,
                                               self.headroom))

        self.page().setBackgroundColor(Qt.GlobalColor.transparent)
        s = self.settings()
        s.setAttribute(QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False)  # she can talk right away
        s.setAttribute(QWebEngineSettings.WebAttribute.ShowScrollBars, False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.loadFinished.connect(self._hook_mouse)
        self.load(QUrl(avatar_page_url(cfg)))
        # No QShortcut here: every key, quit included, goes through the page and
        # its configurable shortcut map (desktop.shortcuts) — one source of truth.

    # Chromium draws into a child widget; catch left-drags there and hand them to the
    # compositor as a window move (works on Wayland, where apps can't place their own windows).
    def _hook_mouse(self, ok):
        target = self.focusProxy()
        if target is not None and target is not self._drag_target:
            target.installEventFilter(self)
            self._drag_target = target

    def eventFilter(self, obj, event):
        if (event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and self.approval_keys is not None
                and self.approval_keys(event)):
            return True   # approval answered on key RELEASE (seat collision)
        et = event.type()
        if (et == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
                and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                and not getattr(self, "roam_strip", False)   # strip: drags move HER, not the window
                and not (self.input_open and event.position().y() > self.height() - 80)):
            # press arbitration (docs/TOUCH.md): anywhere off a limb = the
            # old instant window drag; on a limb the press goes THROUGH and
            # we only escalate to a drag if the cursor moves > 6 px within
            # 250 ms — a still hold >= 250 ms leaves the page a limb grab.
            pos = event.position()
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                pass  # Ctrl+press = force the limb grab: the page's, no drag
            else:
                act = self._arb.press(
                    pos.x(), pos.y(), touch_desk.now_ms(),
                    # limbs AND the ticker button island (bug E: an off-limb
                    # press was consumed as a window drag, so the page never
                    # saw the ticker click and control never reached the hub)
                    inside_limb=touch_desk.interactive_at(self.last_bbox,
                                                          pos.x(), pos.y()))
                if act == touch_desk.MOVE:
                    if self.sit_watch:
                        self.sit_watch()      # watch the edge for 3 s
                    handle = self.windowHandle()
                    if handle is not None:
                        handle.startSystemMove()
                        return True           # consumed: the page must NOT see it
                # DEFER / PASS: pass the press through (limb grab or tap)
        elif et == QEvent.Type.MouseMove and self._arb.pending:
            pos = event.position()
            if self._arb.motion(pos.x(), pos.y(),
                                touch_desk.now_ms()) == touch_desk.MOVE:
                if self.sit_watch:
                    self.sit_watch()
                handle = self.windowHandle()
                if handle is not None:
                    handle.startSystemMove()  # button still held: Qt allows it
                    return True
        elif (et == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton):
            was_drag = self._arb.state == touch_desk.PressArbiter.MOVING
            self._arb.release(touch_desk.now_ms())   # never consume it
            if was_drag:
                rel = getattr(self, "sit_release", None)
                if rel:
                    rel()       # release = a NEW drag window (live fix)
                elif self.sit_watch:
                    self.sit_watch()   # 3 more s: the drop settles
        return super().eventFilter(obj, event)

    def rebuild_band_mask(self):
        """Qt thread: shape the NORMAL window's INPUT region so the empty
        bubble band above her head is click-through (docs/TOUCH.md
        "Speech bubble headroom").

        The mask goes on the QWindow (windowHandle()), NEVER on the QWidget:
        Qt 6 documents QWindow::setMask as "a hint to the windowing system
        that the application does not want to receive mouse or touch input
        outside the given region" (doc.qt.io/qt-6/qwindow.html#setMask), and
        QtWayland implements exactly that — QWaylandClient::QWaylandWindow::
        setMask -> updateInputRegion -> wl_surface.set_input_region (see the
        matching symbols in libQt6WaylandClient), so ALL pixels keep
        painting. QWidget::setMask would also clip PAINTING (on X11 it
        becomes the XShape BOUNDING shape): this region is rebuilt from ~10
        Hz /control/bbox posts, so anything moving up faster — her head
        during a hop, a raised hand, the bubble's tail/shadow just outside
        its island rect — would be visibly cut off for a frame or more. The
        widget mask is kept empty, always.

        Everything from her live body/island top DOWN stays interactive —
        her, the ticker button, and the bubble itself (a hit_extras island
        from the page's bbox post). No band, no fresh bbox data, or strip
        mode (RoamController shapes its own region) clears the mask.
        Platforms that ignore the hint fall back to the old
        swallow-everything padding behaviour, harmlessly."""
        rects = None
        if (self.headroom > 0 and self.isVisible()
                and not getattr(self, "roam_strip", False)):
            rects = touch_desk.band_mask_rects(self.last_bbox, self.headroom,
                                               self.width(), self.height())
        region = QRegion()
        for x, y, w, h in (rects or []):
            region += QRegion(x, y, w, h)
        handle = self.windowHandle()
        if handle is not None and region != handle.mask():
            handle.setMask(region)   # an empty region clears the mask
        if not self.mask().isEmpty():
            self.setMask(QRegion())  # defensive: the widget mask must stay empty

    def js(self, code):
        self.page().runJavaScript(code)

    def changeEvent(self, event):
        # docs/TIMERS.md D: seeing her chat is how chat.read timers cancel —
        # report on focus (throttled inside hub_client.note_chat_read).
        if event.type() == QEvent.Type.WindowActivate and self.on_focus:
            try:
                self.on_focus()
            except Exception as e:  # a hub hiccup must not eat the event
                print(f"[hub] on_focus: {type(e).__name__}: {e}")
        super().changeEvent(event)


def _hypr_json_rows():
    """(clients, monitors) from two read-only `hyprctl ... -j` calls
    (Hyprland sessions only; tests inject a fake runner with fixtures)."""
    out = []
    for what in ("clients", "monitors"):
        cp = subprocess.run(["hyprctl", what, "-j"], capture_output=True,
                            text=True, timeout=3)
        out.append(json.loads(cp.stdout))
    return out[0], out[1]


class SitEdgeMonitor(QObject):
    """Sit-on-edge glue (docs/TOUCH.md) over touch_desk's state machines.

    Polls at 4 Hz ONLY for 3 s after a drag starts / a drop / at startup —
    never continuously. The monitor's usable bottom edge comes from read-
    only hyprctl rows on Hyprland (same logical space as the scroll-zoom
    sizer; a floating window hanging off-screen is the sit case) and from
    Qt's logical screen geometry everywhere else (X11/KDE). Verdicts leave
    as `sit:<edge_y_css>` / `stand` through on_cmd (bridge.command), and
    the Qt-thread rule is honoured exactly like every other tray worker.

    Sit-on-window (docs/TOUCH.md round T2, Hyprland + desktop.touch
    .sit_on_windows only): the SAME single `self._runner()` read per tick
    feeds touch_desk.sit_edge_candidates — her monitor's usable bottom plus
    every eligible other window's top edge — so the drag window costs no
    extra hyprctl calls, and touch_desk.WindowSitWatcher picks the nearest
    surface under her hips. While she sits on a WINDOW, one extra slow
    read-only poll (`sit_window_poll_s`, default 2 s) watches for the
    support closing/moving/fullscreening; it runs ONLY while seated on a
    window — never continuously. sit_on_windows=false (or a non-Hyprland
    session) keeps the exact monitor-edge path of touch_desk.SitWatcher.
    Reads only: this class never dispatches (HyprlandSizer owns dispatches,
    for her own window only).
    """

    def __init__(self, win, cfg: dict | None = None, runner=None, parent=None):
        super().__init__(parent)
        cfg = cfg or {}
        self.win = win
        self.enabled = bool(cfg.get("sit_detection", True))
        self.sit_on_windows = bool(cfg.get("sit_on_windows", True))
        self.min_overlap = float(cfg.get("sit_window_min_overlap",
                                         touch_desk.SIT_WINDOW_MIN_OVERLAP))
        self._runner = runner or _hypr_json_rows
        self.watcher = touch_desk.SitWatcher(
            sit_delta=float(cfg.get("sit_delta", touch_desk.SIT_DELTA)),
            stand_gap=float(cfg.get("stand_gap", touch_desk.STAND_GAP)),
            republish=float(cfg.get("republish_px", touch_desk.REPUBLISH_PX)))
        self.sitter = touch_desk.WindowSitWatcher(
            sit_delta=float(cfg.get("sit_delta", touch_desk.SIT_DELTA)),
            stand_gap=float(cfg.get("stand_gap", touch_desk.STAND_GAP)),
            republish=float(cfg.get("republish_px", touch_desk.REPUBLISH_PX)),
            drop_through=float(cfg.get("drop_through", touch_desk.DROP_THROUGH_PX)))
        self.on_cmd: Optional[Callable[[str], None]] = None
        self._until = 0.0
        # live fix 2026-11-19: any release ends the drag that may have
        # slipped an edge off; the NEXT drag (press/re-arm through arm())
        # clears the slipped-edge memory then, so a slip detected during
        # the 3 s settle window cannot outlive the release either.
        self._new_drag = False
        self._timer = QTimer(self)
        self._timer.setInterval(int(touch_desk.POLL_INTERVAL_S * 1000))
        self._timer.timeout.connect(self._tick)
        poll_s = float(cfg.get("sit_window_poll_s", touch_desk.SIT_WINDOW_POLL_S))
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(max(200, int(poll_s * 1000)))
        self._poll_timer.timeout.connect(self._poll_tick)

    @staticmethod
    def _match_own(c) -> bool:
        return str(c.get("initialClass") or c.get("class") or "") == APP_ID

    @staticmethod
    def _in_hyprland() -> bool:
        return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))

    def arm(self, seconds: float = touch_desk.POLL_WINDOW_S):
        """Poll for `seconds` from NOW (each drag start re-arms the window)."""
        if not self.enabled:
            return
        if self._new_drag or time.monotonic() >= self._until:
            # a NEW drag window: edges she slipped through in the last one
            # are sit-able again (a continuous drag keeps re-arming and is
            # never "new", so a slipped edge stays gone until she lets go)
            self._new_drag = False
            self.sitter.reset_drag()
        self._until = time.monotonic() + float(seconds)
        if not self._timer.isActive():
            self._timer.start()

    def released(self):
        """MouseButtonRelease on a window drag (eventFilter): the drag is
        over, so any edge slipped through during it is back on the table
        (docs/TOUCH.md 'Live fix': any release = a new drag window) — and
        arm the 3 s settle window the plain release hook always opened.
        The reset is NOT consumed here: a slip detected during the settle
        re-drops the edge, and the next drag's arm() clears it again."""
        if not self.enabled:
            return
        self.sitter.reset_drag()
        self._new_drag = True
        self._until = time.monotonic() + touch_desk.POLL_WINDOW_S
        if not self._timer.isActive():
            self._timer.start()

    def _tick(self):
        if time.monotonic() >= self._until:
            self._timer.stop()
            self._sync_window_poll()   # drag window over: the slow poll
            return                     # keeps running while seated on one
        if self.sit_on_windows and self._in_hyprland():
            self._sitter_step()        # one read: candidates + monitor edge
            return
        cmd = self.watcher.update(
            (self.win.last_bbox or {}).get("hips_y"), self.edge_y_css())
        if cmd:
            self._emit(cmd)

    def _poll_tick(self):
        """Slow `sit_window_poll_s` read while seated on a WINDOW: supports
        that closed / moved workspace / became fullscreen / moved their top
        >= republish leave her standing (touch_desk.WindowSitWatcher rules)."""
        if not (self.sitter.sitting and self.sitter.support is not None):
            self._poll_timer.stop()
            return
        self._sitter_step()

    def _sitter_step(self):
        bbox = self.win.last_bbox or {}
        try:
            clients, monitors = self._runner()   # THE single read per tick
        except Exception:
            return                              # rows unknown: no verdict
        cands = touch_desk.sit_edge_candidates(
            clients, monitors, self._match_own,
            hips_x_css=touch_desk.hips_center_x_css(bbox),
            min_overlap=self.min_overlap)
        # geometry-only verdict line (docs/TOUCH.md round T2): numbers,
        # never window titles/classes
        import logging
        log = logging.getLogger("riko.sit")
        if log.isEnabledFor(logging.DEBUG):
            log.debug("[sit] hips=%s edges=%s", bbox.get("hips_y"),
                      [(c["kind"], round(c["edge"])) for c in cands])
        for cmd in self.sitter.update(bbox.get("hips_y"), cands):
            self._emit(cmd)
        self._sync_window_poll()

    def _sync_window_poll(self):
        """The slow poll runs ONLY while she sits on a window (docs/TOUCH.md
        round T2) — every other state stops it, so hyprctl reads happen only
        inside drag windows plus that one seated case."""
        want = bool(self.sitter.sitting and self.sitter.support is not None
                    and self.sitter.support.get("kind") == "window")
        if want and not self._poll_timer.isActive():
            self._poll_timer.start()
        elif not want and self._poll_timer.isActive():
            self._poll_timer.stop()

    def _emit(self, cmd: str):
        # geometry-only log: a command is 'sit:<int>' / 'stand' — numbers,
        # never window titles or classes (docs/TOUCH.md round T2 rule).
        print(f"[sit] {cmd}", flush=True)
        if self.on_cmd:
            self.on_cmd(cmd)

    def edge_y_css(self):
        """The sit line in window CSS px (px of window height above the
        monitor's usable bottom), or None while unknown."""
        if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            try:
                clients, monitors = self._runner()
            except Exception:
                clients = monitors = None
            if clients is not None and monitors is not None:
                return touch_desk.edge_y_from_hypr(
                    clients, monitors, self._match_own)
        handle = self.win.windowHandle()
        screen = handle.screen() if handle is not None else None
        if screen is None:
            return None
        # Qt's geometry is device-independent already (hyprctl's scale math
        # was done in touch_desk/avatar_scale); CSS px == Qt logical px here.
        return float(screen.geometry().bottom() + 1 - handle.frameGeometry().top())


def _tray_icon():
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#b07cf0"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(2, 2, 60, 60)
    p.setPen(QColor("white"))
    p.setFont(QFont("Sans", 30, QFont.Weight.Bold))
    p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, "R")
    p.end()
    return QIcon(pix)


HYPR_RULE = "riko-avatar-runtime"


# ── Roam strip (docs/WALK_MEMORY.md "W") ─────────────────────────────────
# desktop.roam: strip turns the window into a full-width see-through band at
# the BOTTOM edge of the screen: she wanders along it and everything around
# her is click-through — only her body (the page's /control/bbox posts,
# ~10 Hz) catches clicks. Method selection, per the contract:
#   1. wlr-layer-shell + shaped input region — needs a layer-shell shell
#      plugin inside the app's own Qt AND a per-window input-region API.
#      Probed at startup (see _layer_shell_probe); PySide6's bundled Qt
#      builds (6.12 as of writing) ship no layer-shell plugin, and Qt has no
#      public QWindow input-region API, so this path is normally unusable.
#   2. XWayland (xcb): an override-redirect, frameless top-level (Qt's
#      BypassWindowManagerHint) that no WM repositions, placed by
#      XMoveResizeWindow along the bottom edge, click-through shaped with
#      XFixes input regions. This is the method that actually works today.
#   3. Neither usable → keep the small window and print a clear message.

class _XShape:
    """The few xcb calls the strip needs, via ctypes (no extra deps)."""

    def __init__(self):
        import ctypes
        import ctypes.util
        self.ct = ctypes
        xcb = ctypes.util.find_library("xcb")
        if not xcb:
            raise RuntimeError("libxcb not loadable")
        self.lib = ctypes.CDLL(xcb)
        # SHAPE/XFIXES live in their own libs on Linux, not in libxcb itself.
        # find_library only maps SONAMEs here, so try the soname. CDLL has no
        # symbol enumeration, so pull the exact symbols we call.
        need = {"xcb-shape": ("xcb_shape_query_version", "xcb_shape_query_version_reply"),
                "xcb-xfixes": ("xcb_xfixes_query_version", "xcb_xfixes_query_version_reply",
                               "xcb_xfixes_create_region",
                               "xcb_xfixes_destroy_region",
                               "xcb_xfixes_set_window_shape_region",
                               "xcb_xfixes_get_cursor_image")}
        for name, syms in need.items():
            p = ctypes.util.find_library(name) or f"lib{name}.so.0"
            try:
                extra = ctypes.CDLL(p)
            except OSError:
                continue
            for sym in syms:
                try:
                    setattr(self.lib, sym, getattr(extra, sym))
                except AttributeError:
                    pass
        # xcb Rect { int16 x, y; uint16 w, h; }
        self.Rect = type("Rect", (ctypes.Structure,), {"_fields_": [
            ("x", ctypes.c_int16), ("y", ctypes.c_int16),
            ("w", ctypes.c_uint16), ("h", ctypes.c_uint16)]})
        self.fixes = None
        self.display = None
        # fail fast if the shaping symbols are not reachable at all
        for sym in ("xcb_xfixes_create_region", "xcb_xfixes_set_window_shape_region",
                    "xcb_generate_id", "xcb_flush"):
            getattr(self.lib, sym)   # AttributeError -> caller falls back

    def connect(self):
        import ctypes
        # restype BEFORE the first call: default c_int truncates the 64-bit
        # connection pointer and the next call dereferences garbage (segfault)
        self.lib.xcb_connect.restype = ctypes.c_void_p
        self.lib.xcb_connect.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        self.lib.xcb_connection_has_error.argtypes = [ctypes.c_void_p]
        self.display = self.lib.xcb_connect(None, None)
        if not self.display or self.lib.xcb_connection_has_error(self.display):
            self.display = None
            raise RuntimeError("xcb connect failed")
        print("[roam] xcb connected (XWayland)", flush=True)
        # ENABLE SHAPE + XFIXES: libxcb keeps an extension's major opcode at 0
        # until the client round-trips its version — requests sent before that
        # are silent no-ops (the nested-sway smoke proved the shaped-input
        # region never reached the server without this handshake).
        class _Cookie(ctypes.Structure):
            _fields_ = [("sequence", ctypes.c_uint32)]
        for q, maj, min in (("xcb_shape_query_version", 1, 1),
                            ("xcb_xfixes_query_version", 5, 0)):
            try:
                req = getattr(self.lib, q)
            except AttributeError:
                continue
            req.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8]
            req.restype = _Cookie
            rep = getattr(self.lib, q + "_reply")
            rep.argtypes = [ctypes.c_void_p, _Cookie, ctypes.POINTER(ctypes.c_void_p)]
            rep.restype = ctypes.c_void_p
            # Ask for the NEWEST version (the server clamps to its own): with
            # XFIXES this is load-bearing — XFixesSetWindowShapeRegion arrived
            # in 2.0, and a 1.x negotiation makes the server reject the set
            # with BadValue (nested-sway smoke: mask silently stayed full).
            rep(self.display, req(self.display, maj, min), None)   # round trip = enable
        self.shape = True
        self.fixes = True

        self.lib.xcb_generate_id.argtypes = [ctypes.c_void_p]
        self.lib.xcb_generate_id.restype = ctypes.c_uint32
        self.lib.xcb_xfixes_create_region.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        self.lib.xcb_xfixes_destroy_region.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.lib.xcb_xfixes_set_window_shape_region.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint8, ctypes.c_int16, ctypes.c_int16, ctypes.c_uint32]
        self.lib.xcb_flush.argtypes = [ctypes.c_void_p]
        self._region = None

    def create_region(self, rects):
        """rects: list of (x, y, w, h). Returns a region id (caller destroys)."""
        if not rects:
            return 0
        arr = (self.Rect * len(rects))(*[self.Rect(x, y, w, h) for x, y, w, h in rects])  # type: ignore[operator]
        rid = self.lib.xcb_generate_id(self.display)
        self.lib.xcb_xfixes_create_region(self.display, rid, len(rects), arr)
        return rid

    def destroy_region(self, rid):
        if rid:
            self.lib.xcb_xfixes_destroy_region(self.display, rid)

    def set_input_region(self, xid, region):
        # ShapeSO = 0, so Kind = "bounding" is 0; "Input" kind for SHAPE is 1
        # (xcb shape: 0 bounding, 1 clip, 2 input... X ShapeInput = 2)
        self.lib.xcb_xfixes_set_window_shape_region(self.display, xid, 2, 0, 0, region)
        self.lib.xcb_flush(self.display)


def _layer_shell_probe():
    """(usable, why) for the layer-shell method from this Qt build."""
    try:
        import PySide6
        q = os.path.join(os.path.dirname(PySide6.__file__), "Qt", "plugins",
                         "wayland-shell-integration")
        plugins = [f for f in os.listdir(q) if "layer" in f.lower()] if os.path.isdir(q) else []
    except Exception:
        plugins = []
    if not plugins:
        return False, ("Qt ships no layer-shell shell-integration plugin "
                       f"(looked in {q!r})")
    return False, ("layer-shell plugin present, but Qt exposes no per-window "
                   "input-region API — shaped click-through needs XWayland")


class RoamController(QObject):
    """Owns strip placement + the click-through input region (docs/WALK_MEMORY.md W)."""

    def __init__(self, win, cfg, tray=None, scale: float = avatar_scale.SCALE_DEFAULT):
        super().__init__()
        d = cfg.get("desktop") or {}
        self.win = win
        self.tray = tray
        self.enabled = str(d.get("roam", "off")).lower() == "strip"
        self.want = str(d.get("roam_backend", "auto")).lower()  # auto | layer | xcb
        self.backend = None            # None | "xcb" ("layer" reserved)
        self.in_strip = False
        self.x = None                  # (x, y, w, h) window coords of her body
        self.x_extra = None            # second interactive rect (ticker button)
        # since the bubble headroom work the page may report SEVERAL islands
        # (hit_extras: the ticker button AND the speech bubble above her head)
        self.x_extras = []
        self._sent = None
        self._sent_extra = None
        self.xcb = None
        self.xid = 0
        self.warned = ""
        self._printed = False
        self._last_print = 0.0
        self.filter: object = None  # keepalive ref: Qt does NOT own the filter object
        self.on_leave: Optional[Callable[[], None]] = None  # main(): restore the scaled small window
        # strip size: full screen width, the base window height x the avatar
        # scale — bigger her, taller the band — clamped by
        # riko/roam.strip_geometry (min height, 60% of the screen so a tall
        # monitor keeps a visible "band" feel) and anchored to the bottom edge
        self.base_h = int(d.get("height", 680))
        self.scale = avatar_scale.clamp_scale(scale)
        scr = QGuiApplication.primaryScreen()
        geo = scr.availableGeometry()
        self.strip_geom = roam_state.strip_geometry(
            (geo.x(), geo.y(), geo.width(), geo.height()), self.base_h, self.scale)
        self.strip_h = self.strip_geom[3]
        # native events (X11 ButtonPress forwarding) only matter on the xcb path
        self._bypass = False

    def set_scale(self, scale):
        """Avatar scale changed (scroll): the strip grows/shrinks with her —
        full width, bottom edge anchored, height = base x scale (clamped).
        walk bounds and the click-through mask follow on the next page
        posts (the window resize itself re-triggers them)."""
        self.scale = avatar_scale.clamp_scale(scale)
        scr = QGuiApplication.primaryScreen()
        geo = scr.availableGeometry()
        self.strip_geom = roam_state.strip_geometry(
            (geo.x(), geo.y(), geo.width(), geo.height()), self.base_h, self.scale)
        self.strip_h = self.strip_geom[3]
        if self.in_strip and self.backend == "xcb":
            x, y, w, h = self.strip_geom
            self.win.setFixedSize(w, h)
            self.win.resize(w, h)
            self._place(x, y, w, h)
            self.apply_bbox()

    # ── method selection ──────────────────────────────────────────────
    def pick_backend(self):
        if self.want == "layer":
            ok, why = _layer_shell_probe()
            self._fallback(f"roam_backend: layer is not usable ({why}); keeping the small window")
            return None
        if self.want in ("auto", "xcb"):
            ok, why = _layer_shell_probe()
            if ok:
                self.backend = "layer"      # reserved; no Qt input-region API today
                return self.backend
            print(f"[roam] layer-shell method not workable: {why} -> XWayland (xcb)",
                  flush=True)
            try:
                self.xcb = _XShape()
                self.xcb.connect()
                self.backend = "xcb"
                return "xcb"
            except Exception as e:  # noqa: BLE001
                if self.want == "xcb":
                    self._fallback(f"xcb strip failed: {e}")
                else:
                    self._fallback(f"no usable strip backend (layer-shell unusable; {e})")
        return None

    def _fallback(self, why):
        if self.warned == why:
            return
        self.warned = why
        print(f"[roam] roam strip OFF: {why}", flush=True)
        if self.tray is not None and self.tray.isVisible():
            self.tray.showMessage("Riko", f"roam strip off — {why}", 8000)

    # ── entering / leaving the strip ──────────────────────────────────
    def strip_flags(self):
        return (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.BypassWindowManagerHint)

    def enter_strip(self):
        if not self.enabled or self.in_strip:
            return
        if not self.backend and not self.pick_backend():
            return
        if self.backend == "xcb":
            x, y, w, h = self.strip_geom
            # recreate the platform window with bypass-WM flags, sized before show
            print("[roam] enter_strip: flags", flush=True)
            self.win.setWindowFlags(self.strip_flags())
            self.win.setFixedSize(w, h)
            self.win.resize(w, h)
            print("[roam] enter_strip: show", flush=True)
            self.win.show()
            print("[roam] enter_strip: winId", flush=True)
            self.xid = int(self.win.windowHandle().winId())
            print(f"[roam] enter_strip: place xid={self.xid:x}", flush=True)
            self._place(x, y, w, h)
            self.apply_bbox()          # empty region until the page posts one
            # the strip shapes its OWN input region over xcb — a leftover Qt
            # band mask (the QWindow input hint from the normal window) must
            # not fight it (docs/TOUCH.md "Speech bubble headroom"). The
            # QWidget mask is never set at all (paint-clip pitfall).
            handle = self.win.windowHandle()
            if handle is not None:
                handle.setMask(QRegion())   # input-only clear
            # focus so keyboard shortcuts still reach her (no WM to do it for us)
            self._focus()
            self.in_strip = True
            print(f"[roam] strip ON ({self.backend}): {w}x{h} at ({x},{y}); "
                  "click-through everywhere except her body", flush=True)

    def leave_strip(self):
        if not self.in_strip:
            return
        self.in_strip = False
        d = self.win.property("riko_normal_flags")
        flags = d if d is not None else (Qt.WindowType.FramelessWindowHint
                                         | Qt.WindowType.WindowStaysOnTopHint)
        self.win.setWindowFlags(Qt.WindowType(flags))
        self.win.setFixedSize(16777215, 16777215)   # QWIDGETSIZE_MAX: free resize again
        self._clear_region()
        self.win.show()
        if self.on_leave:
            self.on_leave()   # main(): back to the scaled small window, not full width
        # the floating window owns the band input hint again: restore it NOW
        # (docs/TOUCH.md "Speech bubble headroom") instead of leaving the
        # whole window click-capturing until the next /control/bbox post
        self.win.roam_strip = False
        self.win.band_dirty = True
        self.win.rebuild_band_mask()
        print("[roam] back to the small window", flush=True)

    # ── X plumbing ─────────────────────────────────────────────────────
    def _place(self, x, y, w, h):
        if not (self.xcb and self.xcb.display and self.xid):
            return
        self.xcb.lib.xcb_configure_window.argtypes = [
            self.xcb.ct.c_void_p, self.xcb.ct.c_uint32, self.xcb.ct.c_uint32,
            self.xcb.ct.c_void_p]

        class_vals = (self.xcb.ct.c_uint32 * 7)()
        # values order per mask bits: x, y, width, height, border, sibling, stack
        for i, v in enumerate([x, y, w, h, 0, 0, 0]):
            class_vals[i] = v
        mask = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 6)  # x,y,w,h,above
        self.xcb.lib.xcb_configure_window(self.xcb.display, self.xid, mask,
                                          self.xcb.ct.addressof(class_vals))
        self.xcb.lib.xcb_flush(self.xcb.display)

    def _focus(self):
        if not (self.xcb and self.xcb.display and self.xid):
            return
        lib = self.xcb.lib
        lib.xcb_set_input_focus.argtypes = [self.xcb.ct.c_void_p, self.xcb.ct.c_uint8,
                                            self.xcb.ct.c_uint32, self.xcb.ct.c_uint32]
        lib.xcb_set_input_focus(self.xcb.display, 1, self.xid, 0)  # revert_to=PointerRoot
        lib.xcb_flush(self.xcb.display)

    def apply_bbox(self):
        """Shape the window's input region to her projected body (or nothing).

        Re-applied on EVERY page update, not just on change: Qt may rewrite
        window shapes on its own map/expose cycles, and a single rejected or
        lost request (e.g. during window transitions) must not leave a stale
        full-window mask forever. One round trip at 10 Hz — negligible.
        """
        if not (self.in_strip and self.backend == "xcb" and self.xcb and self.xcb.display):
            return
        rect = self._clipped_bbox()
        extra = self._clipped_extras()
        changed = rect != self._sent or extra != self._sent_extra
        self._sent = rect
        self._sent_extra = extra
        new = self.xcb.create_region([r for r in [rect] + extra if r])
        self.xcb.set_input_region(self.xid, new)
        self.xcb.destroy_region(new)
        # Rate-limited trace of every shaping change (≤ 1 line / 2 s): the first
        # line proves the page is live, later lines prove the mask narrows to
        # her body — the nested-sway smoke asserts on these.
        if changed and (not self._printed or time.monotonic() - self._last_print >= 2.0):
            self._printed = True
            self._last_print = time.monotonic()
            print(f"[roam] input region -> {rect}", flush=True)

    def _clear_region(self):
        self._sent = None
        self._sent_extra = None
        if self.in_strip or (self.xcb and self.xcb.display and self.xid):
            try:
                self.xcb.set_input_region(self.xid, 0)   # RegionNone: whole window
            except Exception:  # noqa: BLE001
                pass

    def _clip(self, rect):
        """Clip a page rect to the strip; too-small = not interactive."""
        if not rect or not self.in_strip:
            return None
        try:
            x, y, w, h = (int(v) for v in rect)
        except (TypeError, ValueError):
            return None
        _, _, sw, sh = self.strip_geom
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(sw, x + w), min(sh, y + h)
        if x1 - x0 < 4 or y1 - y0 < 4:
            return None
        return (x0, y0, x1 - x0, y1 - y0)

    def _clipped_bbox(self):
        return self._clip(self.x)

    def _clipped_extras(self):
        """Every interactive island outside her body (bbox `hit_extra` +
        `hit_extras`: the song ticker's button, the speech bubble riding above
        her head since the headroom work): they stay clickable in the
        click-through mask while everything else around her body passes
        clicks through to whatever is behind her."""
        out = []
        for r in [self.x_extra] + list(self.x_extras):
            c = self._clip(r)
            if c and c not in out:
                out.append(c)
        return out

    # ── from the page / viewer ─────────────────────────────────────────
    def update_bbox(self, x, y, w, h, extra=None, extras=None):
        self.x = (int(x), int(y), int(w), int(h))
        self.x_extra = tuple(extra) if (isinstance(extra, (list, tuple))
                                        and len(extra) == 4) else None
        # hit_extras: list of rects (ticker button, speech bubble). Both keys
        # are honoured so an old page and a new desktop (or the reverse) keep
        # working; duplicates are just overlapping rects in one region.
        self.x_extras = [tuple(r) for r in (extras or [])
                         if isinstance(r, (list, tuple)) and len(r) == 4]
        self.apply_bbox()

    # ── click forwarding (xcb path) ────────────────────────────────────
    def native_event(self, event_type, message):
        """QAbstractNativeEventFilter hook; returns True if the event was consumed."""
        if self.backend != "xcb" or not self.in_strip:
            return False
        if bytes(event_type) != b"xcb_generic_event_t":
            return False
        try:
            import ctypes
            ev = ctypes.cast(message, ctypes.POINTER(ctypes.c_uint8))
            code = ev[0] & 0x7F
            if code not in (4, 5):          # ButtonPress / ButtonRelease
                return False
            # raw X11 ButtonPress wire layout (xcb_generic_event_t):
            # 0 type, 1 detail(button), 2 seq, 4 time, 8 root, 12 event, 16 child,
            # 20 root_x, 22 root_y, 24 event_x, 26 event_y (16-bit, event-relative)
            ex = int.from_bytes(bytes(ev[24:26]), "little")
            ey = int.from_bytes(bytes(ev[26:28]), "little")
        except Exception:  # noqa: BLE001
            return False
        rect = self._clipped_bbox()
        rects = [r for r in [rect] + self._clipped_extras() if r]
        inside = any(r[0] <= ex < r[0] + r[2] and r[1] <= ey < r[1] + r[3]
                     for r in rects)
        kind = "pointerdown" if code == 4 else "pointerup"
        print(f"[roam] forward {kind} ({ex},{ey})", flush=True)
        if inside:
            self.win.js(f"window.__rikoClick && __rikoClick({kind!r}, {ex}, {ey})")
            self._focus()
        return bool(inside)


def handle_bbox_post(win, roamc, args: dict) -> dict:
    """The /control/bbox branch (docs/TOUCH.md).

    ALWAYS stores the post on the window: the press arbiter hit-tests
    args["parts"] limb rects and the sit watcher reads args["hips_y"] —
    in NON-roam desktop mode too (the page posts the touch seam at ~10 Hz
    sampled / >=2 px changed since the roam strip stopped owning it).
    The roam controller then re-shapes the click-through input region from
    the rect, but RoamController.apply_bbox() no-ops outside the strip: in
    the floating window the band mask (win.band_dirty above, rebuilt on the
    Qt thread from touch_desk.band_mask_rects) is what keeps the empty band
    above her head click-through.
    """
    win.last_bbox = args
    # the permanent bubble band's click-through mask follows the newest
    # body/island rects (Qt-thread timer rebuilds it; docs/TOUCH.md)
    win.band_dirty = True
    try:
        roamc.update_bbox(args["x"], args["y"], args["w"], args["h"],
                          args.get("hit_extra"),
                          touch_desk.interactive_rects(args))
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "bbox: need numeric x, y, w, h"}
    return {"ok": True}


_music_seed_hook = None  # run() sets this to session.dance_seed (docs/DANCE.md D1)


def set_music_seed_hook(fn):
    """run() registers the session's dance_seed here. The page's opening
    '/control/music-state' fetch is its ready report AND its song seed —
    the desktop answers the current dance:state alongside it, so a page
    that opens mid-song starts dancing in the same paint (D1). Module-level
    like the other control plumbing: these handlers take no session."""
    global _music_seed_hook
    _music_seed_hook = fn


_ma_source_hook = None  # run() sets this to session.music_ma_source (MA4)


def set_ma_source_hook(fn):
    """Round MA4 (docs/MUSIC_ASSISTANT.md): while the ticker shows the PC's
    OWN Music Assistant player, its button controls THAT player through
    the hub's MA control route instead of Spotify."""
    global _ma_source_hook
    _ma_source_hook = fn


def _ma_ticker_cmd(cmd: str, action: str, ma_snap: dict) -> dict:
    """music-control / music-state while the MA snapshot is the source."""
    if cmd == "music-state":
        if _music_seed_hook is not None:
            try:
                _music_seed_hook(None)    # verdict for the CURRENT source
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "now_playing": ma_snap}
    try:
        out = hub_client.get().ma_control(ma_snap.get("entity_id"), action)
    except hub_client.HubError as e:
        return {"ok": False, "error": str(e), "status": e.status}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    player = (out or {}).get("player") if isinstance(out, dict) else None
    snap = None
    if isinstance(player, dict):
        snap = music_ma.ticker_snapshot({
            "known": True, "state": player.get("state"),
            "title": player.get("title"), "artist": player.get("artist"),
            "album": player.get("album"),
            "entity_id": player.get("entity_id"),
            "player": ma_snap.get("device")})
    return {"ok": bool((out or {}).get("ok", True)), "action": action,
            "now_playing": snap}


def music_control_cmd(cmd: str, args: dict) -> dict:
    """The /control/music-control + /control/music-state branch (song
    ticker, docs/SPOTIFY_NOTES.md). The page's transport button (toggle/
    play/pause/next/previous) or a late-open seed (music-state). One Spotify
    round trip waits on THIS viewer HTTP thread — never Qt — and the page
    flipped its icon optimistically, so a slow hub only delays the
    reconcile, never the click. 409 not connected / 429 quota back-off come
    back as {ok: false, status}: the page reverts its flip and hides the
    ticker until the next now_playing proves otherwise.
    """
    if cmd == "music-state":
        action = ""
    else:
        action = str((args or {}).get("action") or "").strip().lower()
        if action not in ("play", "pause", "toggle", "next", "previous"):
            return {"ok": False,
                    "error": "action must be play|pause|toggle|next|previous"}
    ma_snap = None
    if _ma_source_hook is not None:
        try:
            ma_snap = _ma_source_hook()
        except Exception:  # noqa: BLE001
            ma_snap = None
    if isinstance(ma_snap, dict) and ma_snap.get("entity_id"):
        return _ma_ticker_cmd(cmd, action, ma_snap)
    try:
        hc = hub_client.get()
        out = (hc.spotify_now_playing() if cmd == "music-state"
               else hc.spotify_control(action))
    except hub_client.HubError as e:
        return {"ok": False, "error": str(e), "status": e.status}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if cmd == "music-state":
        # the groove state rides along with the song seed (D1): this fetch
        # is the page reporting ready. Best-effort — a dance hiccup must
        # never break the ticker's seed.
        if _music_seed_hook is not None:
            try:
                _music_seed_hook(out if isinstance(out, dict) else None)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "now_playing": out}
    return {"ok": True, "action": out.get("action"),
            "now_playing": out.get("now_playing")}


_dance_state_prev = None  # last page-summary line printed (D3 dedupe)


def dance_state_fmt(p):
    """One compact console line for a page dance summary (D3)."""
    if not isinstance(p, dict):
        return str(p)
    return (f"on={1 if p.get('on') else 0} st={p.get('status')} "
            f"it={p.get('it')} w={p.get('w')} lo={p.get('lo')} up={p.get('up')} "
            f"move={p.get('move') or '-'} busy={p.get('busy') or '-'}")


def dance_state_cmd(args):
    """The page's /control/dance-state live summary (docs/DANCE.md D3). The
    viewer already stored it for GET /dance-state; here it is mirrored to
    the console when it CHANGES — the owner sees exactly what the page
    believes (status, weights per half, move, busy reason) the moment the
    groove does something."""
    global _dance_state_prev
    line = dance_state_fmt(args)
    if line != _dance_state_prev:
        _dance_state_prev = line
        print(f"[dance] page: {line}", flush=True)
    return {"ok": True}


def _hyprland_rule(width, height):
    """Float + size + pin her through a runtime window rule (Hyprland 0.55+, Lua config).

    Doing it by rule (before the window maps) matters: resizing a mapped-and-tiled
    Qt window into a float leaves QtWebEngine's Wayland surface too short, with an
    opaque black strip at the bottom (as of Qt 6.12). Call this before creating the
    window. Best effort: on failure the caller falls back to dispatchers.
    """
    if not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")):
        return False
    spec = (f'hl.window_rule({{ name = "{HYPR_RULE}", match = {{ class = "^({APP_ID})$" }}, '
            f'float = true, pin = true, size = "{width} {height}", '
            f'move = "monitor_w-{width + 20} monitor_h-{height + 20}", '
            f'border_size = 0, no_shadow = true, no_blur = true, rounding = 0, no_anim = true }})')
    return subprocess.run(["hyprctl", "eval", spec], capture_output=True, timeout=3).returncode == 0


def _find_own_window():
    try:
        out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=3).stdout
        return next((c for c in json.loads(out) if c.get("class") == APP_ID), None)
    except Exception:
        return None


def _hyprland_setup(width, height, ruled):
    """Make sure the window actually ended up floating, sized and pinned (best effort).

    The runtime rule normally does all of this at map time. This pass only fixes what
    differs, and for classic-config Hyprland (no `hyprctl eval`) it falls back to
    dispatchers with the old syntax.
    """
    if not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")):
        return False

    def dispatch(expr):
        return subprocess.run(["hyprctl", "dispatch", expr], capture_output=True, timeout=3).returncode == 0

    win = None
    for _ in range(10):  # give the compositor a moment to map the window
        win = _find_own_window()
        if win:
            break
        time.sleep(0.3)
    if not win:
        return False
    w = f'address:{win["address"]}'
    if ruled:  # the rule should have done everything; only correct anything that did not stick
        if not win["floating"]:
            dispatch(f'hl.dsp.window.float({{action="enable", window="{w}"}})')
        if list(win["size"]) != [width, height]:
            dispatch(f'hl.dsp.window.resize({{x={width}, y={height}, window="{w}"}})')
        if not win["pinned"]:
            dispatch(f'hl.dsp.window.pin({{window="{w}"}})')
        return True
    calls = [(f'hl.dsp.window.float({{action="enable", window="{w}"}})',  # 0.55+, Lua config
              f'hl.dsp.window.resize({{x={width}, y={height}, window="{w}"}})',
              f'hl.dsp.window.pin({{window="{w}"}})'),
             (f'"setfloating 1,class:^({APP_ID})$"',  # classic hyprland.conf syntax, 0.54 and older
              f'"resizewindowpixel exact {width} {height},class:^({APP_ID})$"',
              f'"pin,class:^({APP_ID})$"')]
    for attempt in calls:
        if dispatch(attempt[0]):  # first call ok means this is the right syntax for this Hyprland
            for expr in attempt[1:]:
                dispatch(expr)
            return True
    return False


class _NativeFilter(QAbstractNativeEventFilter):
    """Routes X11 button events to the roam controller for click forwarding."""

    def __init__(self, roamc):
        super().__init__()
        self.roamc = roamc

    def nativeEventFilter(self, event_type, message):
        try:
            return self.roamc.native_event(event_type, message), 0
        except Exception:  # noqa: BLE001 — never eat the event queue on a parse slip
            return False, 0


def build_persona_menu(parent_menu, session):
    """The tray's Persona submenu (built by main(), split out so an offscreen
    Qt test can drive it). Rebuilt every time it opens, so it tracks the hub
    (keyword switches, the web page, another PC) without any polling here.

    Two tray-only traps, both owner-reported bugs:
    - ``triggered`` hands the action's ``checked`` bool to its slot, so the id
      must be bound in a keyword arg of the lambda; a closure default arg like
      ``def pick(pid=p['id'])`` silently receives True instead of the id
      (the hub then 404s on persona 'True').
    - checkable actions are only mutually exclusive inside a QActionGroup;
      without one, several personas stay ticked at once. The group is
      parented to the menu so it survives rebuilds (QAction's destructor
      removes a deleted action from its group).
    """
    persona_menu = QMenu("Persona", parent_menu)
    group = QActionGroup(persona_menu)
    group.setExclusive(True)

    def sync_checks():
        """Re-tick from the hub's ACTUAL active persona: a switch may have
        failed (hub down, 404), and Qt already moved the tick on click."""
        active_id = (hub_client.active_persona() or {}).get("id")
        for act in persona_menu.actions():
            if act.isCheckable():
                act.setChecked(act.data() == active_id)

    def pick(pid):
        if (hub_client.active_persona() or {}).get("id") == pid:
            sync_checks()  # clicking the active persona is a no-op
            return
        try:
            session.switch_persona(pid)
        except hub_client.HubError as e:
            print(f"[persona] {e}")
        sync_checks()

    def rebuild():
        persona_menu.clear()
        try:
            listed = hub_client.get().personas()
            active_id = (hub_client.active_persona() or {}).get("id")
        except hub_client.HubError as e:
            dead = QAction(f"hub unreachable: {e}", persona_menu)
            dead.setEnabled(False)
            persona_menu.addAction(dead)
            return
        for p in listed:
            action = QAction(p["name"], persona_menu)
            action.setCheckable(True)
            action.setData(p["id"])
            action.setChecked(p["id"] == active_id)
            # _checked swallows the triggered(checked) bool; pid is keyword-bound
            action.triggered.connect(lambda _checked=False, pid=p["id"]: pick(pid))
            group.addAction(action)
            persona_menu.addAction(action)

    persona_menu.aboutToShow.connect(rebuild)
    rebuild()
    parent_menu.addMenu(persona_menu)
    return persona_menu


def build_sense_action(menu, sense, apply_toggle):
    """The tray's 'Let her see my desktop' checkbox (docs/DESKTOP_SENSE.md),
    built apart from main() so an offscreen Qt test can pull the real slot.
    `apply_toggle(enabled) -> applied state` is the app's single awareness
    path: it flips + persists + re-registers the tools with the hub live.
    The slot swallows QAction.triggered's checked bool as its FIRST
    parameter (skill pitfall: it must not land in an id/argument slot) and
    re-ticks from the applied state, since Qt moves the tick before the
    toggle lands."""

    def toggle(checked=None):
        if sense is None:
            return
        want = (not sense.awareness.enabled) if checked is None else bool(checked)
        action.setChecked(bool(apply_toggle(want)))

    action = QAction("Let her see my desktop", menu)
    action.setCheckable(True)
    action.setToolTip("desktop awareness: your open windows, browser tabs "
                      "and screens, opening apps, and switching workspaces")
    action.setEnabled(sense is not None)
    action.triggered.connect(toggle)
    if sense is not None:
        action.setChecked(sense.awareness.enabled)
    return action


def build_dictation_action(menu, typing_svc, apply_toggle):
    """The tray's 'Dictation' checkbox (docs/TYPING.md §8): start/stop the
    mode that types her speech into the pinned window. Built apart from
    main() so an offscreen Qt test can pull the real slot; same checked-bool
    care as build_sense_action. `apply_toggle(enabled) -> applied state`."""

    def toggle(checked=None):
        if typing_svc is None:
            return
        want = (not typing_svc.dictation.on) if checked is None else bool(checked)
        action.setChecked(bool(apply_toggle(want)))

    action = QAction("Dictation", menu)
    action.setCheckable(True)
    action.setToolTip("dictation mode: what she hears is typed into the "
                      "window focused now (focus away = pause). Control "
                      "phrases: stop dictating / new line / new paragraph / "
                      "delete that")
    action.setEnabled(typing_svc is not None)
    action.triggered.connect(toggle)
    if typing_svc is not None:
        action.setChecked(typing_svc.dictation.on)
    return action


def build_reading_menu(parent_menu, control_fn, state_fn, keys=None):
    """The tray's 'Reading' submenu (docs/READ_ALOUD.md): exists only while
    a reading session is open ('reading-ui:<state>' shows it, see
    reading_menu_update). Built apart from main() so an offscreen Qt test
    can drive the real slots. control_fn(action) runs the control OFF the
    Qt thread — a hub save while the hub is down can take seconds and the
    tray must not freeze; state_fn() -> 'reading'|'paused'|'idle'."""
    keys = keys or {}

    def hint(action):
        return f"  ({keys[action]})" if keys.get(action) else ""

    parts = {"hints": {a: hint(a) for a in
                       ("read_toggle", "read_stop", "read_next_chapter",
                        "read_prev_chapter")}}
    reading_menu = QMenu("Reading", parent_menu)
    title = reading_menu.addAction("—")
    title.setEnabled(False)
    toggle = QAction("Pause" + parts["hints"]["read_toggle"], reading_menu)
    stop = QAction("Stop" + parts["hints"]["read_stop"], reading_menu)
    nxt = QAction("Next chapter" + parts["hints"]["read_next_chapter"],
                  reading_menu)
    prv = QAction("Previous chapter" + parts["hints"]["read_prev_chapter"],
                  reading_menu)

    def run(action):
        threading.Thread(target=lambda: control_fn(action),
                         daemon=True, name="riko-reading-tray").start()

    toggle.triggered.connect(
        lambda checked=False: run(
            "pause" if state_fn() == "reading" else "resume"))
    stop.triggered.connect(lambda checked=False: run("stop"))
    nxt.triggered.connect(lambda checked=False: run("next_chapter"))
    prv.triggered.connect(lambda checked=False: run("previous_chapter"))
    parts.update(menu=reading_menu, title=title, toggle=toggle,
                 stop=stop, next=nxt, prev=prv)
    parent_menu.addMenu(reading_menu)
    reading_menu.menuAction().setVisible(False)  # until a session exists
    return parts


def reading_menu_update(parts, state, status):
    """Reflect a 'reading-ui:<state>' command on the submenu (Qt thread)."""
    try:
        parts["menu"].menuAction().setVisible(state != "idle")
    except Exception:  # noqa: BLE001 — menu torn down mid-quit
        pass
    st = status or {}
    if st.get("title"):
        parts["title"].setText(
            f"{st['title']} — chapter {int(st.get('chapter_index', 0)) + 1}/"
            f"{int(st.get('chapters_total', 1))}, "
            f"{round(float(st.get('progress', 0)) * 100)}%")
    parts["toggle"].setText(
        ("Pause" if state == "reading" else "Resume")
        + parts["hints"].get("read_toggle", ""))


def sync_name_gate_action(action, session):
    """Keep the 'Only when I say her name' tick honest: checked from the
    session's state, enabled only while always-listen runs (the name gate
    never bites push-to-talk, so the box is greyed out there). Called at
    startup and on every listen-ui / namegate-ui bridge event."""
    action.blockSignals(True)
    action.setChecked(bool(session.name_gate))
    action.setEnabled(session.listen_mode == "always")
    action.blockSignals(False)


def build_name_gate_action(menu, session):
    """The tray's 'Only when I say her name' checkbox (docs/BACKLOG.md
    Planned 5): the always-listen name gate. Built apart from main() so an
    offscreen Qt test can pull the real slot; same checked-bool care as
    build_sense_action. The toggle goes through session.set_name_gate
    (persist + notify), so the tray, riko-ctl and the L-key redraw share
    one path — the tick lands via the namegate-ui bridge event."""

    def toggle(checked=None):
        want = (not session.name_gate) if checked is None else bool(checked)
        session.set_name_gate(want)

    action = QAction("Only when I say her name", menu)
    action.setCheckable(True)
    action.setToolTip("always-listen only: utterances that don't say the active "
                      "persona's name, a keyword or an alias are ignored "
                      "(push-to-talk is never gated; follow-ups right after a "
                      "reply pass without the name)")
    action.triggered.connect(toggle)
    sync_name_gate_action(action, session)
    return action


def build_stop_typing_action(menu, typing_svc, command_pack=None):
    """'Stop typing / command' (docs/TYPING.md §5 + docs/COMMANDS.md rule
    10): aborts the keystroke batch in progress AND kills the command
    running right now (whole process group); dictation mode is untouched."""
    action = QAction("Stop typing / command", menu)
    action.setToolTip("abort the keystroke batch in progress and kill the "
                      "command running right now")
    action.setEnabled(typing_svc is not None or command_pack is not None)

    def _stop(checked=None):
        if typing_svc is not None:
            typing_svc.engine.stop()
        if command_pack is not None:
            command_pack.cancel()
    action.triggered.connect(_stop)
    return action


def build_music_menu(menu, player, listener=None, notify=None,
                     ticker=None, push_cmd=None, mpris=None,
                     dance=None, on_dance=None):
    """Music submenu (music phase 1 + docs/SOLOIST.md): Start/Stop the
    desktop player (Soloist by default, spotifyd on legacy configs), its
    status, Connect Spotify (the local loopback OAuth listener catches the
    redirect and hands the code to the hub), and the 'Show song ticker'
    checkbox (docs/SPOTIFY_NOTES.md — persisted like the other tray
    toggles; live changes ride the command bridge through push_cmd). With
    desktop.music.player: off the whole submenu is omitted. Soloist gets
    two extra items: the status line 'Soloist <ver>, expires <date>' (warn
    when < 7 days) and 'Update Soloist now'; a missing key file shows its
    fix-it text instead of pretending the player can start. `mpris`
    (riko/music/mpris.py publisher) adds the persisted 'Media players
    (MPRIS)' checkbox. Messages land as tray notifications (no modal boxes
    from the tray)."""
    if player is None or player.mode == "off":
        return None
    music_menu = QMenu("Music", menu)
    is_soloist = getattr(player, "kind", "") == "soloist"

    def _notify(title, body):
        if notify is not None:
            try:
                notify(title, body)
                return
            except Exception:
                pass
        print(f"[music] {title}: {body}", flush=True)

    status_action = QAction("player: …", music_menu)
    status_action.setEnabled(False)
    music_menu.addAction(status_action)

    start_action = QAction("Start player", music_menu)

    def _start(checked=None):
        # off the Qt thread: the first Start installs Soloist from the CDN
        # (a 14 MB download), and the contract wants a fresh update check at
        # every player Start when auto-update is on.
        def worker():
            result = player.start()
            _notify("Music", result.get("message", ""))
            if not result.get("ok"):
                print(f"[music] start: {result.get('message', '')}", flush=True)
            elif is_soloist and getattr(player, "auto_update", False):
                try:
                    up = player.check_update()
                    if up.get("updated"):
                        _notify("Soloist updated",
                                f"installed {up.get('version', '?')}")
                except Exception as exc:                   # noqa: BLE001
                    print(f"[music] update check: {exc}", flush=True)
        threading.Thread(target=worker, daemon=True).start()
    start_action.triggered.connect(_start)

    stop_action = QAction("Stop player", music_menu)

    def _stop(checked=None):
        result = player.stop()
        _notify("Music", result.get("message", ""))
    stop_action.triggered.connect(_stop)

    music_menu.addAction(start_action)
    music_menu.addAction(stop_action)

    if is_soloist:
        # manual update: same idle-restart rule as the periodic check;
        # downloads run off the Qt thread (tray + avatar must not freeze)
        update_action = QAction("Update Soloist now", music_menu)

        def _update(checked=None):
            def worker():
                try:
                    res = player.update_now()
                except Exception as e:
                    res = {"ok": False, "message": f"update crashed: {e}"}
                _notify("Music", res.get("message") or res.get("reason") or "")
            threading.Thread(target=worker, daemon=True,
                             name="soloist-update-now").start()
        update_action.triggered.connect(_update)
        music_menu.addAction(update_action)

    connect_action = QAction("Connect Spotify…", music_menu)

    def _connect(checked=None):
        if listener is None:
            _notify("Music", "no local OAuth listener — set "
                             "desktop.music.player to soloist/spotifyd/"
                             "external")
            return
        try:
            listener.connect()
        except Exception as e:
            _notify("Music", f"Spotify connect failed: {e}")
    connect_action.triggered.connect(_connect)
    music_menu.addAction(connect_action)

    # song ticker (docs/SPOTIFY_NOTES.md): checkbox persisted like the other
    # tray toggles; live flips go straight to the page over the bridge
    if ticker is not None:
        ticker_action = QAction("Show song ticker", music_menu)
        ticker_action.setCheckable(True)
        ticker_action.setChecked(bool(ticker))

        def _ticker(on):
            appstate.save_music_ticker(bool(on))
            if push_cmd is not None:
                try:
                    push_cmd(f"music:ticker:{1 if on else 0}")
                except Exception:  # noqa: BLE001
                    pass
        ticker_action.toggled.connect(_ticker)
        music_menu.addAction(ticker_action)

    # MPRIS export (riko/music/mpris.py): same persisted-toggle shape as the
    # ticker; flips the live bus name without touching the config.
    if mpris is not None:
        mpris_action = QAction("Media players (MPRIS)", music_menu)
        mpris_action.setCheckable(True)
        mpris_action.setChecked(bool(mpris.running))
        mpris_action.setToolTip(
            "Publish org.mpris.MediaPlayer2.riko on the session bus so the\n"
            "desktop bar's media widget follows her player\n"
            "(desktop.music.mpris: riko|any|off)")

        def _mpris(on):
            appstate.save_music_mpris(bool(on))
            try:
                mpris.set_enabled(bool(on))
            except Exception:  # noqa: BLE001
                pass
        mpris_action.toggled.connect(_mpris)
        music_menu.addAction(mpris_action)

    # Dance to music (docs/DANCE.md round D1): the owner's wish, persisted
    # like the ticker checkbox. WHICH songs she may dance to (playing AND
    # her own player) is decided riko/music/dance.py-side on the session;
    # this box flips the wish and asks the session to re-push the verdict
    # for the CURRENT song — unchecking stops her mid-song, re-checking
    # resumes the groove without waiting for a new music event.
    if dance is not None:
        dance_action = QAction("Dance to music", music_menu)
        dance_action.setCheckable(True)
        dance_action.setChecked(bool(dance))
        dance_action.setToolTip(
            "Groove while a track plays on her own player\n"
            "(desktop.music.dance; tempo: desktop.music.dance_bpm)")
        dance_action.toggled.connect(
            lambda _checked=False, _a=dance_action, cb=on_dance:
            cb is not None and cb(bool(_a.isChecked())))
        music_menu.addAction(dance_action)

    def _refresh():
        st = player.status()
        start_action.setEnabled(not st.get("running"))
        stop_action.setEnabled(bool(st.get("running")))
        if st.get("kind") == "soloist":
            if st.get("key_error"):
                # exact fix-it text is one Start click away (the click
                # notifies it); the menu line stays readable
                status_action.setText("player: Soloist key missing — "
                                      "Start player shows how to create it")
            elif not st.get("binary"):
                status_action.setText("player: Soloist not installed yet "
                                      "(Start installs it from Spotify's CDN)")
            elif st.get("version"):
                line = (f"Soloist {st['version']}, "
                        f"expires {st.get('expiry') or '?'}")
                dl = st.get("days_left")
                if isinstance(dl, int) and dl < 7:
                    line += f" ⚠ {dl}d left"
                if st.get("update_pending"):
                    line += " · update staged, restart pending"
                status_action.setText(line + (" · stopped"
                                              if not st.get("running")
                                              else ""))
            elif st.get("running"):
                status_action.setText(f"player: running (pid {st.get('pid')})")
            else:
                status_action.setText("player: stopped")
            return
        if st.get("setup_needed"):
            status_action.setText("player: spotifyd not installed")
        elif st.get("login_needed"):
            status_action.setText("player: no login yet — Start player "
                                  "prints the authenticate command")
        elif st.get("running"):
            status_action.setText(f"player: running (pid {st.get('pid')})")
        elif st.get("mode") == "external":
            status_action.setText("player: external (you manage spotifyd)")
        else:
            status_action.setText("player: stopped")
    music_menu.aboutToShow.connect(lambda: _refresh())
    _refresh()
    menu.addMenu(music_menu)
    return music_menu


def main():
    # Opt-in Python allocation tracing (RIKO_TRACEMALLOC=1, docs/CONFIG.md):
    # the very first line so startup allocations are captured too. Off costs
    # nothing (one env lookup; tracemalloc is never started).
    memdiag.maybe_start_tracemalloc()
    parser = argparse.ArgumentParser(description="Riko as a floating desktop avatar.")
    parser.add_argument("--asr", choices=["remote", "local", "groq"], help="speech to text (overrides the config)")
    parser.add_argument("--tts", choices=["hub", "none", "openai", "sovits", "fish"], help="her voice (overrides the config)")
    args = parser.parse_args()

    # Line-buffer stdout even when piped to a log file, so tail -f shows things as they happen.
    sys.stdout.reconfigure(line_buffering=True)
    import faulthandler
    # A native crash (PortAudio used to SIGSEGV here when the L key closed
    # the mic stream from the Qt thread mid-read) dies with no Python
    # traceback: this makes even a SIGSEGV/SIGABRT print where it happened.
    faulthandler.enable(file=sys.stderr, all_threads=True)
    faulthandler.register(signal.SIGUSR1)  # kill -USR1 -> python backtrace (hang debugging)

    def _print_exc(etype, value, tb):
        """Print an uncaught exception and KEEP RUNNING: a Qt slot or worker
        thread raising must never be a second 'the app just closes'."""
        traceback.print_exception(etype, value, tb)
        sys.stderr.flush()

    sys.excepthook = _print_exc

    def _print_thread_exc(args):
        print(f"[thread] uncaught exception in {args.thread.name!r}:",
              file=sys.stderr, flush=True)
        _print_exc(args.exc_type, args.exc_value, args.exc_traceback)

    threading.excepthook = _print_thread_exc

    cfg = load_config()
    cfg["asr"] = args.asr or cfg["asr"]
    cfg["tts"] = args.tts or cfg["tts"]

    # Allocator shaping (desktop.memory) — before any thread/audio/Qt work so
    # the BLAS caps precede numpy's first import and mallopt precedes arena
    # growth (docs/CONFIG.md; rationale next to MEMORY_DEFAULTS).
    _mem_tuning = apply_memory_tuning(cfg)
    print(f"[desktop] memory tuning: {_mem_tuning}", flush=True)

    # Chromium memory options (desktop.webengine) — must land in the
    # environment before QApplication boots the WebEngine engine. Logged
    # once here so the effective set is visible in the terminal.
    _webengine_flags = apply_webengine_flags(cfg)
    print(f"[desktop] QTWEBENGINE_CHROMIUM_FLAGS: {_webengine_flags or '(not set)'}",
          flush=True)

    hub = hub_client.check(cfg)  # starts the hub in-process in local mode
    asr.check(cfg, fatal=False)  # typing still works if the ASR box is down
    tts.check(cfg)
    viewer.start(cfg)
    session = Session(cfg, source="desktop")
    # Client-tool channel (docs/ROUNDS.md R2-F): register on the hub, run the
    # tools it asks for, show approvals, and serve the Riko Helper Firefox
    # extension over a local token-authenticated WebSocket.
    runtime, browser, sense = client_tools.start_desktop(cfg, hub_client.get())
    if sense is not None and not sense.awareness.enabled:
        print('[desktop] awareness off — tick "Let her see my desktop" in the '
              "tray to let her see windows/screens and switch workspaces",
              flush=True)
    # Typing + dictation (docs/TYPING.md): ydotool keystroke tools plus the
    # dictation mode that types her speech into a pinned window. Registered
    # through client_tools.register_extra, so it appears with the awareness
    # toggle and vanishes with it. Needs both sense and the client runtime.
    typing_svc = None
    if sense is not None and runtime is not None:
        try:
            from riko import typing as typing_pack
            typing_svc = typing_pack.install(sense, cfg=cfg, bridge=browser,
                                             runtime=runtime)
            session.dictation_filter = typing_svc.route
        except Exception as e:  # noqa: BLE001 — typing off must not kill the app
            print(f"[desktop] typing/dictation unavailable ({e})", flush=True)
    # App editing (docs/TYPING.md): Obsidian Local REST API + Kate tools.
    # Registered through the same client_tools.register_extra hook, so
    # obsidian_* / kate_* / find_file ride the awareness gate too. The
    # diff approvals run through the client-side confirmation path
    # (riko/appedit raises client_tools.NeedConfirmation).
    if sense is not None and runtime is not None:
        try:
            from riko import appedit
            appedit.install(sense, runtime=runtime, bridge=browser)
        except Exception as e:  # noqa: BLE001 — app edit off must not kill the app
            print(f"[desktop] app-editing tools unavailable ({e})", flush=True)
    # Command running (docs/COMMANDS.md): run_command on the PC, read-only
    # allowlist auto-runs, everything else asks with the exact command +
    # directory. Same register_extra hook, so it rides the awareness gate.
    command_pack = None
    if sense is not None and runtime is not None:
        try:
            from riko import commands as commands_mod
            command_pack = commands_mod.install(sense, cfg=cfg,
                                                runtime=runtime,
                                                bridge=browser)
        except Exception as e:  # noqa: BLE001 — commands off must not kill the app
            print(f"[desktop] command tools unavailable ({e})", flush=True)
    # Read-aloud (docs/READ_ALOUD.md): she narrates books/notes/documents in
    # her own voice. Tools ship whenever reading.enabled is on — NOT behind
    # the awareness gate (client_tools register_extra(..., always=True)).
    # The manager owns narration, bookmarks, the local control phrases and
    # the hub reading_resume / reading_start / reading_changed events.
    reading_svc = None
    try:
        from riko import reading as reading_pack
        reading_svc = reading_pack.install(cfg, session=session, sense=sense,
                                           runtime=runtime, bridge=browser)
        if reading_svc is not None:
            session.reading_filter = reading_svc.route
            session.on_new_turn = reading_svc.on_new_turn
            session.reading_event = reading_svc.on_hub_event
            # persona switch mid-book pauses (covers keyword turns, riko-ctl,
            # the web page and the state poller — announce_persona fires here)
            hub_client.set_on_persona_change(
                lambda _active: reading_svc.on_persona_switch())
    except Exception as e:  # noqa: BLE001 — read-aloud off must not kill the app
        reading_svc = None
        print(f"[desktop] read-aloud unavailable ({e})", flush=True)
    # TIDAL on this PC (docs/ANDROID.md round T3): tidal_play_local plays
    # through the owner's installed TIDAL Hi-Fi app over its local API
    # (play-by-id). build_pack also feeds the Music phase below — ONE api
    # instance for tool + duck. Nothing is launched or contacted at
    # startup: the app is only touched when the tool actually runs.
    tidal_pack = None
    try:
        tidal_pack = music_tidal.build_pack(cfg)
        if tidal_pack is not None:
            music_tidal.install(tidal_pack, runtime=runtime, sense=sense,
                                bridge=browser)
    except Exception as e:  # noqa: BLE001 — TIDAL off must not kill the app
        tidal_pack = None
        print(f"[desktop] TIDAL Hi-Fi unavailable ({e})", flush=True)
    hub_client.start_state_poller()  # notice switches made from the web page or another PC
    session.follow_hub_events()  # hub-fired timer replies reach her like normal turns (docs/TIMERS.md D)
    session.greet_on_start()  # she says hello once when the page is ready (desktop.greet_on_start)
    active = hub_client.active_persona() or {}
    print(f"\n=== Riko desktop  |  hub: {hub.url}  |  persona: {active.get('name', '?')}"
          f"  |  ears: {cfg['asr']}  |  voice: {cfg['tts']} ===")

    QGuiApplication.setDesktopFileName(APP_ID)  # becomes the Wayland app_id
    # Roam strip (docs/WALK_MEMORY.md W): the shaped click-through method that
    # works today is XWayland, so under Wayland we run the xcb platform unless
    # the user forced a platform themselves.
    _roam_wanted = str(((cfg.get("desktop") or {}).get("roam") or "off")).lower() == "strip"
    _roam_backend = str(((cfg.get("desktop") or {}).get("roam_backend") or "auto")).lower()
    if _roam_wanted and _roam_backend in ("auto", "xcb") and os.environ.get("WAYLAND_DISPLAY"):
        cur = os.environ.get("QT_QPA_PLATFORM")
        # A session-wide "wayland" default must not defeat the strip: shaped
        # click-through only exists on the X side. Honour a deliberate choice
        # (xcb, or e.g. vnc/offscreen for CI) but upgrade "wayland"/unset to xcb.
        if cur in (None, "", "wayland"):
            os.environ["QT_QPA_PLATFORM"] = "xcb"
            print(f"[roam] forcing QT_QPA_PLATFORM=xcb (XWayland strip with shaped input; was {cur!r})",
                  flush=True)
    app = QApplication([sys.argv[0]])
    app.setApplicationName(APP_ID)
    app.setQuitOnLastWindowClosed(False)  # hiding the window keeps her running in the tray
    signal.signal(signal.SIGINT, lambda *_: app.quit())  # Ctrl+C in the terminal
    _cache_applied, _cache_detail = apply_http_cache_settings(cfg)
    if _cache_applied:
        print(f"[desktop] webengine cache: {_cache_detail}", flush=True)
    keepalive = QTimer()  # lets Python see Ctrl+C while Qt's loop runs
    keepalive.start(250)
    keepalive.timeout.connect(lambda: None)

    # Ask the compositor to float/size/pin her before the window maps (Hyprland only;
    # mapping tiled and resizing afterwards leaves QtWebEngine's surface short).
    # In strip mode the window is override-redirect (unmanaged), so rules don't apply.
    # The size is the base window x the persona's saved scroll-to-size, so the
    # scroll = window-size feature starts from where the owner left off.
    d = cfg.get("desktop") or {}
    base_w, base_h = int(d.get("width", 420)), int(d.get("height", 680))
    # permanent speech-bubble band above her head (docs/TOUCH.md "Speech
    # bubble headroom"): added ON TOP at every window size, from launch,
    # never grown or shrunk while she talks. Only the BODY size above is
    # her size; persisted state is the scale, so this can change between
    # launches without her pixels drifting.
    headroom = avatar_scale.headroom_px(d.get("bubble_headroom",
                                               avatar_scale.HEADROOM_DEFAULT))
    pid0 = (hub_client.active_persona() or {}).get("id") or "default"
    scale0 = avatar_scale.clamp_scale(appstate.load_scale(pid0) or d.get("avatar_scale", 1.0))
    win_w, win_h = round(base_w * scale0), avatar_scale.window_height(base_h, scale0, headroom)
    ruled = False if _roam_wanted else _hyprland_rule(win_w, win_h)
    win = AvatarWindow(cfg, scale=scale0, headroom=headroom)
    win.on_focus = hub_client.note_chat_read  # focus = her chat was seen (docs/TIMERS.md D)
    # Approvals answered by a physical key in her window resolve on key
    # RELEASE (the injected Enter must not collide with the held approval
    # Enter on the Wayland seat — see make_approval_key_handler).
    win.approval_keys = make_approval_key_handler(win, runtime)
    bridge = Bridge()
    roamc = RoamController(win, cfg, scale=scale0)
    win.roam_strip = False
    roamc.filter = _NativeFilter(roamc)   # RoamController keeps it alive: Qt does not own it
    app.installNativeEventFilter(roamc.filter)

    # ── Touch & posing (docs/TOUCH.md) ─────────────────────────────────
    # The page recognises pat/poke/tickle/grab and POSTs /control/touch;
    # we forward to the hub OFF every HTTP/Qt thread and play whatever she
    # decides to say like any other reply. The sit-edge watcher arms on
    # drags and at startup only (4 Hz, 3 s — never continuously).
    touch_cfg = (((cfg.get("desktop") or {}).get("touch")) or {})

    def forward_touch(kind, part=None, hold_ms=None):
        def worker():
            try:
                reply = hub_client.get().touch(kind, part=part, hold_ms=hold_ms)
            except Exception as e:  # hub down / old hub: local reaction stands alone
                print(f"[touch] forward {kind} failed: {type(e).__name__}: {e}",
                      flush=True)
                return
            session.play_touch(reply)
        threading.Thread(target=worker, daemon=True).start()

    sit_edge = SitEdgeMonitor(win, touch_cfg)

    def _sit_cmd(cmd):
        bridge.command.emit(cmd)   # on_command forwards to the page (Qt thread)
        forward_touch("sit" if cmd.startswith("sit:") else "stand")
    sit_edge.on_cmd = _sit_cmd
    win.sit_watch = sit_edge.arm
    win.sit_release = sit_edge.released   # any release = a new drag window
    sit_edge.arm()                    # where is she sitting right now?
    QTimer.singleShot(2500, sit_edge.arm)   # ... and once the page posts hips

    def show_window():
        win.band_dirty = True   # (re)shape the bubble-band click-through mask
        if roamc.enabled and not roamc.in_strip:
            roamc.enter_strip()      # strip flags + size + bottom-edge placement
            if roamc.in_strip:
                win.roam_strip = True
                win.activateWindow()
                hub_client.note_chat_read()  # the owner sees her chat (docs/TIMERS.md D)
                return
        win.show()
        win.raise_()
        win.activateWindow()
        hub_client.note_chat_read()  # the owner sees her chat (docs/TIMERS.md D)

    def toggle_window():
        win.hide() if win.isVisible() else show_window()

    def on_command(cmd):  # runs on the Qt thread
        if cmd == "type":
            show_window()
            win.input_open = True
            win.js("window.riko && riko.openInput()")
        elif cmd == "hide-input":
            win.js("window.riko && riko.closeInput()")
        elif cmd == "wave":
            win.js(WAVE_JS)
        elif cmd in ("toggle", "show", "hide"):
            {"toggle": toggle_window, "show": show_window, "hide": win.hide}[cmd]()
        elif cmd == "quit":
            app.quit()
        elif cmd.startswith("listen-ui:"):  # reflect a mode change on the tray
            always = cmd.partition(":")[2] == "always"
            listen_action.setChecked(always)
            tray.setToolTip("Riko — always listening (L switches back)" if always else "Riko")
            # the name gate only bites in always mode: re-tick + re-enable
            sync_name_gate_action(name_gate_action, session)
        elif cmd.startswith("namegate-ui:"):  # the name-gate tick changed
            # (tray click, riko-ctl or a control phrase): same Qt thread rule
            sync_name_gate_action(name_gate_action, session)
        elif cmd.startswith("awareness-ui:"):  # reflect an awareness toggle
            # made by the set_desktop_awareness tool (worker thread) onto the
            # Qt thread, exactly like listen-ui above
            sense_action.setChecked(cmd.partition(":")[2] == "on")
        elif cmd.startswith("dictation-ui:"):  # reflect a dictation toggle
            # made by the set_dictation tool, riko-ctl or the speech router
            on = cmd.partition(":")[2] == "on"
            dictation_action.setChecked(on)
            tray.setToolTip("Riko — dictating" if on else "Riko")
        elif cmd.startswith("reading-ui:"):  # read-aloud state → the tray
            # submenu (docs/READ_ALOUD.md): shown only while a session exists
            state = cmd.partition(":")[2]
            reading_menu_update(
                reading_parts, state,
                reading_svc.status() if reading_svc is not None else None)
        elif cmd == "reset-size":  # tray Reset size: the page resets scale +
            # camera and POSTs scale 1.0 back through /control/avatar-scale
            win.js("window.riko && riko.resetSize && riko.resetSize()")
        elif cmd.startswith("avatar-scale:"):  # scroll = zoom her (see below)
            parts = cmd.split(":")             # final:window:gesture-flag:save-owner
            try:
                request_avatar_scale(float(parts[1]), float(parts[2]),
                                     parts[3] == "1",
                                     parts[4] if len(parts) > 4 and parts[4] else None)
            except (ValueError, IndexError):
                pass
        elif cmd.startswith("sit:") or cmd == "stand":
            # sit-on-edge verdicts (docs/TOUCH.md): the page pins her hips
            # to the line / blends back to standing
            viewer.emit("command", cmd=cmd)
            win.js(f"window.riko && riko.onCommand && riko.onCommand({json.dumps(cmd)})")
        elif cmd.startswith("touch-mode:"):  # tray ▸ Touch reactions → page
            mode = cmd.partition(":")[2]
            act = touch_actions.get(mode)
            if act is not None:
                act.setChecked(True)
            viewer.emit("command", cmd=cmd)
            win.js(f"window.riko && riko.onCommand && riko.onCommand({json.dumps(cmd)})")
        elif cmd == "custom-animations:reload":  # hub list refreshed → page re-reads
            # /custom-animations.json (docs/SELF_ANIMATION.md). Emitted from
            # this Qt thread; the FETCH happened on a hub thread — Qt never
            # blocks on the hub here.
            viewer.emit("command", cmd=cmd)
            win.js(f"window.riko && riko.onCommand && riko.onCommand({json.dumps(cmd)})")
        elif cmd.startswith("dance:"):  # tray ▸ Dance to music + the
            # session's dance:state page commands (docs/DANCE.md D1) —
            # same bridge as music:* below: an un-forwarded command falls
            # off the end of on_command and the page never hears the
            # groove switch.
            viewer.emit("command", cmd=cmd)
            win.js(f"window.riko && riko.onCommand && riko.onCommand({json.dumps(cmd)})")
        elif cmd.startswith("music:"):  # tray ▸ Show song
            # ticker, any music:* — live bug 2026-11-12: these
            # were emitted onto this bridge but no branch forwarded them —
            # the command fell off the end of on_command and the page never
            # hid the bar.
            viewer.emit("command", cmd=cmd)
            win.js(f"window.riko && riko.onCommand && riko.onCommand({json.dumps(cmd)})")

    bridge.command.connect(on_command, Qt.ConnectionType.QueuedConnection)

    # ── Custom keyframe animations (docs/SELF_ANIMATION.md) ────────────
    # The desktop caches the ACTIVE persona's hub list; the page serves it
    # through the viewer. Refresh runs on helper/hub threads (startup kick,
    # state poller via announce_persona, events follower via
    # session._on_animations_changed); the page is only pinged through the
    # Qt bridge signal, so the Qt thread never touches the hub.
    hub_client.set_on_custom_animations(
        lambda count: bridge.command.emit("custom-animations:reload"))
    threading.Thread(target=hub_client.refresh_custom_animations,
                     daemon=True, name="riko-anims").start()

    # ── Scroll = zoom her ────────────────────────────────────────────────
    # The PAGE renders the zoom every frame (client/js/scale.js): the wheel
    # glides her VISUAL scale in-page, and the real window only moves at
    # gesture boundaries — ONE headroom grow on the first wheel event
    # ({gesture: true, window: target x 1.6}) and ONE fit once the wheel
    # has been quiet 400 ms ({gesture: false, window: final}); the page
    # re-frames its camera the moment the canvas size lands, so both window
    # moves are invisible (pixels-per-metre + feet pixels unchanged).
    # /control/avatar-scale carries {scale, window, gesture}.
    # Under Hyprland Wayland clients cannot size or place themselves, so
    # resize AND move go through the compositor for HER OWN window only, as
    # ONE batched hyprctl request over CACHED window + monitor state
    # (riko/avatar_scale.HyprlandSizer; Lua hl.dsp.window.* selected by
    # address, legacy hyprlang by class — syntax picked with
    # riko/desktop_sense's config-style detection, v0.56.2 batch semantics
    # source-verified). That IO is plain subprocesses, so the HTTP thread
    # runs it inline and the POST's JSON answers {window, max}: the page
    # keeps its headroom and its fit clamp honest from those numbers. Qt
    # paths (X11 resize/move, the roam strip's band) hop to the Qt thread
    # through the bridge and COALESCE on a trailing timer; GNOME may refuse
    # the move — the resize still happens. Clamping to the monitor lives in
    # the pure math: past the fit limit the size stops growing, nothing
    # else changes.
    scale_state = {"want": None, "applied": None, "cur": scale0}
    scale_sizer = (avatar_scale.HyprlandSizer(base_w, base_h, APP_ID,
                                              headroom=headroom)
                   if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")
                   else None)
    # persona-aware scale applier (riko/avatar_scale.PersonaScaleDesk):
    # persists the APPLIED scale (never the request — an avatar_scale.json
    # from before the bubble band can sit above the monitor-fit ceiling)
    # and stamps the persona a gesture belongs to, so the end-of-gesture
    # fit cannot save under a persona that was merely active when it landed.
    scale_desk = avatar_scale.PersonaScaleDesk(
        scale_sizer, lambda: (hub_client.active_persona() or {}).get("id"))
    scale_desk.cur = scale0

    def _note_scale_persona(active):
        # desktop-initiated switch: scale_state['cur'] follows the NEW
        # persona's saved size; the page's forced re-post moves the window.
        try:
            scale_state["cur"] = scale_desk.note_persona((active or {}).get("id"))
        except Exception:
            pass
        return active

    _switch_persona_inner = session.switch_persona

    def _switch_persona_scaled(name, _f=_switch_persona_inner):
        return _note_scale_persona(_f(name))
    # instance attribute so persona_next's internal call is covered too
    session.switch_persona = _switch_persona_scaled
    scale_timer = QTimer()
    scale_timer.setSingleShot(True)
    scale_timer.setInterval(120)

    # ── Speech-bubble band mask (docs/TOUCH.md) ──────────────────────────
    # The bubble band is part of the window from launch (no grow/restore
    # dance at talk time). What IS dynamic: which px of it are interactive.
    # The page's /control/bbox posts carry her live body rect + islands
    # (bubble included); a 10 Hz Qt-thread timer turns the newest post into
    # the window's input mask so the EMPTY band passes clicks through to
    # the windows behind while she and the bubble stay clickable.
    def refresh_band_mask():
        if not win.band_dirty or roamc.in_strip or not win.isVisible():
            return
        win.band_dirty = False
        win.rebuild_band_mask()
    band_timer = QTimer()
    band_timer.start(100)
    band_timer.timeout.connect(refresh_band_mask)

    def apply_avatar_scale(scale, window_scale=None, save_owner=None):
        """Qt thread: put the window (or the roam strip) at the request.
        `scale` is her final size; `window_scale` is what the canvas needs
        right now — headroom above `scale` mid-gesture, == scale at the
        fit. `save_owner` is the persona id this scale persists under
        (None = persist nothing; the bridge stamps it so a fit landing
        after a persona switch still saves the persona that was zoomed)."""
        s = avatar_scale.clamp_scale(scale)
        ws = avatar_scale.clamp_window_scale(
            scale if window_scale is None else window_scale)
        scale_state["cur"] = s
        scale_desk.cur = s
        if roamc.in_strip:
            roamc.set_scale(avatar_scale.clamp_scale(ws))  # band follows, bottom anchored
        else:
            scr = win.screen() or QGuiApplication.primaryScreen()
            g = scr.availableGeometry()
            x, y, w, h = avatar_scale.scaled_geometry(
                (g.x(), g.y(), g.width(), g.height()),
                (win.x(), win.y(), win.width(), win.height()), base_w, base_h,
                ws, max_scale=avatar_scale.WINDOW_SCALE_MAX, extra_h=headroom)
            win.resize(w, h)
            win.move(x, y)   # grow upward from the feet where the WM allows it
            win.band_dirty = True   # the band's interactive px moved with h
        if save_owner is not None:
            appstate.save_scale(save_owner, s)

    def request_avatar_scale(scale, window_scale=None, gesture=False, save_owner=None):
        """Newest request (bridge thread == Qt thread here). Grow requests
        and the final fit land through the same coalescer; the trailing
        timer always applies the newest, so the fit can never be lost."""
        scale_state["want"] = (round(float(scale), 4),
                               round(float(scale if window_scale is None else window_scale), 4),
                               bool(gesture), save_owner)
        if not scale_timer.isActive():
            _scale_apply_want()
        scale_timer.start()   # trailing catch-up for anything newer

    def _scale_apply_want():
        if scale_state["want"] != scale_state["applied"]:
            s, ws, _gesture, save_owner = scale_state["want"]
            apply_avatar_scale(s, ws, save_owner=save_owner)
            scale_state["applied"] = scale_state["want"]

    def _scale_timer_fire():
        _scale_apply_want()
        if scale_state["want"] != scale_state["applied"]:
            scale_timer.start()   # newer still? keep catching up
    scale_timer.timeout.connect(_scale_timer_fire)
    roamc.on_leave = lambda: apply_avatar_scale(scale_state["cur"])

    def control(cmd, args=None):  # runs on the HTTP thread; args is the JSON body
        args = args or {}
        if cmd == "talk":
            session.talk_toggle()
        elif cmd == "talk-start":
            session.talk_start()
        elif cmd == "talk-stop":
            session.talk_stop()
        elif cmd == "animation-ready":
            # page fetched + parsed a generated (vrma) animation and put it
            # in the director library (Round M2 preview hold handshake)
            name = str(args.get("name", "")).strip()
            if name:
                hub_client.mark_animation_ready(name)
        elif cmd == "forget":
            session.forget()
        elif cmd == "persona":
            name = str(args.get("name", "")).strip()
            if not name:
                return {"ok": False, "error": "persona: give a name, e.g. riko-ctl persona asuka"}
            try:
                active = session.switch_persona(name)  # speaks the greeting on the worker
            except hub_client.HubError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "persona": active["name"]}
        elif cmd == "persona-next":
            try:
                active = session.persona_next()  # cycle to the next persona (wraps)
            except hub_client.HubError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "persona": active["name"]}
        elif cmd == "personas":
            try:
                listed = hub_client.get().personas()
            except hub_client.HubError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True,
                    "active": (hub_client.active_persona() or {}).get("id"),
                    "personas": [{"id": p["id"], "name": p["name"]} for p in listed]}
        elif cmd == "input-opened":
            win.input_open = True
            print("[ctl] input opened", flush=True)
        elif cmd == "input-closed":
            win.input_open = False
            print("[ctl] input closed", flush=True)
        elif cmd == "status":
            return {"ok": True, "recording": session.recorder.recording,
                    "visible": win.isVisible(), "listen_mode": session.listen_mode,
                    "name_gate": session.name_gate,
                    "avatar_scale": scale_state["cur"],
                    "dictation": typing_svc.dictation.status() if typing_svc else None,
                    "reading": (reading_svc.status() if reading_svc is not None
                                else {"state": "idle", "enabled": False})}
        elif cmd == "mem":
            # riko-ctl mem: write the on-demand diagnostics report
            # (riko/memdiag.py). Runs on the HTTP thread; gc.get_objects() in
            # the report pauses allocation for a moment — opt-in command only.
            path, tracing = memdiag.write_report(app=QApplication.instance(),
                                                 session=session)
            return {"ok": True, "report": str(path), "tracemalloc": tracing}
        elif cmd == "name-gate":
            # riko-ctl name-gate on|off (and the `riko-ctl listen name-gate`
            # spelling): always-listen only — the gate never bites
            # push-to-talk, but the setting persists for when always returns
            want = str(args.get("enabled", "")).strip().lower()
            if want in ("on", "true", "1", "yes"):
                session.set_name_gate(True)
            elif want in ("off", "false", "0", "no"):
                session.set_name_gate(False)
            elif want:
                return {"ok": False, "error": "name-gate: on | off"}
            bridge.command.emit(f"namegate-ui:{'on' if session.name_gate else 'off'}")
            return {"ok": True, "name_gate": session.name_gate,
                    "listen_mode": session.listen_mode}
        elif cmd == "listen-mode":
            want = str(args.get("mode", "")).strip().lower()
            if want:
                if want not in ("push_to_talk", "always"):
                    return {"ok": False, "error": "listen-mode: push_to_talk | always"}
                session.set_listen_mode(want)
            else:
                session.toggle_listen_mode()
            return {"ok": True, "listen_mode": session.listen_mode}
        elif cmd in ("approve", "deny"):
            if runtime is None:
                return {"ok": False, "error": "client tools are off (desktop.client.enabled: false)"}
            return runtime.approve_hook() if cmd == "approve" else runtime.deny_hook()
        elif cmd == "approval-pending":
            return {"ok": True, "pending": runtime.pending_approval() if runtime else None}
        elif cmd in ("desktop-sense", "desktop-awareness"):
            # docs/DESKTOP_SENSE.md: the privacy master toggle (the same
            # single path as the tray checkbox and the set_desktop_awareness
            # tool: flip + persist + re-register live + tray tick;
            # riko-ctl desktop-sense [on|off])
            if sense is None:
                return {"ok": False, "error": "desktop awareness is unavailable on this PC"}
            want = str(args.get("enabled", "")).strip().lower()
            if want in ("on", "true", "1", "yes"):
                return {"ok": True, "enabled": _awareness_apply(True)}
            elif want in ("off", "false", "0", "no"):
                return {"ok": True, "enabled": _awareness_apply(False)}
            elif want:
                return {"ok": False, "error": "desktop-sense: on | off"}
            return {"ok": True, "enabled": sense.awareness.enabled}
        elif cmd in ("dictation", "dictation-mode"):
            # docs/TYPING.md §8: riko-ctl dictation on|off (the same path as
            # the tray checkbox; the pin is whatever window is focused now)
            if typing_svc is None:
                return {"ok": False, "error": "dictation needs desktop "
                         "awareness + client tools (desktop awareness off?)"}
            want = str(args.get("enabled", "")).strip().lower()
            try:
                if want in ("on", "true", "1", "yes"):
                    _dictation_apply(True)
                elif want in ("off", "false", "0", "no"):
                    _dictation_apply(False)
                elif want:
                    return {"ok": False, "error": "dictation: on | off"}
            except Exception as e:  # ToolError etc. from the engine
                return {"ok": False, "error": str(e)}
            bridge.command.emit(f"dictation-ui:{'on' if typing_svc.dictation.on else 'off'}")
            return {"ok": True, **typing_svc.dictation.status()}
        elif cmd == "stop-typing":
            if typing_svc is None:
                return {"ok": False, "error": "typing tools are off"}
            return {"ok": True, "note": typing_svc.engine.stop()}
        elif cmd == "read":
            # riko-ctl read <sub> (docs/READ_ALOUD.md)
            if reading_svc is None:
                return {"ok": False,
                        "error": "read-aloud is off (reading.enabled: false)"}
            sub = str(args.get("action") or "status").strip().lower()
            ctl_map = {"pause": "pause", "resume": "resume", "stop": "stop",
                       "next": "next_paragraph", "back": "previous_paragraph",
                       "next-chapter": "next_chapter",
                       "prev-chapter": "previous_chapter", "status": None}
            if sub not in ctl_map:
                return {"ok": False, "error": "read: pause|resume|stop|next|back|"
                                              "next-chapter|prev-chapter|status"}
            try:
                if ctl_map[sub] is None:
                    return {"ok": True, **reading_svc.status()}
                return {"ok": True, **reading_svc.control(ctl_map[sub])}
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": str(e)}
        elif cmd.startswith("read_"):
            # app-local shortcuts (desktop.shortcuts, never Super): the page
            # POSTs /control/<action> straight from its key handler
            if reading_svc is None:
                return {"ok": False,
                        "error": "read-aloud is off (reading.enabled: false)"}
            ctl_map = {"read_stop": "stop", "read_next": "next_paragraph",
                       "read_back": "previous_paragraph",
                       "read_next_chapter": "next_chapter",
                       "read_prev_chapter": "previous_chapter"}
            if cmd == "read_toggle":
                action = ("pause" if reading_svc.state == "reading" else "resume")
            else:
                action = ctl_map.get(cmd)
            if action is None:
                return {"ok": False, "error": f"unknown command {cmd}"}
            try:
                return {"ok": True, **reading_svc.control(action)}
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": str(e)}
        elif cmd == "browser-status":
            on = bool(browser and browser.connected())
            return {"ok": True, "enabled": runtime is not None, "connected": on,
                    "extension": browser.extension_name() if on else "",
                    "ws_port": (d.get("client") or {}).get("browser_port",
                                                           client_tools.DEFAULT_BROWSER_PORT)}
        elif cmd == "browser-token":
            return {"ok": True, "token": client_tools.browser_token(),
                    "port": (d.get("client") or {}).get("browser_port",
                                                        client_tools.DEFAULT_BROWSER_PORT),
                    "connected": bool(browser and browser.connected())}
        elif cmd == "obsidian-key":
            # docs/TYPING.md: the Obsidian Local REST API key lands in
            # ~/.config/riko/obsidian.json (0600) — tray "Obsidian…" or
            # `riko-ctl obsidian-key [key]`. Never echoed back, never to the hub.
            from riko.appedit import obsidian as _ob
            key = str(args.get("key", "")).strip()
            if key:
                try:
                    _ob.save_key(key)
                except Exception as e:      # ToolError on an empty/blank key
                    return {"ok": False, "error": str(e)}
                return {"ok": True, "set": True}
            return {"ok": True, "set": _ob.key_is_set()}
        elif cmd == "history-import":
            msgs = args.get("messages")
            if not isinstance(msgs, list) or not msgs:
                return {"ok": False, "error": 'history-import: send {"messages": [{"role","content"}, ...]}'}
            try:
                n = hub_client.get().import_history(msgs)
            except hub_client.HubError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "imported": n}
        elif cmd == "body-capabilities":
            # the avatar page reports the gesture library it can play right
            # now (built-ins + .vrma drop-ins, docs/BODY.md §1/§5)
            if runtime is None:
                return {"ok": False, "error": "client tools are off (desktop.client.enabled: false)"}
            return runtime.set_body(args)
        elif cmd == "walk-state":
            # roam strip (docs/WALK_MEMORY.md W): remember where she stopped
            x = args.get("x")
            if x is not None and not roam_state.save_x(x):
                return {"ok": False, "error": f"bad walk-state x: {x!r}"}
            return {"ok": True}
        elif cmd == "bbox":
            return handle_bbox_post(win, roamc, args)
        elif cmd == "touch":
            # the page's gesture recogniser (docs/TOUCH.md): forward to the
            # hub on a worker thread — this HTTP thread never waits on it
            kind = str(args.get("kind") or "")
            if kind not in TOUCH_KINDS:
                return {"ok": False, "error": f"unknown touch kind {kind!r}"}
            part = args.get("part")
            part = str(part)[:32] if part else None
            hold = args.get("hold_ms")
            hold_ms = (float(hold) if isinstance(hold, (int, float))
                       and not isinstance(hold, bool) else None)
            forward_touch(kind, part, hold_ms)
            return {"ok": True}
        elif cmd == "sit-state":
            # the page finished blending the sit pose in/out (docs/TOUCH.md)
            win.sit_state["sitting"] = bool(args.get("sitting"))
            print(f"[touch] sit-state: {'sitting' if win.sit_state['sitting'] else 'standing'}",
                  flush=True)
            return {"ok": True}
        elif cmd == "dance-state":
            # D3 page diagnostic: store (viewer already did) + mirror on change
            return dance_state_cmd(args)
        elif cmd in ("music-control", "music-state"):
            # song ticker: page's transport button / late-open seed. Module-
            # level music_control_cmd (unit-tested; bug E regression).
            return music_control_cmd(cmd, args)
        elif cmd == "avatar-scale":
            # scroll over her = her zoom: the PAGE renders the visual zoom
            # every frame and asks the desktop only for WINDOW moves at
            # gesture boundaries — {scale: final size (persisted at the
            # fit), window: the scale the canvas needs (headroom during the
            # gesture, == scale at the fit), gesture: bool}. Numbers only;
            # the band clamps live in riko/avatar_scale so page and desktop
            # can't drift apart. The reply carries the window scale really
            # applied and the monitor-fit ceiling for final scales; on
            # Hyprland PersonaScaleDesk persists the APPLIED scale under the
            # persona the gesture belongs to (see its docstring + the
            # persona-switch rule in docs/TOUCH.md).
            try:
                s = float(args.get("scale"))
                w = float(args.get("window", args.get("scale")))
            except (TypeError, ValueError):    # missing, None or text
                return {"ok": False, "error": "avatar-scale: numeric scale (0.4 - 2.5)"}
            if s != s or s in (float("inf"), float("-inf")) \
                    or w != w or w in (float("inf"), float("-inf")):
                return {"ok": False, "error": "avatar-scale: numeric scale (0.4 - 2.5)"}
            s = avatar_scale.clamp_scale(s)
            w = avatar_scale.clamp_window_scale(w)
            gesture = bool(args.get("gesture"))
            if scale_sizer is not None and not roamc.in_strip:
                # Wayland cannot self-size: compositor IO is subprocesses
                # only, fine on this thread; one batched hyprctl per apply
                # over the sizer's cached window + monitor state.
                res = scale_desk.apply(s, w, gesture)
                if res.get("final") is not None:
                    scale_state["cur"] = res["final"]
                    # the band kept its px through the gesture; her body
                    # region moved, so re-shape the click-through mask from
                    # the page's next bbox post
                    win.band_dirty = True
                return res
            # Qt path (X11 resize/move, the roam strip's band): same persona
            # stamping, carried through the bridge so the coalesced Qt apply
            # saves under the persona the gesture belongs to.
            pid = (hub_client.active_persona() or {}).get("id") or "default"
            owner = scale_desk.claim_save(pid, gesture)
            bridge.command.emit(f"avatar-scale:{s:.4f}:{w:.4f}:{'1' if gesture else '0'}"
                                f":{owner or ''}")
            if not gesture:
                scale_state["cur"] = s  # the Qt apply lands momentarily
            return {"ok": True, "scale": s, "window": w,
                    "max": avatar_scale.SCALE_MAX}
        elif cmd in PAGE_CMDS:  # type / hide-input / toggle / show / hide / quit / wave
            bridge.command.emit(cmd)
        else:
            return {"ok": False, "error": f"unknown command {cmd!r}"}
        return {"ok": True}

    viewer.on_say(session.submit_text)
    viewer.on_control(control)

    # Tray menu (shows up if your bar has a tray, e.g. waybar / DMS).
    # Labels name the configured keys; viewer.start() above already resolved the
    # same map and printed any warnings, so this pass stays quiet.
    sc, _ = shortcuts.resolve(d.get("shortcuts"), warn=False)

    def keys(action):
        return ", ".join(sc.get(action) or [])

    def hint(action, verb=""):  # ' (hold Space)' / ' (Ctrl+Q)' / '' when disabled
        k = keys(action)
        return f"  ({verb}{k})" if k else ""

    tray = QSystemTrayIcon(_tray_icon())
    tray.setToolTip("Riko")
    menu = QMenu()

    # Persona submenu: rebuilt every time it opens, so it tracks the hub
    # (keyword switches, the web page, another PC) without any polling here.
    # Exclusive check marks + triggered(checked)-safe id binding: see
    # build_persona_menu (owner bug: switching from the tray did nothing).
    build_persona_menu(menu, session)

    # Always listen: hands-free VAD ears with no listening pill, vs today's
    # hold-Space push-to-talk. Checkable; the check + tooltip also follow
    # toggles made by the L shortcut, riko-ctl or the page (listen-ui event).
    listen_action = QAction(f"Always listen{hint('listen_mode')}", menu)
    listen_action.setCheckable(True)
    listen_action.setToolTip("hands-free ears: no pill while she hears you; "
                             "pauses while she speaks")
    listen_action.triggered.connect(lambda checked=None: session.toggle_listen_mode())

    # Name gate: with always-listen on, ignore utterances that don't say the
    # active persona's name (its hub name/keywords plus listen.name_aliases).
    # Lives right under the ears switch; greyed out in push-to-talk.
    name_gate_action = build_name_gate_action(menu, session)

    # Desktop awareness (docs/DESKTOP_SENSE.md): "Let her see my desktop" —
    # the privacy master toggle. Off (the default) she only has the
    # awareness status/toggle tools; any toggle (tray, tool, riko-ctl) goes
    # through runtime.awareness_toggle, which re-registers the catalogue with
    # the hub right away — no restart.
    def _awareness_apply(enabled):
        """Single toggle path for tray/tool/ctl; returns the applied state."""
        if runtime is not None and getattr(runtime, "awareness_toggle", None):
            return bool(runtime.awareness_toggle(bool(enabled)))
        if sense is None:
            return False
        new = sense.awareness.set(bool(enabled))  # client tools off: persist only
        print(f"[desktop] desktop awareness {'on' if new else 'off'}", flush=True)
        return new

    sense_action = build_sense_action(menu, sense, _awareness_apply)
    if runtime is not None:
        # tool/ctl toggles run on worker threads: the tick lands on the Qt
        # thread through the same queued bridge as listen-ui
        runtime.awareness_tray = lambda new: bridge.command.emit(
            f"awareness-ui:{'on' if new else 'off'}")

    # Dictation (docs/TYPING.md §8): the tray checkbox + 'Stop typing'.
    # The mode itself lives in riko/typing; the checkbox follows toggles
    # made by the tool / riko-ctl / control phrases through dictation-ui.
    def _dictation_apply(enabled):
        """Single dictation toggle path (tray/ctl): returns applied state."""
        if typing_svc is None:
            return False
        (typing_svc.dictation.start() if enabled
         else typing_svc.dictation.stop())
        return bool(typing_svc.dictation.on)

    def _dictation_notice(msg):
        """The small local notice beside her (no hub turn): a HUD line +
        terminal + honest checkbox/tooltip state."""
        print(f"[dictation] {msg}", flush=True)
        viewer.emit("heard", text=f"🎤 {msg}")
        if typing_svc is not None:
            bridge.command.emit(
                f"dictation-ui:{'on' if typing_svc.dictation.on else 'off'}")

    if typing_svc is not None:
        typing_svc.dictation.notice = _dictation_notice
    dictation_action = build_dictation_action(menu, typing_svc, _dictation_apply)
    stop_typing_action = build_stop_typing_action(menu, typing_svc, command_pack)

    # ── Touch reactions (docs/TOUCH.md): Off / Quiet / Chatty ───────────
    # Writes the hub's touch.mode — the SAME settings block the web
    # Settings ▸ Touch card edits — then echoes `touch-mode:<m>` through
    # the bridge: tray tick + page (instant reactions on/off) land on one
    # truth. The hub owns the value: startup re-reads it below, so changes
    # made in the web UI while we run stay honest after the next start.
    touch_menu = QMenu("Touch reactions", menu)
    touch_group = QActionGroup(touch_menu)
    touch_actions: dict = {}
    for _mode, _label in (("off", "Off"), ("quiet", "Quiet"), ("chatty", "Chatty")):
        _act = touch_menu.addAction(_label)
        _act.setCheckable(True)
        _act.setActionGroup(touch_group)
        _act.triggered.connect(lambda checked, m=_mode: set_touch_mode(m))
        touch_actions[_mode] = _act

    def set_touch_mode(mode):
        def worker():   # hub PUT off the Qt thread
            try:
                hub_client.get().save_touch_mode(mode)
            except Exception as e:
                tray.showMessage("Riko", f"touch mode not saved: {e}", 6000)
            bridge.command.emit(f"touch-mode:{mode}")
        threading.Thread(target=worker, daemon=True).start()

    def touch_sync():   # startup: the hub's mode -> tray tick + the page
        try:
            st = hub_client.get().settings() or {}
            mode = str((st.get("touch") or {}).get("mode") or "quiet")
        except Exception:
            mode = "quiet"
        bridge.command.emit(f"touch-mode:{mode if mode in touch_actions else 'quiet'}")
    threading.Thread(target=touch_sync, daemon=True).start()

    # ── Music phase 1 + Soloist (docs/SPOTIFY_NOTES.md, docs/SOLOIST.md) ──
    # The Connect device keeps the fixed name "Riko" (never the persona —
    # persona-named players confused the LLM live 2026-11-11). Default
    # player: Spotify's official headless Soloist (librespot players lost
    # audio keys 2026-11-11); `player: spotifyd` keeps the legacy path and
    # legacy `spotifyd: managed|external|off` still works when `player` is
    # absent. spotifyd and Soloist are never both managed. While she speaks
    # the player's volume dips (Soloist over its loopback WebSocket, else
    # MPRIS — both silent no-ops when unavailable). The OAuth listener on
    # 127.0.0.1:8911 catches Spotify's redirect for the hub (loopback is
    # the only plain-HTTP redirect Spotify allows).
    music_cfg = (cfg.get("desktop") or {}).get("music") or {}
    # The Connect name must match what the hub's prompt and Settings teach
    # ("the device named Riko is the desktop player").
    music_device = str(music_cfg.get("device_name") or "Riko")
    music_kind = music_soloist.select_player(music_cfg)
    if music_kind == "spotifyd":
        # legacy path: SpotifydPlayer reads desktop.music.spotifyd, so
        # hand it the mode this selection implies
        music_player = music_spotifyd.SpotifydPlayer(
            {**music_cfg, "spotifyd": "managed"}, music_device)
        music_duck = music_spotifyd.MprisDuck(
            music_cfg.get("duck_volume", music_spotifyd.DEFAULT_DUCK_FRACTION))
    else:
        music_player = music_soloist.SoloistPlayer(music_cfg, music_device)
        _duck_fraction = music_cfg.get(
            "duck_volume", music_soloist.DEFAULT_DUCK_FRACTION)
        music_duck = music_soloist.CompositeDuck(
            music_soloist.SoloistDuck(_duck_fraction, ws=music_player.ws),
            music_spotifyd.MprisDuck(_duck_fraction))
    if music_player.mode == "off" and tidal_pack is not None:
        # TIDAL Hi-Fi under her voice with desktop.music off (nothing was
        # wired above): MPRIS when the app exports one — its Volume is
        # READ-WRITE and bridged to the web player (9.0.1 source) — else
        # the API duck (PUT /player/volume, exact restore). One player, one
        # duck owner, always.
        music_duck = (music_spotifyd.MprisDuck(music_cfg.get(
            "duck_volume", music_spotifyd.DEFAULT_DUCK_FRACTION))
            if tidal_pack.app_cfg.get("mpris") else tidal_pack.duck)
    elif music_player.mode != "off" and tidal_pack is not None \
            and not tidal_pack.app_cfg.get("mpris"):
        # the app's MPRIS is off in its OWN settings: the MprisDuck above
        # cannot see it — chain the API duck next to the music duck
        # (different players; MprisDuck already covers tidal-hifi when
        # the app exports MPRIS — never a second duck for it)
        music_duck = music_tidal.DuckChain(music_duck, tidal_pack.duck)
    music_hooked = music_player.mode != "off" or tidal_pack is not None
    # ── round MA4 (docs/MUSIC_ASSISTANT.md): the PC as a Music Assistant
    # player. The official MA desktop companion hosts a Sendspin player;
    # while it runs with that player on, the client registers it as
    # music_player (the Show's MA2 field) and the hub routes TIDAL there
    # (TIDAL Hi-Fi stays the fallback). Re-checked every 30 s. Its duck,
    # the ticker and the dance follow the PC's OWN player as the HUB sees
    # it (never the companion's MPRIS — it mirrors remote queues too).
    # desktop.music.music_assistant: false turns all of it off.
    ma_duck = None
    if runtime is not None and music_ma.enabled(music_cfg):
        try:
            _ma_cid = runtime.client_id
            ma_state = music_ma.PcPlayerState(
                lambda: hub_client.get().ma_client_player(
                    _ma_cid, timeout=music_ma.FETCH_TIMEOUT_S),
                on_change=session.set_music_ma,
                log=lambda line: print(line, flush=True))
            ma_watch = music_ma.CompanionWatcher(
                runtime.set_music_player, music_cfg,
                log=lambda line: print(line, flush=True))

            def _ma_player_changed(mp, _state=ma_state):
                session.music_ma_player = str((mp or {}).get("name") or "")
                _state.set_active(mp)
            ma_watch.listeners.append(_ma_player_changed)
            ma_duck = music_ma.MaCompanionDuck(
                ma_state, music_cfg.get("duck_volume",
                                        music_ma.DEFAULT_DUCK_FRACTION))
            set_ma_source_hook(session.music_ma_source)
            ma_state.start()
            ma_watch.start()
            app.aboutToQuit.connect(ma_watch.stop)
            app.aboutToQuit.connect(ma_state.stop)
        except Exception as e:  # noqa: BLE001 — MA4 off must not kill the app
            ma_duck = None
            print(f"[music] Music Assistant player support unavailable "
                  f"({e})", flush=True)
    if ma_duck is not None:
        # a different player from every duck above (the companion's own
        # MPRIS name, which MprisDuck never touches) → chained, never a
        # second owner of one player
        music_duck = (music_tidal.DuckChain(music_duck, ma_duck)
                      if music_hooked else ma_duck)
    if music_hooked or ma_duck is not None:
        session.on_speak = music_duck.on_speak
        # shutdown with a live duck (she was mid-line when the app closed):
        # restore before the player dies, else the dip is baked into the
        # Connect session and the next playback starts quiet.
        app.aboutToQuit.connect(music_duck.restore_now)
    if music_player.mode != "off":
        music_listener = music_oauth.OAuthListener(
            hub_client.get(), port=music_cfg.get("oauth_port",
                                                 music_oauth.DEFAULT_PORT))
        music_listener.start()   # port busy = another instance owns it, fine
    else:
        music_listener = None
    # MPRIS2 export (riko/music/mpris.py): dux-shell-style bars (Quickshell
    # media widgets, playerctl) discover players on the session bus, and
    # Soloist has no MPRIS — so Riko publishes org.mpris.MediaPlayer2.riko
    # from the SAME reconciled now-playing state that paints the ticker
    # (session.on_music_state; docs/SOLOIST.md 'Desktop media controls').
    # desktop.music.mpris riko|any|off + the tray checkbox (persisted);
    # legacy spotifyd never publishes (it ships its own MPRIS name).
    mpris_mode = music_mpris.resolve_mode(music_cfg)
    if music_mpris.should_publish(mpris_mode, music_kind):
        mpris_export = music_mpris.RikoMprisPublisher(
            mode=mpris_mode, device_name=music_device,
            ws=(music_player.ws
                if isinstance(music_player, music_soloist.SoloistPlayer)
                else None),
            log=lambda line: print(line, flush=True))
        try:                        # seed from the hub before the bar can ask
            mpris_export.update(session.hub.spotify_now_playing())
        except Exception:           # hub down: dark until the first event
            pass
        if appstate.load_music_mpris() is not False:
            mpris_export.start()
        session.on_music_state = mpris_export.update
        session.log_dance_verdict()  # D3: the console always starts with the verdict
        app.aboutToQuit.connect(mpris_export.stop)
    else:
        mpris_export = None
    # song ticker (docs/SPOTIFY_NOTES.md): tray choice wins over the config
    # default; the effective value is pushed to the page at every start
    ticker_on = appstate.load_music_ticker()
    if ticker_on is None:
        ticker_on = bool(music_cfg.get("ticker", True))
    # Dance to music (docs/DANCE.md round D1): the persisted wish wins over
    # the config default (bool OR string — YAML on/off parse as bools). The
    # per-song verdict is the session's (rule in riko/music/dance.py); the
    # page learns it with the music seed / every verdict change.
    dance_on = appstate.load_music_dance()
    if dance_on is None:
        _dance_raw = music_cfg.get("dance", True)
        dance_on = (_dance_raw.strip().lower() in ("1", "true", "yes", "on")
                    if isinstance(_dance_raw, str) else bool(_dance_raw))

    def _dance_toggle(checked):
        appstate.save_music_dance(bool(checked))
        music_cfg["dance"] = bool(checked)
        try:
            session.dance_seed()  # re-push the verdict for the CURRENT song
        except Exception as e:  # noqa: BLE001
            print(f"[dance] toggle re-push failed: {e}", flush=True)
    set_music_seed_hook(session.dance_seed)  # dance:state with the seed (D1)
    build_music_menu(menu, music_player, music_listener,
                     notify=lambda title, body: tray.showMessage(title, body),
                     ticker=ticker_on,
                     mpris=mpris_export,
                     dance=dance_on, on_dance=_dance_toggle,
                     push_cmd=lambda cmd: bridge.command.emit(cmd))
    bridge.command.emit(f"music:ticker:{1 if ticker_on else 0}")
    app.aboutToQuit.connect(music_player.stop)
    # song ticker fast path (docs/SPOTIFY_NOTES.md): when WE manage the
    # player and it is Soloist, its local WS pushes playback events —
    # treat one as a beat: nudge the hub's fast poll, then paint from the
    # hub's OWN now-playing answer (single source of truth for ticker
    # fields; the WS envelope only proves "something changed"). Hub
    # unreachable: paint the local snapshot, better than staying dark.
    music_feed = None
    if isinstance(music_player, music_soloist.SoloistPlayer):
        def playback_beat(local_snap):
            try:
                snap = session.hub.spotify_now_playing()
            except Exception:
                snap = local_snap
            session.music_local(snap)   # emits music:state + nudges the hub

        def local_active_changed(active):
            # live bug D1.1-desktop (docs/DANCE.md): the hub's now-playing
            # snapshot carries NO device name, so the dance verdict and the
            # MPRIS "riko" gate need this local witness — Soloist's own
            # is_active, the same signal ducking reads. Feed thread, never
            # Qt; both sinks re-evaluate the CURRENT song on a real change.
            try:
                session.set_music_local_active(active)
            except Exception as e:  # noqa: BLE001
                print(f"[dance] local-active update failed: {e}", flush=True)
            if mpris_export is not None:
                try:
                    mpris_export.set_local_active(active)
                except Exception as e:  # noqa: BLE001
                    print(f"[music] mpris local-active failed: {e}",
                          flush=True)
        music_feed = music_soloist.SoloistFeed(
            music_player.ws, playback_beat, log=print,
            on_active=local_active_changed)
        music_feed.start()
        app.aboutToQuit.connect(music_feed.stop)
    if reading_svc is not None:  # flush the bookmark + stop narration cleanly
        app.aboutToQuit.connect(reading_svc.shutdown)

    # Soloist builds expire 90 days after their build date: check at start
    # and every 6 h, ALWAYS off the Qt thread (downloads + version probes).
    # The restart decision (idle-only unless < 3 days to expiry) lives in
    # SoloistPlayer.check_update; failures log once and never touch audio.
    if isinstance(music_player, music_soloist.SoloistPlayer) \
            and music_player.mode == "managed" and music_player.auto_update:
        def music_update_check():
            try:
                res = music_player.check_update()
                if res.get("updated"):
                    line = (f"Soloist updated to {res.get('version')}"
                            + (" (restarted)" if res.get("restarted") else
                               " (restart deferred while playing)"
                               if res.get("deferred") else ""))
                    print(f"[music] {line}", flush=True)
            except Exception as e:
                print(f"[music] soloist update check failed: {e}", flush=True)
        threading.Thread(target=music_update_check, daemon=True,
                         name="soloist-update-check").start()
        music_update_timer = QTimer(menu)
        music_update_timer.setInterval(music_soloist.CHECK_INTERVAL_S * 1000)
        music_update_timer.timeout.connect(
            lambda: threading.Thread(target=music_update_check, daemon=True,
                                     name="soloist-update-check").start()
            if music_player.due() else None)
        music_update_timer.start()

    for label, fn in ((f"Type to her{hint('type')}", lambda: on_command("type")),
                      (f"Talk / stop talking{hint('talk', 'hold ')}", session.talk_toggle)):
        action = QAction(label, menu)
        action.triggered.connect(fn)
        menu.addAction(action)
    menu.addAction(listen_action)
    menu.addAction(name_gate_action)
    menu.addAction(sense_action)
    menu.addAction(dictation_action)
    menu.addAction(stop_typing_action)
    menu.addMenu(touch_menu)
    # ── Read-aloud (docs/READ_ALOUD.md): submenu appears with the session ──
    reading_parts = build_reading_menu(
        menu,
        control_fn=lambda a: reading_svc.control(a) if reading_svc else None,
        state_fn=lambda: reading_svc.state if reading_svc else "idle",
        keys=sc)
    if reading_svc is not None:
        reading_svc.on_state_change = lambda state: bridge.command.emit(
            f"reading-ui:{state}")
    for label, fn in ((f"Show / hide{hint('hide')}", toggle_window),
                      (f"Forget the chat{hint('forget')}", session.forget),
                      ("Reset size", lambda checked=None: on_command("reset-size")),
                      (f"Quit{hint('quit')}", app.quit)):
        action = QAction(label, menu)
        if label == "Reset size":
            action.setToolTip("back to normal size (plain scroll) and normal "
                              "camera (Ctrl+scroll); double-clicking her does "
                              "the same")
        action.triggered.connect(fn)
        menu.addAction(action)
    listen_action.setChecked(session.listen_mode == "always")
    if sense is not None:
        sense_action.setChecked(sense.awareness.enabled)
    if session.listen_mode == "always":
        tray.setToolTip("Riko — always listening (L switches back)")
    # keep the tray honest when the mode changes elsewhere (L key, riko-ctl)
    session.on_listen_mode = lambda mode: bridge.command.emit(f"listen-ui:{mode}")
    session.on_name_gate = lambda on: bridge.command.emit(
        f"namegate-ui:{'on' if on else 'off'}")

    # A timer that fired for ANOTHER persona: one quiet tray line, no switch
    # (docs/TIMERS.md D). Active-persona timers are spoken, not shown here.
    def timer_notice(persona_name, label):
        line = f"⏰ {persona_name}: {label or 'timer'}"
        if tray.isVisible():
            tray.showMessage("Riko", line, 8000)
        else:
            print(f"[timer] {line}")
    session.on_timer_notice = timer_notice

    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: toggle_window() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray.show()
    # notify-send missing? the tool falls back to a tray bubble (and if there is
    # no tray at all, to the terminal).
    client_tools.set_notify_fallback(
        lambda title, text: tray.showMessage(title, text, 8000)
        if tray.isVisible() else print(f"[notify] {title}: {text}"))

    def show_browser_token():  # the pairing token, shown in the tray as promised
        if browser is None:
            tray.showMessage("Riko", "browser tools are off (desktop.client.enabled: false)")
            return
        info = control("browser-token")
        tray.showMessage("Riko — Firefox helper",
                         f"token: {info['token']}\nport: {info['port']}\n"
                         f"extension: {'connected' if info['connected'] else 'not connected'}",
                         15000)

    token_action = QAction("Show browser token", menu)
    token_action.triggered.connect(show_browser_token)
    menu.addAction(token_action)

    # Obsidian (docs/TYPING.md): paste the Local REST API plugin's key into
    # a password dialog -> ~/.config/riko/obsidian.json (0600). The value
    # is never printed; only 'saved / cleared?' is mirrored in the tray.
    def obsidian_dialog():
        from riko.appedit import obsidian as _ob
        have = "set" if _ob.key_is_set() else "not set yet"
        key, ok = QInputDialog.getText(
            None, "Obsidian API key",
            f"Local REST API key (currently: {have}).\n"
            "Obsidian → Settings → Community plugins → Local REST API → "
            "API key.", QLineEdit.EchoMode.Password)
        if not ok:
            return
        key = str(key or "").strip()
        if not key:
            tray.showMessage("Riko", f"Obsidian key is {have} — type it to save.")
            return
        try:
            _ob.save_key(key)
            tray.showMessage("Riko", "Obsidian key saved "
                                     "(~/.config/riko/obsidian.json)")
        except Exception as e:
            tray.showMessage("Riko", f"Couldn't save the Obsidian key: {e}")

    obsidian_action = QAction("Obsidian…", menu)
    obsidian_action.triggered.connect(obsidian_dialog)
    menu.addAction(obsidian_action)
    tray.setContextMenu(menu)

    show_window()
    roamc.tray = tray
    if not _roam_wanted:
        QTimer.singleShot(400, lambda: _hyprland_setup(win_w, win_h, ruled))

    code = app.exec()
    if session.recorder.recording:
        session.recorder.stop()
    session.close()  # releases the always-listen mic stream if it is open
    if runtime is not None:
        runtime.stop()  # unregister from the hub's client channel
    print("Bye!")
    sys.exit(code)


if __name__ == "__main__":
    main()
