"""Make the ops test-suite visible to the repo's default `uv run pytest -q`
(testpaths = ["tests"]). The real modules live in ops/tests/; this wrapper
compiles each into its own namespace and re-publishes the test functions with
unique names, so both `pytest tests` and `pytest ops/tests` run them.

(Plain `from ops.tests import test_x` would NOT work: pytest skips test
functions whose ``__module__`` differs from the collected module.)
"""
from __future__ import annotations

import pathlib

_OPS_TESTS = pathlib.Path(__file__).resolve().parents[1] / "ops" / "tests"

_base_globals = dict(globals())
for _f in sorted(_OPS_TESTS.glob("test_*.py")):
    _ns = dict(_base_globals)
    _ns["__file__"] = str(_f)  # so module-level path constants resolve
    exec(compile(_f.read_text(), str(_f), "exec"), _ns)
    for _k, _v in _ns.items():
        if _k.startswith("test_") and callable(_v):
            _v.__module__ = __name__
            globals()[f"{_f.stem}_{_k}"] = _v
del _base_globals, _ns, _f, _k, _v
