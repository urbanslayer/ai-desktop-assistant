"""Riko's own memory-tuning env must not leak into owner-facing launches.

apply_memory_tuning shapes HER process (MALLOC_ARENA_MAX + BLAS caps via
setdefault). QtWebEngine's zygote/renderers are forked from her and keep
the values; every program launched FOR THE OWNER (open_app, run_command,
typing/clipboard helpers, Kate, xdg-open/notify-send, the managed players)
must get the env as the owner exported it (riko/memtuning.py).

No real launches anywhere: fake runners / monkeypatched Popen+run only.
desktop.py is imported with QT_QPA_PLATFORM=offscreen assigned BEFORE any
Qt import (owner rule); this test never opens a window, an audio device or
the owner's ~/.config/riko (conftest redirects the state dirs).
"""
import os
import subprocess
import sys
import types

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _display_var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
    os.environ.pop(_display_var, None)
sys.modules.setdefault("sounddevice", types.ModuleType("sounddevice"))

import pytest  # noqa: E402

from riko import memdiag, memtuning  # noqa: E402

ALL_KEYS = memtuning.TUNING_ENV_KEYS


@pytest.fixture(autouse=True)
def _isolated_tuning():
    """Snapshot/restore the memtuning record and the four env keys."""
    saved_added = set(memtuning.added_keys())
    saved_env = {k: os.environ.get(k) for k in ALL_KEYS}
    yield
    memtuning.set_added(saved_added)
    for key, val in saved_env.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


@pytest.fixture()
def clean_keys(monkeypatch):
    for key in ALL_KEYS:
        monkeypatch.delenv(key, raising=False)
    memtuning.reset_added_keys()


def test_setdefault_records_only_real_env_adds(clean_keys):
    fake = {}
    assert memtuning.setdefault(fake, "OMP_NUM_THREADS", "1") is True
    assert "OMP_NUM_THREADS" not in memtuning.added_keys()  # not the real env
    assert memtuning.setdefault(os.environ, "OMP_NUM_THREADS", "1") is True
    assert memtuning.added_keys() == frozenset({"OMP_NUM_THREADS"})
    # second setdefault is a no-op and adds nothing
    assert memtuning.setdefault(os.environ, "OMP_NUM_THREADS", "2") is False
    assert os.environ["OMP_NUM_THREADS"] == "1"


def test_blas_limits_record_adds_not_owner_exports(clean_keys, monkeypatch):
    monkeypatch.setenv("OMP_NUM_THREADS", "4")   # operator-set value wins
    applied = memdiag.apply_blas_thread_limits({}, env=os.environ)
    assert os.environ["OMP_NUM_THREADS"] == "4"
    assert "OMP_NUM_THREADS=1" not in applied
    assert "OMP_NUM_THREADS" not in memtuning.added_keys()
    assert "OPENBLAS_NUM_THREADS" in memtuning.added_keys()
    assert "MKL_NUM_THREADS" in memtuning.added_keys()
    env = memtuning.owner_env()
    assert env["OMP_NUM_THREADS"] == "4"          # survives
    assert "OPENBLAS_NUM_THREADS" not in env      # her own cap is gone
    assert "MKL_NUM_THREADS" not in env


def test_apply_memory_tuning_records_what_it_added(clean_keys):
    import desktop
    summary = desktop.apply_memory_tuning({})
    assert summary["blas"]
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        assert os.environ[key] == "1"
        assert key in memtuning.added_keys()
    # MALLOC_ARENA_MAX is only exported when mallopt worked; either way the
    # record and the environment agree.
    assert ("MALLOC_ARENA_MAX" in os.environ) == \
           ("MALLOC_ARENA_MAX" in memtuning.added_keys())
    env = memtuning.owner_env()
    assert not (set(ALL_KEYS) & set(env))
    # the zygote path is a plain fork of HER process: the real env keeps them
    assert os.environ["OPENBLAS_NUM_THREADS"] == "1"


def test_owner_exported_malloc_arena_survives_tuning(clean_keys, monkeypatch):
    import desktop
    monkeypatch.setenv("MALLOC_ARENA_MAX", "16")
    desktop.apply_memory_tuning({})
    assert os.environ["MALLOC_ARENA_MAX"] == "16"
    assert "MALLOC_ARENA_MAX" not in memtuning.added_keys()
    assert memtuning.owner_env()["MALLOC_ARENA_MAX"] == "16"


def test_scrub_env_strips_added_keeps_owner_values(clean_keys):
    from riko.commands import runner
    memtuning.setdefault(os.environ, "OPENBLAS_NUM_THREADS", "1")
    base = {"PATH": "/usr/bin", "HOME": "/home/x", "EDITOR": "vim",
            "OPENBLAS_NUM_THREADS": os.environ["OPENBLAS_NUM_THREADS"],
            "MKL_NUM_THREADS": "16"}   # owner-exported: never recorded
    out = runner.scrub_env(base)
    assert "OPENBLAS_NUM_THREADS" not in out
    assert out["MKL_NUM_THREADS"] == "16"
    assert out["PATH"] == "/usr/bin" and out["EDITOR"] == "vim"


