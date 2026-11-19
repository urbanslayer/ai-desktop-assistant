"""The tray's Reading submenu, offscreen (QT_QPA_PLATFORM=offscreen is set
BEFORE any Qt import; the owner's wayland DISPLAY is popped). Drives the
real desktop.build_reading_menu slots with QAction.trigger() and checks
reading_menu_update — the wiring docs/READ_ALOUD.md "Tray" demands.
"""
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
             "SWAYSOCK", "DBUS_SESSION_BUS_ADDRESS"):
    os.environ.pop(_var, None)

import time                       # noqa: E402
import threading                  # noqa: E402

import pytest                     # noqa: E402
from PySide6.QtWidgets import (QApplication, QMenu)  # noqa: E402

import desktop                    # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _drain(qapp):
    deadline = time.time() + 2.0
    while time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.01)


def _menu(qapp, state="reading"):
    calls, done = [], threading.Event()

    def control(action):
        calls.append(action)
        done.set()

    parent = QMenu("Tray")          # kept alive: it owns the actions
    parts = desktop.build_reading_menu(parent, control,
                                       lambda: state,
                                       keys={"read_toggle": "R",
                                             "read_stop": "Ctrl+R",
                                             "read_next_chapter":
                                                 "Ctrl+PageDown",
                                             "read_prev_chapter":
                                                 "Ctrl+PageUp"})
    parts["parent"] = parent
    return parts, calls, done


def test_submenu_hidden_until_a_session_opens(qapp):
    parts, calls, done = _menu(qapp)
    act = parts["menu"].menuAction()
    seen = []
    orig = act.setVisible
    act.setVisible = lambda v: (seen.append(bool(v)), orig(v))
    desktop.reading_menu_update(
        parts, "reading", {"title": "Dune", "chapter_index": 0,
                           "chapters_total": 6, "progress": 0.14})
    assert seen == [True]                        # shown when a session opens
    assert parts["title"].text().startswith("Dune — chapter 1/6, 14%")
    assert parts["toggle"].text() == "Pause  (R)"
    desktop.reading_menu_update(parts, "paused", {})
    assert seen == [True, True]                  # paused keeps it open
    assert parts["toggle"].text().startswith("Resume")
    desktop.reading_menu_update(parts, "idle", {})
    assert seen == [True, True, False]


def test_tray_actions_control_off_the_qt_thread(qapp):
    parts, calls, done = _menu(qapp, state="reading")
    parts["toggle"].trigger()
    assert done.wait(2.0)
    assert calls == ["pause"]                    # state says reading
    parts["stop"].trigger()
    assert done.wait(2.0)
    assert calls[-1] == "stop"
    parts["next"].trigger()
    assert done.wait(2.0)
    assert calls[-1] == "next_chapter"
    parts["prev"].trigger()
    assert done.wait(2.0)
    assert calls[-1] == "previous_chapter"
    _drain(qapp)
    # pause-vs-resume follows state_fn, not a stale label
    parts2, calls2, done2 = _menu(qapp, state="paused")
    parts2["toggle"].trigger()
    assert done2.wait(2.0)
    assert calls2 == ["resume"]


def test_threads_never_run_on_the_qt_thread(qapp):
    seen = []

    def control(action):
        seen.append(threading.current_thread().name)

    parts = desktop.build_reading_menu(parent := QMenu("T"), control,
                                       lambda: "reading")
    parts["stop"].trigger()
    _drain(qapp)
    assert seen and seen[0] == "riko-reading-tray"
    assert seen[0] != threading.current_thread().name
