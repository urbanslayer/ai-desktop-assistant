"""desktop.py permanent bubble band, offscreen Qt (docs/TOUCH.md "Speech
bubble headroom"): the window is her body frame PLUS the constant-px band
from launch, and the Qt input mask keeps the empty band click-through while
body AND bubble island stay clickable. Fake runner + offscreen platform
only — never the owner's live compositor.

Each scenario runs in a RE-EXECUTED CHILD PROCESS and the parent pytest
process never imports Qt here at all. The child runs HEADLESS-STUBBED
before importing desktop:

* QWebEngineView -> QWidget, QWebEnginePage -> QObject: every assertion
  below is pure QWidget/QWindow state — window size, the QWindow
  input-region mask, roam flag transitions — and no scenario ever asserted
  a rendered pixel. Before the stub, each child's AvatarWindow constructor
  started a real Chromium (+GPU) process via load(); under full-suite load
  that raced other GPU/GL users and flaked two ways: a child hanging until
  the subprocess timeout (GPU stall under CPU starvation, the 618 s full
  run) and 5x rc=-5 "QRhiGles2: Failed to create context" (EGL contention;
  the old --disable-gpu --disable-software-rasterizer combo removed BOTH
  raster fallbacks, leaving no way at all to create a context).

* sounddevice -> empty module: importing it dlopens libportaudio at
  module-import time, and PortAudio's JACK dependency on this machine is
  PipeWire's drop-in libjack.so.0, whose load-time machinery connects to
  the LIVE PipeWire session. That connect intermittently deadlocks
  (reproduced at ~4% of runs by a bare `import desktop` loop, with or
  without pytest: importtime shows the stall inside `import sounddevice`
  and every thread parked in futex_wait, 30 s+; faulthandler cannot dump
  because the stall is C code holding the GIL). The band tests touch no
  audio at all, so the child must not even load PortAudio — same rule
  conftest.py enforces for the parent ("inject a fake sd").

With both stubs in, no child starts Chromium, touches the GPU, or opens
audio; the software-rendering env vars are belt-and-braces for any Qt GL
path that still wakes up.
"""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BASE_W, BASE_H = 420, 680
HR = 160
TIMEOUT = 60          # each case runs in well under 2 s; 60 s is generous


def _install_headless_stubs() -> None:
    """Stub the two device-touching libraries BEFORE importing desktop.

    sounddevice: replaced in sys.modules with an empty module (no PortAudio
    dlopen, no PipeWire/JACK connect — see the module docstring). All
    sd.* uses in the desktop import chain are inside functions, so a
    PEP-562 lazy __getattr__ that only raises on CALL is enough for
    `import sounddevice as sd` to succeed everywhere.

    QtWebEngine: desktop.py does `from PySide6.QtWebEngineWidgets import
    QWebEngineView` at import time, so patching the module attributes first
    makes AvatarWindow subclass a plain QWidget and AvatarPage a QObject.
    Only the members AvatarWindow.__init__ touches are stubbed; nothing
    here starts Chromium.
    """
    if "sounddevice" not in sys.modules:
        import types

        def _no_audio(*args, **kwargs):
            raise RuntimeError("band-window child must not touch audio "
                               "devices (offscreen-only test)")

        def _sd_getattr(name):
            if name.startswith("__"):
                raise AttributeError(name)
            return _no_audio

        _sd = types.ModuleType("sounddevice")
        _sd.__getattr__ = _sd_getattr
        sys.modules["sounddevice"] = _sd

    from PySide6 import QtWebEngineCore as _core, QtWebEngineWidgets as _widgets
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QWidget

    class _StubSettings:
        class WebAttribute:
            PlaybackRequiresUserGesture = 0
            ShowScrollBars = 1

        def setAttribute(self, attr, on=True):
            pass

    class _StubPage(QObject):
        def setBackgroundColor(self, color):
            pass

        def runJavaScript(self, code):
            pass

    class _StubView(QWidget):
        loadFinished = Signal(bool)   # never emitted: load() is a no-op

        def setPage(self, page):
            self._stub_page = page

        def page(self):
            return getattr(self, "_stub_page", None)

        def settings(self):
            return _StubSettings()

        def load(self, url):
            pass

    _widgets.QWebEngineView = _StubView
    _core.QWebEnginePage = _StubPage
    _core.QWebEngineSettings = _StubSettings


