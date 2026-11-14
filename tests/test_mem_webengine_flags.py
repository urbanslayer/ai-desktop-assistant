"""desktop.apply_webengine_flags — exact env semantics (BACKLOG 16).

desktop.py is imported with QT_QPA_PLATFORM=offscreen like the other
desktop tests; this test only touches a dict standing in for os.environ,
so no QApplication, no engine, no display.
"""
import inspect
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _display_var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
    os.environ.pop(_display_var, None)

import desktop  # noqa: E402

DEFAULTS_STR = ("--js-flags=--max-old-space-size=256 --renderer-process-limit=2 "
                "--disable-background-networking")


def cfg_with(flags):
    d = {"desktop": {}}
    if flags is not None:
        d["desktop"]["webengine"] = {"chromium_flags": flags}
    return d


def test_defaults_when_section_absent():
    env = {}
    out = desktop.apply_webengine_flags({}, env)
    assert out == DEFAULTS_STR
    assert env["QTWEBENGINE_CHROMIUM_FLAGS"] == DEFAULTS_STR


def test_shipped_config_ships_the_documented_defaults():
    import yaml
    from pathlib import Path
    raw = yaml.safe_load(Path(desktop.__file__).with_name("character_config.yaml")
                         .read_text(encoding="utf-8"))
    flags = raw["desktop"]["webengine"]["chromium_flags"]
    assert flags == list(desktop.WEBENGINE_FLAG_DEFAULTS)
    assert desktop.apply_webengine_flags(raw, {}) == DEFAULTS_STR


def test_owner_env_is_appended_not_overwritten():
    env = {"QTWEBENGINE_CHROMIUM_FLAGS": "--no-sandbox"}
    out = desktop.apply_webengine_flags({}, env)
    assert out == f"{DEFAULTS_STR} --no-sandbox"
    assert env["QTWEBENGINE_CHROMIUM_FLAGS"] == f"{DEFAULTS_STR} --no-sandbox"


def test_configured_list_replaces_defaults():
    env = {"QTWEBENGINE_CHROMIUM_FLAGS": "--keep-me"}
    out = desktop.apply_webengine_flags(cfg_with(["--a=1", "--b"]), env)
    assert env["QTWEBENGINE_CHROMIUM_FLAGS"] == "--a=1 --b --keep-me"
    assert out == "--a=1 --b --keep-me"


def test_empty_list_disables_defaults_keeps_env():
    env = {"QTWEBENGINE_CHROMIUM_FLAGS": "--keep-me"}
    out = desktop.apply_webengine_flags(cfg_with([]), env)
    assert out == "--keep-me"
    assert env["QTWEBENGINE_CHROMIUM_FLAGS"] == "--keep-me"


def test_empty_list_and_no_env_sets_nothing():
    env = {}
    assert desktop.apply_webengine_flags(cfg_with([]), env) == ""
    assert "QTWEBENGINE_CHROMIUM_FLAGS" not in env


def test_non_list_falls_back_to_defaults():
    env = {}
    out = desktop.apply_webengine_flags(cfg_with("--js-flags=x"), env)
    assert out == DEFAULTS_STR


def test_blank_entries_are_dropped():
    env = {}
    out = desktop.apply_webengine_flags(cfg_with(["--a", "  ", ""]), env)
    assert out == "--a"


def test_applied_before_qapplication_in_main():
    src = inspect.getsource(desktop.main)
    call = src.index("apply_webengine_flags(")
    app = src.index("QApplication([sys.argv[0]])")
    assert call < app, "flags must reach the env before QApplication boots the engine"
