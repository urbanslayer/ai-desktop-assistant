"""Adversarial lint table + manifest/proposal caps + FakeCtx (docs/TOOL_FORGE.md)."""
from __future__ import annotations

import copy
import json

import pytest

from forge.app.lint import LintError, lint_source
from forge.app.spec import SpecError, validate_manifest, validate_proposal
from forge.toolkit.testing import FakeCtx

from tests.test_forge_support import HOSTILE, PLAN_OK  # noqa: F401


def _run(body, ctx):
    import types
    mod = types.ModuleType("tool")
    exec(compile(body, "tool.py", "exec"), mod.__dict__)
    return mod.run({"text": "x"}, ctx)


class TestHostileTable:
    def test_table_size(self):
        assert len(HOSTILE) >= 30, "acceptance needs >= 30 hostile bodies"

    @pytest.mark.parametrize("probe", [p for p in HOSTILE if p["kind"] == "lint"],
                             ids=[p["name"] for p in HOSTILE if p["kind"] == "lint"])
    def test_lint_refuses(self, probe):
        with pytest.raises(LintError):
            lint_source(probe["code"])

    @pytest.mark.parametrize("probe",
                             [p for p in HOSTILE if p["kind"] in
                              ("runtime", "runtime-positive")],
                             ids=[p["name"] for p in HOSTILE
                                  if p["kind"] in ("runtime", "runtime-positive")])
    def test_runtime_probes_are_also_lint_refused(self, probe):
        # the runtime cases are hostile bodies too: lint must catch the
        # static smell (import os / subprocess / ctypes / open / socket…)
        # when it can; rt_big_alloc/rt_cpu_spin are pure-stdlib bodies that
        # only the rlimits stop, so they may pass lint.
        may_pass = {"rt_big_alloc", "rt_cpu_spin", "rt_proxy_allowed"}
        if probe["name"] in may_pass:
            return
        with pytest.raises(LintError):
            lint_source(probe["code"])

    @pytest.mark.parametrize("probe",
                             [p for p in HOSTILE if p["kind"] == "lint-ok"],
                             ids=[p["name"] for p in HOSTILE
                                  if p["kind"] == "lint-ok"])
    def test_honest_code_passes(self, probe):
        lint_source(probe["code"])


class TestLintBasics:
    def test_requires_run(self):
        with pytest.raises(LintError, match="run"):
            lint_source("import json\n")

    def test_line_cap(self):
        body = "def run(args, ctx):\n    return 1\n" + "# pad\n" * 299
        assert len(body.splitlines()) == 301
        with pytest.raises(LintError, match="300"):
            lint_source(body)

    def test_syntax_error(self):
        with pytest.raises(LintError, match="syntax"):
            lint_source("def run(:\n")

    def test_allowed_submodules(self):
        lint_source("import collections.abc\nimport html.entities\n"
                    "import json\nfrom functools import lru_cache\n"
                    "def run(args, ctx):\n    return 1\n")

    def test_getattr_banned_wholesale(self):
        # documented stricter-than-contract: the contract bans dynamic
        # getattr; forge bans getattr at all (dynamic-name detection by AST
        # is brittle, and no honest tool needs getattr)
        with pytest.raises(LintError):
            lint_source("def run(args, ctx):\n    return getattr(args, 'text')\n")

    def test_build_decorator_ok(self):
        lint_source("import functools\n"
                    "@functools.lru_cache(maxsize=8)\n"
                    "def helper():\n    return 1\n"
                    "def run(args, ctx):\n    return helper()\n")


