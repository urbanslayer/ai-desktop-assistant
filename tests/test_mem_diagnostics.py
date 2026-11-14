"""Round-2 in-process memory diagnostics: riko/memdiag.py + desktop wiring.

Offscreen Qt rules: QT_QPA_PLATFORM=offscreen BEFORE any Qt import, the
QtWebEngine widget/page classes stubbed on stub modules (no QWebEngineView
is ever instantiated here), and an empty sounddevice module in sys.modules
BEFORE importing desktop (the real one can deadlock on this host). No audio
devices, no real ~/.config/riko or ~/.cache/riko: every path the report
touches goes through tmp dirs via RIKO_MEM_REPORT_DIR.
"""
import http.client
import json
import os
import subprocess
import sys
import threading
import tracemalloc
import types
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _display_var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
    os.environ.pop(_display_var, None)
sys.modules.setdefault("sounddevice", types.ModuleType("sounddevice"))

import pytest  # noqa: E402

from riko import memdiag  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------
# opt-in gates (zero overhead when off)
# --------------------------------------------------------------------------

def test_tracemalloc_off_by_default():
    assert not memdiag.tracemalloc_enabled({})
    assert not memdiag.tracemalloc_enabled({"RIKO_TRACEMALLOC": "0"})
    assert not memdiag.tracemalloc_enabled({"RIKO_TRACEMALLOC": "false"})
    if not tracemalloc.is_tracing():
        assert memdiag.maybe_start_tracemalloc({}) is False
        assert not tracemalloc.is_tracing()  # untouched


def test_tracemalloc_starts_only_with_env():
    if tracemalloc.is_tracing():
        pytest.skip("something else in this process is tracing")
    try:
        assert memdiag.maybe_start_tracemalloc({"RIKO_TRACEMALLOC": "1"}) is True
        assert tracemalloc.is_tracing()
    finally:
        tracemalloc.stop()
    assert not tracemalloc.is_tracing()


def test_blas_limits_default_one_and_never_clobber(monkeypatch):
    env = {"OMP_NUM_THREADS": "4"}  # operator-set values win
    applied = memdiag.apply_blas_thread_limits({}, env=env)
    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert env["MKL_NUM_THREADS"] == "1"
    assert env["OMP_NUM_THREADS"] == "4"
    assert "OPENBLAS_NUM_THREADS=1" in applied
    # <= 0 leaves everything alone
    env2 = {}
    assert memdiag.apply_blas_thread_limits(
        {"desktop": {"memory": {"blas_threads": 0}}}, env=env2) == []
    assert env2 == {}


def test_set_malloc_arena_max_reports():
    applied, detail = memdiag.set_malloc_arena_max(4)
    assert isinstance(detail, str) and applied in (True, False)
    if not applied and "unavailable" not in detail:
        pytest.skip(f"platform refuses M_ARENA_MAX: {detail}")
    assert memdiag.set_malloc_arena_max(0) == (False, "disabled")


# --------------------------------------------------------------------------
# report location + content (tmp dirs only — never the owner's cache)
# --------------------------------------------------------------------------

def test_report_dir_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_MEM_REPORT_DIR", str(tmp_path / "explicit"))
    assert memdiag.report_dir() == tmp_path / "explicit"
    monkeypatch.delenv("RIKO_MEM_REPORT_DIR")
    monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "cache" / "avatars"))
    assert memdiag.report_dir() == tmp_path / "cache" / "mem"
    monkeypatch.delenv("RIKO_AVATAR_CACHE")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert memdiag.report_dir() == tmp_path / "xdg" / "riko" / "mem"


class _FakeArr:
    def __init__(self, nbytes):
        self.nbytes = nbytes


class _Seg:
    _ring = [0] * 8


class _Vad:
    _window = _FakeArr(8192)
    _probs = _FakeArr(256)


class _Listener:
    vad = _Vad()
    segmenter = _Seg()
    _buf = b"z" * 4096
    _tail_ring = [0] * 50


class _Rec:
    _chunks = [b"x" * 1000, b"y" * 500]


class _Asr:
    listener = _Listener()


class _FakeSession:
    recorder = _Rec()
    asr = _Asr()
    _queue = [1, 2]
    _custom_animations = {"wave": 1}


