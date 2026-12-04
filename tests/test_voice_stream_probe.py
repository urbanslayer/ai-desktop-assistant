"""Opt-in slow test: the streamed-voice cross-system probe (docs/VOICE_STREAM.md).

Skipped unless RIKO_SLOW_PROBES=1. Starts a REAL scratch hub subprocess with
a pace-faithful fake Breeze and a fake LLM (no external hosts), drives the
real riko session/viewer code with only the page faked, and requires the
stream path's time-to-first-audio to beat the old path and stay <= 1.0 s.

    RIKO_SLOW_PROBES=1 uv run pytest -q tests/test_voice_stream_probe.py

Exit 3 from the probe = the hub has no audio_stream_url yet (VS1 not merged):
reported as a skip, not a pass.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "voice_stream_cross_system_probe.py"

pytestmark = pytest.mark.skipif(
    os.environ.get("RIKO_SLOW_PROBES") != "1",
    reason="set RIKO_SLOW_PROBES=1 to run the voice-stream cross-system probe")


def test_voice_stream_cross_system_probe():
    args = [sys.executable, str(SCRIPT)]
    env_file = os.environ.get("RIKO_PROBE_ENV_FILE", "")
    if env_file:
        args += ["--env-file", env_file]
    r = subprocess.run(args, cwd=str(ROOT), timeout=600, capture_output=True, text=True)
    print(r.stdout[-4000:])
    if r.returncode == 3:
        pytest.skip("hub has no audio_stream_url (VS1 not merged)")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