def test_detached_launch_env_exact(clean_keys, monkeypatch):
    from riko.desktop_sense import apps
    memtuning.setdefault(os.environ, "MALLOC_ARENA_MAX", "4")
    memtuning.setdefault(os.environ, "OMP_NUM_THREADS", "1")
    os.environ["RIKO_OWNER_VISIBLE"] = "keep-me"
    try:
        calls = []

        def fake_popen(argv, **kw):
            calls.append((argv, kw))
            return types.SimpleNamespace(pid=4242)

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        apps.detached_launch(["kate", "f.txt"], env={"EXTRA": "1"})
        (argv, kw) = calls[0]
        assert argv == ["kate", "f.txt"]
        env = kw["env"]
        assert "MALLOC_ARENA_MAX" not in env and "OMP_NUM_THREADS" not in env
        assert env["RIKO_OWNER_VISIBLE"] == "keep-me"
        assert env["PATH"] == os.environ["PATH"]
        assert env["EXTRA"] == "1"                  # explicit env still merged
        assert kw["start_new_session"] is True
    finally:
        os.environ.pop("RIKO_OWNER_VISIBLE", None)


def test_typing_backends_take_owner_env_not_hers(clean_keys):
    from riko.typing import clipboard, ydotool
    memtuning.setdefault(os.environ, "MKL_NUM_THREADS", "1")
    os.environ["WAYLAND_DISPLAY"] = "wayland-1"
    try:
        for backend in (ydotool.YdotoolBackend(runner=lambda *a, **k: None),
                        clipboard.Clipboard(runner=lambda *a, **k: None)):
            assert "MKL_NUM_THREADS" not in backend.env
            assert backend.env["WAYLAND_DISPLAY"] == "wayland-1"
        # an explicitly passed env dict stays verbatim (test/caller-owned)
        keep = clipboard.Clipboard(runner=lambda *a, **k: None,
                                   env={"MKL_NUM_THREADS": "9"})
        assert keep.env == {"MKL_NUM_THREADS": "9"}
    finally:
        os.environ.pop("WAYLAND_DISPLAY", None)


def test_typing_install_passes_owner_env(clean_keys, monkeypatch):
    from riko.typing import tools
    memtuning.setdefault(os.environ, "OMP_NUM_THREADS", "1")
    seen = {}

    def fake_engine(sense, runner=None, env=None, **kw):
        seen["env"] = env
        return types.SimpleNamespace(clipboard=None)

    monkeypatch.setattr(tools, "TypingEngine", fake_engine)
    monkeypatch.setattr(tools, "DictationController",
                        lambda *a, **k: types.SimpleNamespace(route="r"))
    from riko import client_tools
    monkeypatch.setattr(client_tools, "register_extra", lambda p: None)
    tools.install(sense=object(), cfg={}, bridge=None, runtime=None,
                  runner=lambda *a, **k: None, ask=lambda *a: True)
    assert seen["env"] is not None
    assert "OMP_NUM_THREADS" not in seen["env"]


def test_kate_runner_env(clean_keys, monkeypatch):
    from riko.appedit import kate
    memtuning.setdefault(os.environ, "OPENBLAS_NUM_THREADS", "1")
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    kate._default_runner(["kate", "--once"])
    env = calls[0][1]["env"]
    assert "OPENBLAS_NUM_THREADS" not in env
    assert env["PATH"] == os.environ["PATH"]


def test_client_tools_launch_env(clean_keys, monkeypatch):
    from riko import client_tools
    memtuning.setdefault(os.environ, "MALLOC_ARENA_MAX", "4")
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(client_tools.shutil, "which",
                        lambda name: f"/usr/bin/{name}")
    assert client_tools.open_url("https://example.invalid") == \
        "opened https://example.invalid"
    client_tools.notify("hi")
    assert len(calls) == 2
    for _, kw in calls:
        assert "MALLOC_ARENA_MAX" not in kw["env"]
        assert kw["env"]["PATH"] == os.environ["PATH"]


def test_managed_players_spawn_without_her_caps(clean_keys, tmp_path, monkeypatch):
    from riko.music import soloist, spotifyd
    memtuning.setdefault(os.environ, "MKL_NUM_THREADS", "1")
    monkeypatch.setenv("RIKO_SOLOIST_HOME", str(tmp_path / "soloist"))
    monkeypatch.setenv("RIKO_SOLOIST_CACHE", str(tmp_path / "soloist-cache"))
    monkeypatch.setenv("RIKO_SPOTIFYD_CACHE", str(tmp_path / "spotifyd-cache"))

    proc = types.SimpleNamespace(stdout=None, poll=lambda: None, pid=1)
    calls = []

    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return proc

    sp = soloist.SoloistPlayer({"soloist": {}}, popen=fake_popen,
                               updater=object())
    got, err = sp._spawn()
    assert got is proc and err == ""
    env = calls[0][1]["env"]
    assert "MKL_NUM_THREADS" not in env
    assert env["PATH"] == os.environ["PATH"]

    sd = spotifyd.SpotifydPlayer({"spotifyd": "managed"}, popen=fake_popen)
    # start() does config/credential work first; assert the spawn line
    # directly (the full managed start is covered in test_desktop_spotifyd).
    import inspect
    src = inspect.getsource(sd.__class__)
    assert "env=memtuning.owner_env()" in src
