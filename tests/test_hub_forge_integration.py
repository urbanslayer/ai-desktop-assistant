"""Real hub <-> forge cross-system integration test (TF3b).

Off by default: set RIKO_FORGE_INTEGRATION=1 to run. It orchestrates the
REAL runner daemon, the REAL forge-api (real pipeline, real lint, real
pytest, real driver call) and the REAL hub on scratch ports 18xxx, with a
stdlib scripted OpenAI-compatible stub standing in for every LLM call (no
real cloud, no claude CLI), and drives the whole lifecycle through HUB
routes only: propose via a hub chat turn -> approve -> awaiting_owner ->
deploy blocked by the secrets gate -> secret set through the hub secrets
route -> deploy -> pack reconnect -> prompt gating -> find_tools -> a call
whose result carries the secret marker -> set-flag-only + clear.

Keep the heavy rules: run it under
`flock ~/.hermes/cache/scratch/riko-heavy.lock` like the full suite.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "scripts" / "forge_cross_system_probe.py"


@pytest.mark.skipif(os.environ.get("RIKO_FORGE_INTEGRATION") != "1",
                    reason="set RIKO_FORGE_INTEGRATION=1 to run the real "
                           "hub<->forge cross-system probe (slow, spawns "
                           "runner+forge+hub on scratch ports)")
def test_forge_cross_system_integration(tmp_path):
    r = subprocess.run(
        [sys.executable, str(PROBE), "--integration", "--keep-logs"],
        cwd=str(REPO), capture_output=True, text=True, timeout=2400,
        env={**os.environ, "TMPDIR": str(tmp_path)})
    print(r.stdout[-20000:])
    print(r.stderr[-4000:], file=sys.stderr)
    assert r.returncode == 0, f"probe exit {r.returncode}; logs in {tmp_path}"
    assert "FAILED" not in r.stdout
