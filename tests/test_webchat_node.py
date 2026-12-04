"""The web chat page's pure-logic node tests (tests/webchat/*.test.mjs) run
inside the pytest gate too, so a policy change (e.g. WC4 document kinds) can't
land with red node tests. Skipped when node is not installed."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TESTS = sorted((REPO / "tests" / "webchat").glob("*.test.mjs"))


def test_webchat_node_tests_pass():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    assert TESTS, "no tests/webchat/*.test.mjs found"
    run = subprocess.run([node, "--test", *map(str, TESTS)], capture_output=True,
                         text=True, cwd=REPO, timeout=120)
    tail = "\n".join(run.stdout.splitlines()[-40:])
    assert run.returncode == 0, f"node --test failed:\n{tail}\n{run.stderr[-2000:]}"
