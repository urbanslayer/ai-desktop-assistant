"""Script-mode import regression tests for the hub (round M2 hotfix).

The hub image runs `/app/.venv/bin/python server.py` with cwd=/app (the
flattened hub/ tree, no package context — see hub/Dockerfile). Round M2
shipped recall.py / memory_worker.py / episodes.py with package-relative
imports ONLY, so the deployed container crash-looped with
"attempted relative import with no known parent package" while every unit
test stayed green (tests import hub as a package from the repo root).

Two guards, mirroring the two failure shapes:

1. `test_import_server_works_as_bare_script` reproduces the container in a
   subprocess: cwd=hub/, no PYTHONPATH, plain `import server` — catches
   module-level relative imports.
2. `test_relative_imports_have_script_fallback` is a static AST sweep —
   every `from . import x` anywhere (module top level OR inside a
   function, which the subprocess import never executes) must sit in a
   try whose handler catches ImportError/SystemError, the repo's dual-
   import house style.
"""
import ast
import os
import subprocess
import sys
from pathlib import Path

HUB = Path(__file__).resolve().parents[1] / "hub"


def _hub_sources():
    # ONLY top-level hub/*.py: the image flattens hub/ onto sys.path, so a
    # hub/ module is imported WITHOUT a parent package and any relative
    # import in it raises. hub/tools/*.py are exempt: `tools` keeps its
    # __init__.py and stays a real package in both modes, so plain
    # `from . import registry` inside it always resolves.
    return sorted(HUB.glob("*.py"))


def test_import_server_works_as_bare_script(tmp_path):
    """`python -c 'import server'` from inside hub/ with an empty
    PYTHONPATH — the exact way the Docker image loads the code."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update({
        "RIKO_HUB_DATA": str(tmp_path),   # never touch a real ./data
        "RIKO_HUB_KEY": "test-key",
        "RIKO_LLM_BASE_URL": "",          # nothing to reach at import time
        "RIKO_HA_URL": "", "RIKO_OPS_URL": "", "RIKO_MOTION_URL": "",
        "RIKO_TTS_BASE_URL": "",          # no eve services, no HA
    })
    proc = subprocess.run(
        [sys.executable, "-c", "import server"],
        cwd=str(HUB), env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (
        "`import server` failed outside a package (how hub/Dockerfile runs "
        f"it):\n{proc.stdout}\n{proc.stderr}")
    # the M2 modules must be reachable BOTH ways after the fix
    proc2 = subprocess.run(
        [sys.executable, "-c",
         "import recall, memory_worker, episodes, embed, cutoff, voice, "
         "voice_stream"],
        cwd=str(HUB), env=env, capture_output=True, text=True, timeout=120)
    assert proc2.returncode == 0, (
        f"M2 module import failed in script mode:\n"
        f"{proc2.stdout}\n{proc2.stderr}")


def _rel_import_nodes(tree):
    """Every relative ImportFrom in the tree, paired with its parent map."""
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            yield node, parents


def _catches_import_error(node, parents):
    """True if the nearest enclosing try-body handles ImportError/SystemError."""
    while node in parents:
        parent = parents[node]
        if (isinstance(parent, ast.Try)
                and node in list(parent.body)):
            for handler in parent.handlers:
                if handler.type is None:
                    return True
                t = handler.type
                names = ([e.id for e in getattr(t, "elts", ())
                          if isinstance(e, ast.Name)]
                         or ([t.id] if isinstance(t, ast.Name) else []))
                if {"ImportError", "SystemError"} & set(names):
                    return True
            return False
        node = parent
    return False


def test_relative_imports_have_script_fallback():
    """Every `from . import x` in a top-level hub module sits in the repo's
    dual-import try/except (house style: `except (ImportError, SystemError)`
    + a plain `import x`). Function-level relative imports never run at
    import time, so the subprocess test alone cannot catch them — this sweep
    does. (hub/tools/* is exempt, see _hub_sources.)"""
    offenders = []
    for path in _hub_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node, parents in _rel_import_nodes(tree):
            if not _catches_import_error(node, parents):
                mod = node.module or ", ".join(a.name for a in node.names)
                offenders.append(f"{path.relative_to(HUB)}:{node.lineno} "
                                 f"from . import {mod}")
    assert not offenders, (
        "relative imports without the script-mode fallback crash the "
        "container (`python server.py`, no package). Use the dual style:\n"
        "  try: from . import x\n"
        "  except (ImportError, SystemError): import x\n"
        f"offenders:\n  " + "\n  ".join(offenders))
