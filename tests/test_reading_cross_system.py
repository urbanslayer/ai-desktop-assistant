"""Cross-system read-aloud probe as an opt-in test (review R1 finding 7).

Runs scripts/reading_cross_system_probe.py in a subprocess: real
hub.server on a scratch port + real riko/reading desktop code, fake
viewer and fake TTS only (marked slow; skippable with -m 'not slow').
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow
ROOT = Path(__file__).resolve().parents[1]


def test_reading_cross_system_probe(tmp_path):
    env = dict(os.environ, RIKO_PROBE_TMP=str(tmp_path / "xsys"))
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" /
                           "reading_cross_system_probe.py")],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=600)
    tail = "\n".join((r.stdout or "").splitlines()[-6:])
    assert r.returncode == 0, (
        f"probe rc={r.returncode}\n{tail}\n{(r.stderr or '')[-2000:]}")
    assert "CROSS-SYSTEM PROBE: PASS" in r.stdout, r.stdout[-1500:]
