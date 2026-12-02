"""The director / gesture modules must stay syntactically valid and their
behaviour tests must pass under `node --test client/js/` (pure logic, no DOM).
motion.test.js additionally imports real three (devDependency in
client/package.json, same version as the page's importmap) and drives 10
simulated minutes through the animation loop to catch pose accumulation.
Skipped when node is not installed.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parent.parent / "client" / "js"


@pytest.mark.parametrize("script", sorted(JS.glob("*.js")), ids=lambda p: p.name)
def test_module_parses(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    check = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def _three_dev_dep_problem() -> str:
    """'' when client/node_modules has the `three` version client/package.json
    pins, else a one-line fix-it. The dance*/motion tests import real three;
    a fresh git worktree has no node_modules (untracked), and node then fails
    every such file with ERR_MODULE_NOT_FOUND, which the summary tail below
    does not show (the five dance*.test.js files 'failing' was exactly this)."""
    client = JS.parent
    want = json.loads((client / "package.json").read_text())["devDependencies"]["three"]
    pkg = client / "node_modules" / "three" / "package.json"
    if not pkg.is_file():
        return (f"client/node_modules/three is missing (wanted {want}): "
                "run `cd client && npm install` first")
    have = json.loads(pkg.read_text()).get("version")
    if have != want:
        return (f"client/node_modules/three is {have}, package.json pins {want}: "
                "run `cd client && npm install`")
    return ""


def test_director_and_gesture_node_tests_pass():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    # a missing dev dependency is a setup error, not a skip: the gate must
    # not go green without running the dance/motion suites
    problem = _three_dev_dep_problem()
    assert not problem, problem
    run = subprocess.run([node, "--test", str(JS)], capture_output=True, text=True, cwd=JS.parent.parent)
    tail = "\n".join(run.stdout.splitlines()[-25:])
    causes = "\n".join(sorted({ln.strip() for ln in run.stdout.splitlines()
                               if "ERR_MODULE_NOT_FOUND" in ln
                               or "Cannot find" in ln})[:5])
    assert run.returncode == 0, f"node --test failed:\n{causes}\n{tail}\n{run.stderr[-2000:]}"
    assert "fail 0" in run.stdout, tail
