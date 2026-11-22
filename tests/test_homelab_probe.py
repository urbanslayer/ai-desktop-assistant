"""Opt-in slow test: the full homelab cross-system probe.

Skipped unless RIKO_SLOW_PROBES=1 is set (it builds the real riko-ops
image and runs a throwaway sshd + a real scratch hub + one real chat
turn, ~10 minutes on a warm cache). Needs docker and an env file with
LLM_API_KEY:

    RIKO_SLOW_PROBES=1 RIKO_PROBE_ENV_FILE=/path/to/.env \
        uv run pytest -q tests/test_homelab_probe.py
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "homelab_cross_system_probe.py"

pytestmark = pytest.mark.skipif(
    os.environ.get("RIKO_SLOW_PROBES") != "1",
    reason="set RIKO_SLOW_PROBES=1 to run the docker cross-system probe")


def test_homelab_cross_system_probe():
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    env_file = os.environ.get("RIKO_PROBE_ENV_FILE", "")
    if not env_file or not Path(env_file).is_file():
        pytest.skip("set RIKO_PROBE_ENV_FILE to the .env with LLM_API_KEY")
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--env-file", env_file],
        cwd=str(ROOT), timeout=3600)
    assert r.returncode == 0, "homelab cross-system probe failed"