# ── child body: runs in a fresh process, prints BAND-OK on success ─────────
def _child_main(name: str) -> None:
    def step(msg):
        # progress marker: if the child ever hangs, the LAST line printed
        # (visible via the parent's TimeoutExpired capture) shows WHERE.
        print(f"[child:{name}] {msg}", flush=True)

    import faulthandler
    import signal
    step("start")
    # kill -USR1 -> python backtrace on stderr (same hook desktop.py main()
    # installs): a hang becomes a readable stack without a ptrace attach.
    faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
    # A stall anywhere (import, Qt, asserts) becomes a traceback on stderr
    # + abort at 30 s instead of a blind -9 at the parent's 60 s timeout.
    faulthandler.dump_traceback_later(30, exit=True)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    # Belt and braces: the stub means Chromium never starts, but if any Qt
    # GL path still wakes up, pin it to software — never the GPU.
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS",
                          "--no-sandbox --disable-gpu --disable-gpu-compositing")
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    os.environ.setdefault("QT_OPENGL", "software")
    os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
    for _var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                 "SWAYSOCK", "DBUS_SESSION_BUS_ADDRESS"):
        os.environ.pop(_var, None)
    sys.path.insert(0, str(REPO))
    step("headless-stubs")
    _install_headless_stubs()
    from PySide6.QtGui import QRegion  # noqa: E402
    from PySide6.QtWidgets import QApplication  # noqa: E402
    step("import-desktop")
    import desktop  # noqa: E402
    from riko import touch_desk  # noqa: E402

    step("qapp")
    app = QApplication.instance() or QApplication([])  # noqa: F841

    def cfg(headroom=HR):
        return {"desktop": {"width": BASE_W, "height": BASE_H, "opacity": 235,
                            "bubble_headroom": headroom}}

    step(f"scenario:{name}")
    if name == "size":
        # the SAME resize path main() uses at launch: body at the scale
        # PLUS the band, in one go — this is "headroom applied once"
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.resize(BASE_W, desktop.avatar_scale.window_height(BASE_H, 1.0,
                                                             win.headroom))
        assert win.width() == BASE_W
        assert win.height() == BASE_H + HR          # 680 body + 160 band
        assert win.headroom == HR
        win.close()
        tight = desktop.AvatarWindow(cfg(0), scale=1.0, headroom=0)
        tight.resize(BASE_W, desktop.avatar_scale.window_height(BASE_H, 1.0, 0))
        assert tight.height() == BASE_H             # 0 = the old tight window
        tight.close()
    elif name == "mask":
        # the mask is INPUT-ONLY (docs/TOUCH.md "Speech bubble headroom"):
        # it lives on the QWindow (windowHandle) and the QWidget mask stays
        # EMPTY — a QWidget mask would also clip painting (XShape bounding
        # on xcb) and visibly cut off a hop / raised hand between the ~10 Hz
        # bbox rebuilds.
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.show()
        win.band_dirty = False
        handle = win.windowHandle()
        assert handle is not None
        # empty band, no body data yet -> whole window (pre-first-bbox)
        assert handle.mask().isEmpty()
        assert win.mask().isEmpty()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        m = handle.mask()
        assert not m.isEmpty()
        assert win.mask().isEmpty(), "QWidget mask must never be set (paint clip)"
        assert m.boundingRect().top() == 184 - touch_desk.BAND_TOP_PAD
        assert m.boundingRect().bottom() == win.height() - 1
        # bubble island in the band becomes clickable too
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640,
                         "hit_extras": [[40, 20, 340, 150]]}
        win.rebuild_band_mask()
        m = handle.mask()
        assert win.mask().isEmpty()
        assert m.boundingRect().top() <= 20
        probe = QRegion(60, 60, 4, 4)      # inside the bubble rect, in the band
        assert not m.intersected(probe).isEmpty()
        empty_band = QRegion(380, 8, 4, 4)  # band px outside every rect
        assert m.intersected(empty_band).isEmpty()
        # losing the bubble drops the island again
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert handle.mask().boundingRect().top() == 184 - touch_desk.BAND_TOP_PAD
        assert win.mask().isEmpty()
        win.close()
    elif name == "strip":
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.show()
        handle = win.windowHandle()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert not handle.mask().isEmpty()
        win.roam_strip = True            # the strip owns its own region
        win.rebuild_band_mask()
        assert handle.mask().isEmpty()
        assert win.mask().isEmpty()
        win.roam_strip = False
        win.last_bbox = {}               # body data lost -> full window
        win.rebuild_band_mask()
        assert handle.mask().isEmpty()
        assert win.mask().isEmpty()
        win.close()
    elif name == "leave":
        # RoamController.leave_strip must restore the band input hint
        # immediately (the strip cleared it on entry and shapes input itself)
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.show()
        win.roam_strip = False
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert not win.windowHandle().mask().isEmpty()
        roam_cfg = {"desktop": {"width": BASE_W, "height": BASE_H,
                                "roam": "strip", "roam_backend": "xcb"}}
        roamc = desktop.RoamController(win, roam_cfg, scale=1.0)
        roamc.in_strip = True            # enter ran (xcb): strip owns input
        win.roam_strip = True
        win.windowHandle().setMask(QRegion())   # the entry-time clear
        roamc.leave_strip()
        assert win.roam_strip is False, "back to the floating window"
        assert not win.windowHandle().mask().isEmpty(), \
            "leave_strip restores the band input hint"
        assert win.mask().isEmpty()
        win.close()
    elif name == "noband":
        win = desktop.AvatarWindow(cfg(0), scale=1.0, headroom=0)
        win.show()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert win.windowHandle().mask().isEmpty()
        assert win.mask().isEmpty()
        win.close()
    else:
        raise SystemExit(f"unknown child {name!r}")
    step("asserts-passed")
    faulthandler.cancel_dump_traceback_later()
    print("BAND-OK")


if __name__ == "__main__":
    _child_main(sys.argv[1])
    sys.stdout.flush()
    # Hard exit: skips Qt/atexit teardown (a teardown SIGSEGV after the
    # BAND-OK marker used to flip the exit code of an already-green child).
    os._exit(0)


# ── parent: one subprocess per band scenario ───────────────────────────────
import pytest  # noqa: E402


def _tail(chunk, n=1200):
    if isinstance(chunk, bytes):
        chunk = chunk.decode("utf-8", "replace")
    return (chunk or "")[-n:]


@pytest.mark.parametrize("case", ["size", "mask", "strip", "leave", "noband"])
def test_band_window_case(case):
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    try:
        r = subprocess.run([sys.executable, str(Path(__file__)), case],
                           capture_output=True, text=True, timeout=TIMEOUT,
                           env=env)
    except subprocess.TimeoutExpired as e:
        # the child's step() markers show WHERE it stalled
        raise AssertionError(
            f"child {case} hung >{TIMEOUT}s\n"
            f"--stdout--\n{_tail(e.stdout)}\n--stderr--\n{_tail(e.stderr)}"
        ) from None
    tail = (r.stdout + r.stderr)[-1200:]
    assert r.returncode == 0 and "BAND-OK" in r.stdout, \
        f"child {case} rc={r.returncode}\n{tail}"