def test_report_sections_present_and_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_MEM_REPORT_DIR", str(tmp_path / "mem"))
    path, tracing = memdiag.write_report(app=None, session=_FakeSession())
    assert path.parent == tmp_path / "mem" and path.exists()
    assert tracing is tracemalloc.is_tracing()
    text = path.read_text()
    assert "== tracemalloc ==" in text
    assert "RIKO_TRACEMALLOC=1" in text            # off -> the hint, not data
    assert "== gc ==" in text and "gen0:" in text
    assert "recorder: 2 chunks" in text            # fake buffers attributed
    assert "tail ring 50 frames" in text
    assert "_window=8192 B" in text
    assert "session queue backlog: 2" in text
    assert "custom animations cached: 1" in text
    assert "live python threads" in text and "os threads (comm)" in text
    assert "MainThread" in text
    if sys.platform == "linux":
        assert "Rss" in text                       # own smaps_rollup
    assert "no QApplication handle" in text


def test_report_tracemalloc_section_when_on(tmp_path, monkeypatch):
    if tracemalloc.is_tracing():
        pytest.skip("something else in this process is tracing")
    monkeypatch.setenv("RIKO_MEM_REPORT_DIR", str(tmp_path))
    tracemalloc.start()
    try:
        data = [bytearray(1024) for _ in range(50)]  # allocate after start
        text = memdiag.build_report(app=None, session=None)
        assert data  # keep them alive so the snapshot sees them
    finally:
        tracemalloc.stop()
    assert "-- top 30 by line --" in text
    assert "-- top 30 by file --" in text
    assert "test_mem_diagnostics.py" in text  # this allocation site is listed


# --------------------------------------------------------------------------
# desktop.py wiring (source-order assertions, no app run)
# --------------------------------------------------------------------------

def test_desktop_wiring_order():
    src = (ROOT / "desktop.py").read_text(encoding="utf-8")
    head = src[src.index("def main():"):]
    assert head.index("memdiag.maybe_start_tracemalloc()") < head.index("load_config()")
    assert head.index("apply_memory_tuning(cfg)") < head.index("viewer.start(cfg)")
    assert head.index("QApplication([sys.argv[0]])") < \
        head.index("apply_http_cache_settings(cfg)")
    assert 'elif cmd == "mem":' in src
    assert "memdiag.write_report(" in src


def test_apply_memory_tuning_sets_env(monkeypatch):
    import desktop

    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                "MALLOC_ARENA_MAX"):
        monkeypatch.delenv(key, raising=False)
    summary = desktop.apply_memory_tuning({})
    assert os.environ["OPENBLAS_NUM_THREADS"] == "1"
    assert summary["blas"] and "arenas" in summary


def test_apply_http_cache_settings(monkeypatch, tmp_path):
    import desktop

    ok, detail = desktop.apply_http_cache_settings({})
    assert ok is False and "unset" in detail

    calls = []

    class _Profile:
        @staticmethod
        def defaultProfile():
            class _P:
                def setHttpCacheMaximumSize(self, n):
                    calls.append(n)
            return _P()

    fake = types.ModuleType("PySide6.QtWebEngineCore")
    fake.QWebEngineProfile = _Profile
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", fake)
    ok, detail = desktop.apply_http_cache_settings(
        {"desktop": {"webengine": {"http_cache_max_bytes": 123}}})
    assert ok is True and calls == [123]

    fake2 = types.ModuleType("PySide6.QtWebEngineCore")  # attribute missing
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", fake2)
    ok, detail = desktop.apply_http_cache_settings(
        {"desktop": {"webengine": {"http_cache_max_bytes": 123}}})
    assert ok is False and "failed" in detail


# --------------------------------------------------------------------------
# riko-ctl mem: end-to-end through the real control channel format
# --------------------------------------------------------------------------

def test_riko_ctl_mem_end_to_end(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            self._read_body = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"ok": True, "report": "/tmp/mem-report.txt",
                               "tracemalloc": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = dict(os.environ, RIKO_URL=f"http://127.0.0.1:{srv.server_address[1]}")
        out = subprocess.run([sys.executable, str(ROOT / "bin" / "riko-ctl"), "mem"],
                             capture_output=True, text=True, timeout=20, env=env)
        assert out.returncode == 0, out.stderr
        assert seen["path"] == "/control/mem"
        assert "/tmp/mem-report.txt" in out.stdout
        assert "RIKO_TRACEMALLOC=1" in out.stdout  # off-hint printed
    finally:
        srv.shutdown()
        srv.server_close()
