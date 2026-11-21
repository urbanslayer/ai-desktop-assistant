"""ops/compose.yaml must be valid compose (skipped when docker is absent)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "compose.yaml"


def test_compose_config_quiet():
    if shutil.which("docker") is None:
        import pytest
        pytest.skip("docker not installed")
    r = subprocess.run(["docker", "compose", "-f", str(COMPOSE), "config", "-q"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
