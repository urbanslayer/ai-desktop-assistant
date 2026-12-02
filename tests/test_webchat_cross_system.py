"""Opt-in slow test: the web chat cross-system probe (docs/WEBCHAT.md
"Acceptance"). Starts a REAL scratch hub subprocess with RIKO_CHAT_PORT on a
free port and the probe's in-process fake streaming LLM, then drives every
acceptance item through the chat port.

Skipped unless RIKO_SLOW_PROBES=1 (the repo's probe convention, see
tests/test_homelab_probe.py):

    RIKO_SLOW_PROBES=1 uv run pytest -q tests/test_webchat_cross_system.py
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(os.environ.get("RIKO_SLOW_PROBES") != "1",
                       reason="set RIKO_SLOW_PROBES=1 to run the web chat cross-system probe"),
]


def test_webchat_cross_system_probe():
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "webchat_cross_system_probe.py")],
                       cwd=str(REPO), capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out[-6000:]
    assert "[probe] all checks passed" in out
    assert " FAIL " not in out