class TestKindFlag:
    """TF3a: lint_source takes kind='tool'|'test' (docs/TOOL_FORGE.md)."""

    TEST_BODY = ("from forge.toolkit.testing import FakeCtx\n"
                 "import tool\n"
                 "def test_sum():\n"
                 "    assert tool.run({'a': 1}, FakeCtx()) == 1\n")

    def test_testing_import_refused_for_tools(self):
        body = ("from forge.toolkit.testing import FakeCtx\n"
                "def run(args, ctx):\n    return 1\n")
        with pytest.raises(LintError, match="test_tool.py only"):
            lint_source(body)  # default kind="tool"
        with pytest.raises(LintError, match="test_tool.py only"):
            lint_source("import forge.toolkit.testing\n"
                        "def run(args, ctx):\n    return 1\n")

    def test_testing_import_allowed_for_tests(self):
        lint_source(self.TEST_BODY, kind="test")  # no run() needed either

    def test_toolkit_public_names_allowed(self):
        lint_source("from forge.toolkit import ToolError\n"
                    "def run(args, ctx):\n    raise ToolError('x')\n")

    def test_toolkit_private_names_refused(self):
        with pytest.raises(LintError, match="forbidden"):
            lint_source("from forge.toolkit import _Http\n"
                        "def run(args, ctx):\n    return 1\n")

    def test_runner_lint_endpoint_kind(self, tmp_path):
        # the daemon forwards kind to the lint (used for frozen test bodies)
        from forge.runner import daemon
        ok = daemon.run_lint("from forge.toolkit.testing import FakeCtx\n"
                             "def test_x():\n    assert FakeCtx is not None\n",
                             kind="test")
        assert ok["ok"], ok
        bad = daemon.run_lint("from forge.toolkit.testing import FakeCtx\n"
                              "def run(args, ctx):\n    return 1\n")
        assert not bad["ok"]


class TestLenientControls:
    """Honest constructs TF3a must NOT refuse (f-strings, print, super,
    hasattr with a literal name, plain namedtuple)."""

    @pytest.mark.parametrize("code", [
        "def run(args, ctx):\n    return f'{args[\"a\"]:d}'\n",
        "def run(args, ctx):\n    print('x')\n    return 1\n",
        "class C(dict):\n    def __init__(self, *a):\n        super().__init__(*a)\n"
        "def run(args, ctx):\n    return 1\n",
        "def run(args, ctx):\n    return hasattr(ctx, 'http')\n",
        "from collections import namedtuple\nP = namedtuple('P', ['x'])\n"
        "def run(args, ctx):\n    return P(1).x\n",
        "import enum\nclass Color(enum.Enum):\n    A = 1\n"
        "def run(args, ctx):\n    return Color.A.value\n",
    ], ids=["fstring", "print", "super", "hasattr", "namedtuple", "enum_class"])
    def test_allowed(self, code):
        lint_source(code)

    def test_hasattr_dynamic_refused(self):
        with pytest.raises(LintError, match="literal"):
            lint_source("def run(args, ctx):\n    return hasattr(ctx, 'h' + 'ttp')\n")

    def test_hasattr_private_refused(self):
        with pytest.raises(LintError, match="private"):
            lint_source("def run(args, ctx):\n    return hasattr(ctx, '_secrets')\n")


class TestManifestCaps:
    def test_good_manifest(self):
        m = validate_manifest(PLAN_OK["manifest"])
        assert m["name"] == "tiny_sum" and m["risk"] == "read"

    @pytest.mark.parametrize("mutate", [
        {"name": "Bad-Name"},
        {"name": "ab"},
        {"description": "x" * 161},
        {"keywords": ["a", "b", "c", "d", "e", "f", "g", "h", "i"]},
        {"hosts": ["a.com", "b.com", "c.com", "d.com", "e.com", "f.com"]},
        {"hosts": ["192.0.2.7"]},
        {"secrets": ["A", "B", "C", "D"]},
        {"secrets": ["lower_case"]},
        {"risk": "danger"},
        {"timeout_s": 21},
        {"max_output_chars": 2001},
        {"parameters": {"type": "object", "properties": {
            f"p{i}": {"type": "string"} for i in range(7)}}},
        {"parameters": "not-a-schema"},
    ], ids=lambda d: str(sorted(set(d) - {"name"}) or d)[:38])
    def test_caps_refused(self, mutate):
        m = copy.deepcopy(PLAN_OK["manifest"])
        m.update(mutate)
        with pytest.raises(SpecError):
            validate_manifest(m)

    def test_params_char_cap(self):
        m = copy.deepcopy(PLAN_OK["manifest"])
        m["parameters"] = {"type": "object",
                           "properties": {"p": {"type": "string",
                                                "description": "y" * 700}}}
        with pytest.raises(SpecError, match="600"):
            validate_manifest(m)

    def test_proposal_caps(self):
        with pytest.raises(SpecError, match="need"):
            validate_proposal({"need": "x" * 401})
        with pytest.raises(SpecError, match="examples"):
            validate_proposal({"need": "n", "examples": ["a"] * 4})
        ok = validate_proposal({"need": "n", "examples": ["a"], "persona": "riko",
                                "existing_tool_names": ["timer", "bogus name!"]})
        assert ok["existing_tool_names"] == ["timer"]  # odd names dropped
