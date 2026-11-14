"""desktop.avatar_page_url / desktop.avatar_texture_max — URL semantics.

desktop.py is imported with QT_QPA_PLATFORM=offscreen assigned BEFORE any
Qt import, the QtWebEngine classes stubbed (QWebEngineView->QWidget,
QWebEnginePage->QObject) and an empty sounddevice module in sys.modules
(owner rules). No window, no engine, no display, no audio device.
"""
import os
import sys
import types

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _display_var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
    os.environ.pop(_display_var, None)
sys.modules.setdefault("sounddevice", types.ModuleType("sounddevice"))

from PySide6.QtCore import QObject            # noqa: E402
from PySide6.QtWidgets import QWidget         # noqa: E402

if "PySide6.QtWebEngineCore" not in sys.modules:
    _pkg = types.ModuleType("PySide6.QtWebEngine")
    _core = types.ModuleType("PySide6.QtWebEngineCore")
    _core.QWebEnginePage = type("QWebEnginePage", (QObject,), {})
    _core.QWebEngineSettings = type("QWebEngineSettings", (), {
        "WebAttribute": type("WebAttribute", (), {
            n: i for i, n in enumerate(
                ["PlaybackRequiresUserGesture", "ShowScrollBars"])})})
    _wid = types.ModuleType("PySide6.QtWebEngineWidgets")
    _wid.QWebEngineView = type("QWebEngineView", (QWidget,), {})
    sys.modules.update({"PySide6.QtWebEngine": _pkg,
                        "PySide6.QtWebEngineCore": _core,
                        "PySide6.QtWebEngineWidgets": _wid})
    import PySide6
    PySide6.QtWebEngineCore = _core
    PySide6.QtWebEngineWidgets = _wid

import desktop  # noqa: E402


def cfg_with(value):
    return {"desktop": {"avatar_texture_max": value}}


def test_default_1024_when_absent():
    assert desktop.avatar_texture_max({}) == 1024
    assert desktop.avatar_texture_max(None) == 1024
    assert desktop.avatar_texture_max({"desktop": {}}) == 1024
    assert desktop.TEXTURE_MAX_DEFAULT == 1024


def test_custom_and_zero_pass_through():
    assert desktop.avatar_texture_max(cfg_with(2048)) == 2048
    assert desktop.avatar_texture_max(cfg_with(0)) == 0    # 0 = native


def test_bad_values_warn_and_fall_back(capsys):
    for bad in (-1, -1024, "big", 1024.5, [1024], True):
        assert desktop.avatar_texture_max(cfg_with(bad)) == 1024
    out = capsys.readouterr().out
    assert out.count("desktop.avatar_texture_max must be a non-negative "
                     "integer") == 6
    # an empty YAML value (None) is silently the default
    assert desktop.avatar_texture_max(cfg_with(None)) == 1024
    assert "avatar_texture_max" not in capsys.readouterr().out


def test_url_shape_default_viewer_host_port(monkeypatch):
    from riko import viewer
    monkeypatch.setattr(viewer, "HOST", "127.0.0.1")
    monkeypatch.setattr(viewer, "PORT", 8123)
    assert desktop.avatar_page_url({}) == \
        "http://127.0.0.1:8123/?desktop=1&texmax=1024"


def test_url_explicit_host_port_and_values():
    assert desktop.avatar_page_url(cfg_with(2048), "127.0.0.1", 8080) == \
        "http://127.0.0.1:8080/?desktop=1&texmax=2048"
    assert desktop.avatar_page_url(cfg_with(0), "127.0.0.1", 8080) == \
        "http://127.0.0.1:8080/?desktop=1&texmax=0"


def test_shipped_config_ships_the_default():
    import yaml
    from pathlib import Path
    raw = yaml.safe_load(Path(desktop.__file__).with_name("character_config.yaml")
                         .read_text(encoding="utf-8"))
    n = raw["desktop"]["avatar_texture_max"]
    assert n == desktop.TEXTURE_MAX_DEFAULT == 1024
    assert "texmax=1024" in desktop.avatar_page_url(raw, "127.0.0.1", 8080)


def test_window_loads_through_the_builder():
    import inspect
    src = inspect.getsource(desktop.AvatarWindow.__init__)
    assert "QUrl(avatar_page_url(cfg))" in src
    assert "?desktop=1" not in src, "the old hard-coded load line is gone"
