"""BACKLOG 16: `import desktop` must not pull in the voice-only heavy packs.

Runs in a SUBPROCESS with QT_QPA_PLATFORM=offscreen assigned before any Qt
import, QtWebEngine classes stubbed (QWebEngineView->QWidget,
QWebEnginePage->QObject) and NO real sounddevice — the whole point is that
importing desktop no longer imports it. Nothing here touches audio
hardware or a compositor.
"""
import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = r"""
import json, os, sys, types
os.environ["QT_QPA_PLATFORM"] = "offscreen"   # BEFORE importing any Qt bit

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QWidget

pkg = types.ModuleType("PySide6.QtWebEngine")
core = types.ModuleType("PySide6.QtWebEngineCore")
core.QWebEnginePage = type("QWebEnginePage", (QObject,), {})
core.QWebEngineSettings = type("QWebEngineSettings", (), {
    "WebAttribute": type("WebAttribute", (), {
        n: i for i, n in enumerate(["PlaybackRequiresUserGesture", "ShowScrollBars"])})})
wid = types.ModuleType("PySide6.QtWebEngineWidgets")
wid.QWebEngineView = type("QWebEngineView", (QWidget,), {})
sys.modules.update({"PySide6.QtWebEngine": pkg,
                    "PySide6.QtWebEngineCore": core,
                    "PySide6.QtWebEngineWidgets": wid})
import PySide6
PySide6.QtWebEngineCore = core
PySide6.QtWebEngineWidgets = wid

import desktop  # the whole app import graph

heavy = ["numpy", "soundfile", "sounddevice", "openai", "pydantic",
         "faster_whisper", "onnxruntime", "jeepney", "websockets"]
present = sorted(m for m in heavy if m in sys.modules)

# The proxies must resolve lazily, and honour an injected module:
sd_stub = types.ModuleType("sounddevice")
sd_stub.InputStream = "MARKER-SD"
sys.modules["sounddevice"] = sd_stub
oa_stub = types.ModuleType("openai")
oa_stub.OpenAI = lambda **kw: "MARKER-OAI"
sys.modules["openai"] = oa_stub
from riko import asr, vad, viewer, tts
assert asr.sd.InputStream == "MARKER-SD", "asr.sd proxy broken"
assert viewer.sd.InputStream == "MARKER-SD", "viewer.sd proxy broken"
assert asr.OpenAI(x=1) == "MARKER-OAI", "asr.OpenAI proxy broken"
np_stub = types.ModuleType("numpy")
np_stub.zeros = lambda *a, **k: "MARKER-NP"
sys.modules["numpy"] = np_stub
assert vad.np.zeros() == "MARKER-NP", "vad.np proxy broken"
assert tts.sf  # resolvable attribute, untouched so far

print("RESULT " + json.dumps({"present": present}))
"""


def _run():
    env = {k: v for k, v in os.environ.items()
           if k not in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                        "DBUS_SESSION_BUS_ADDRESS")}
    env["PYTHONPATH"] = REPO
    proc = subprocess.run([sys.executable, "-c", CHILD], capture_output=True,
                          text=True, timeout=180, env=env, cwd=REPO)
    return proc


def test_import_desktop_does_not_import_heavy_optional_modules():
    proc = _run()
    assert proc.returncode == 0, proc.stderr[-4000:]
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")][-1]
    present = json.loads(line[len("RESULT "):])["present"]
    assert present == [], f"importing desktop eagerly imported: {present}"


def test_heavy_modules_resolve_on_first_use():
    # (assertions live in the child; a pass means every proxy worked)
    proc = _run()
    assert proc.returncode == 0, proc.stderr[-4000:]
    assert "MARKER" not in proc.stdout  # failures raise, never print
