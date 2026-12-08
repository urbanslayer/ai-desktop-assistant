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


class TestTF4ModuleAttrWall:
    """TF4: attribute names that name MODULE objects are refused anywhere."""

    def test_deny_set_pinned(self):
        from forge.app import lint
        d = lint.DENY_ATTRS
        assert isinstance(d, frozenset)
        for name in ("sys", "os", "modules", "builtins", "importlib",
                     "subprocess", "socket", "ctypes", "io", "types",
                     "inspect", "gc", "codecs", "warnings",
                     # module-valued attrs whose target the contract cannot
                     # import (TF8 rule) — including aliases (bltns -> builtins)
                     "abc", "urllib", "bltns", "testing",
                     # TF7: version-drift names — denied on EVERY interpreter
                     # now (3.14 exposed annotationlib; 3.12 exposed
                     # contextlib/platform as module attrs)
                     "annotationlib", "contextlib", "platform",
                     # escape-hatch helpers
                     "file_digest", "ForwardRef", "evaluate_forward_ref"):
            assert name in d, f"{name} must stay denied"
        # documented exceptions (see _DENY_EXCEPTIONS): .json() is the
        # toolkit response API, .parse the honest urllib.parse/html.parser
        # tail, .copy() a basic dict/list method
        # TF8: names that only ever point AT an import-allowlisted module are
        # allowed everywhere — reaching the module by attribute exposes
        # nothing the tool could not import (the next hop stays walled).
        for name in ("get", "post", "json", "loads", "now", "parse", "copy",
                     "dumps", "feed", "rawdata", "partial", "starmap",
                     "dataclass", "asdict", "mean",
                     # TF8-pruned module-valued names
                     "time", "re", "enum", "math", "functools", "itertools",
                     "operator", "collections", "decoder", "scanner",
                     "parser", "entities", "templatelib", "tool",
                     "stdlib_re"):
            assert name not in d, f"{name} must stay allowed"

    def test_deny_set_is_static(self):
        # TF7: DENY_ATTRS derives ONLY from committed tables — same value on
        # every interpreter; the import-time walk is gone.
        from forge.app import lint
        assert lint.DENY_ATTRS == \
            (lint._ALWAYS_DENY | lint._STATIC_MODULE_ATTRS_F) \
            - lint._DENY_EXCEPTIONS
        assert list(lint._STATIC_MODULE_ATTRS) == sorted(lint._STATIC_MODULE_ATTRS)
        assert list(lint._STATIC_MODULE_PATHS) == sorted(lint._STATIC_MODULE_PATHS)
        assert "collections.abc" in lint._STATIC_MODULE_PATHS
        assert "urllib.parse" in lint._STATIC_MODULE_PATHS
        assert "json.decoder" in lint._STATIC_MODULE_PATHS
        assert lint._walk_module_attrs() == lint._walk_module_attrs()  # stable

    def test_alias_cannot_dodge_the_wall(self):
        # the wall is name-based: what the base object actually is, is moot
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("import datetime\nx = datetime\n"
                        "def run(args, ctx):\n    return x.sys\n")
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("def run(args, ctx):\n"
                        "    d = {'sys': 1}\n    return d.sys\n")
        # TF7: even an alias that spells an allowlisted path refuses — only an
        # IMPORT binding proves the root's identity (x can be rebound)
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("import collections\nx = collections\n"
                        "def run(args, ctx):\n    return x.abc.Sequence\n")

    def test_allowlisted_dotted_paths_stay_ok(self):
        # the ONLY pass: the chain spells an importable allowlisted path
        lint_source("import urllib.parse\nimport collections.abc\n"
                    "import html.parser\nimport json.decoder\n"
                    "def run(args, ctx):\n"
                    "    return (urllib.parse.parse is collections.abc"
                    ".Iterable) or html.parser.HTMLParser"
                    " and json.decoder.JSONDecoder\n")
        # …but the walk cannot continue into denied module attrs from there
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("import json.decoder\n"
                        "def run(args, ctx):\n    return json.decoder.sys\n")


class TestTF7StaticTables:
    """TF7: version-independent wall + import-rooted exact module paths."""

    def test_current_interpreter_stays_inside_tables(self):
        # a future Python that EXPOSES a new denyable module-valued attribute
        # (one whose target the contract cannot import; TF8) or a new walkable
        # submodule fails HERE loudly; fix = rerun
        # forge/app/gen_deny_attrs.py per interpreter and commit the merge.
        from forge.app import lint
        attrs, paths, _ = lint._walk_module_attrs()
        new_attrs = (attrs - lint._DENY_EXCEPTIONS) - lint.DENY_ATTRS
        assert not new_attrs, (
            f"interpreter exposes denyable module-valued attrs missing from "
            f"the committed table: {sorted(new_attrs)} — regenerate "
            f"forge/app/gen_deny_attrs.py tables")
        new_paths = paths - lint._STATIC_MODULE_PATHS_F
        assert not new_paths, (
            f"interpreter walks module paths missing from the committed "
            f"table: {sorted(new_paths)} — regenerate tables")

    def test_module_path_pass_is_import_rooted(self):
        # the pass needs an import-bound root; a same-named local never passes
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("def run(args, ctx):\n"
                        "    collections = {'abc': 1}\n"
                        "    return collections.abc\n")

    def test_import_forms_bind_the_root(self):
        # plain submodule import binds the root
        lint_source("import collections.abc\n"
                    "def run(args, ctx):\n"
                    "    return isinstance([], collections.abc.Sequence)\n")
        # aliased submodule import binds the alias to the full path
        lint_source("import collections.abc as ca\n"
                    "def run(args, ctx):\n"
                    "    return ca.Sequence\n")
        lint_source("import urllib.parse\n"
                    "def run(args, ctx):\n"
                    "    return urllib.parse.quote('x')\n")

    def test_dotted_path_beyond_a_module_is_refused(self):
        # rebasing does not open a back door: json.decoder is a module path,
        # json.decoder.JSONDecoder is not one, so a denied leaf on it refuses
        # (TF8: "re" itself is allowed now, "sys" still is not)
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("from json import decoder\n"
                        "def run(args, ctx):\n"
                        "    return decoder.JSONDecoder.sys\n")

    def test_deny_derives_from_committed_tables_only(self):
        # byte-for-byte version independence: the final set is exactly
        # ALWAYS_DENY + static table - documented exceptions
        from forge.app import lint
        assert lint.DENY_ATTRS == (
            (lint._ALWAYS_DENY | frozenset(lint._STATIC_MODULE_ATTRS))
            - lint._DENY_EXCEPTIONS)
        # documented drift: DENYABLE names only ONE interpreter exposes must
        # still be in the static table (union), never left version-dependent
        on_314_only = {"annotationlib"}
        on_312_only = {"contextlib", "platform"}
        assert (on_314_only | on_312_only) <= set(lint._STATIC_MODULE_ATTRS)
        # TF8: module-valued drift names whose target IS allowlisted are the
        # mirror image — version-dependent EXPOSURE, uniform ALLOW (a name one
        # interpreter exposes as module attr must not lint differently; it is
        # pruned on every interpreter)
        pruned_drift = {"time", "templatelib", "stdlib_re"}
        assert not pruned_drift & lint.DENY_ATTRS


class TestTF8AllowlistedModuleAttrs:
    """TF8 (reviewer finding): the module-attribute wall must not refuse
    honest code. A module-valued attr name is denied only when its target
    module is NOT on the import allowlist; reaching an allowlisted module by
    attribute exposes nothing the tool could not import directly — and the
    next hop is still walled."""

    @pytest.mark.parametrize("code", [
        "import time\ndef run(args, ctx):\n    return time.time()\n",
        "import time\ndef run(args, ctx):\n    return time.monotonic()\n",
        "import datetime\ndef run(args, ctx):\n    return datetime.time(1, 2).hour\n",
        "import datetime\ndef run(args, ctx):\n"
        "    return datetime.datetime.now().time().minute\n",
        "import datetime\ndef run(args, ctx):\n    return datetime.timezone.utc\n",
        "import math\ndef run(args, ctx):\n    return math.floor(1.5)\n",
        "import functools\ndef run(args, ctx):\n"
        "    return functools.reduce(lambda a, b: a + b, [1, 2])\n",
        "import itertools\ndef run(args, ctx):\n"
        "    return list(itertools.chain([1], [2]))\n",
        "import operator\ndef run(args, ctx):\n    return operator.add(1, 2)\n",
        "import collections\ndef run(args, ctx):\n"
        "    return collections.Counter('ab')['a']\n",
        "import re\ndef run(args, ctx):\n    return re.compile('x').match('x')\n",
    ], ids=["time_time", "time_monotonic", "datetime_time",
            "datetime_now_time", "datetime_timezone", "math_floor",
            "functools_reduce", "itertools_chain", "operator_add",
            "collections_Counter", "re_compile"])
    def test_honest_module_attrs_pass(self, code):
        lint_source(code)

    def test_string_re_ok_but_next_hop_walled(self):
        # re is allowlisted: string.re exposes nothing string couldn't
        # import — but .sys on it is still the wall
        lint_source("import string\ndef run(args, ctx):\n"
                    "    return string.re.compile\n")
        with pytest.raises(LintError, match="module-attribute"):
            lint_source("import string\ndef run(args, ctx):\n"
                        "    return string.re.sys.version\n")

    @pytest.mark.parametrize("code", [
        "import typing\ndef run(args, ctx):\n    return typing.sys\n",
        "import re\ndef run(args, ctx):\n    return re.enum.sys.modules\n",
        "import json\ndef run(args, ctx):\n    return json.decoder.sys\n",
        "import datetime\ndef run(args, ctx):\n    return datetime.sys\n",
    ], ids=["typing_sys", "re_enum_sys_modules", "json_decoder_sys",
            "datetime_sys"])
    def test_gut_chains_stay_refused(self, code):
        with pytest.raises(LintError, match="module-attribute"):
            lint_source(code)


class TestTF4ImportRules:
    """TF4: kind='tool' -> only `from forge.toolkit import <public names>`;
    kind='test' -> `from forge.toolkit.testing import FakeCtx` + tool.
    Every `import forge…` form is refused outright."""

    @pytest.mark.parametrize("body", [
        "import forge\n",
        "import forge.toolkit\n",
        "import forge.app\n",
        "from forge import app\n",
        "from forge.app import lint\n",
        "from forge.toolkit import testing\n",
        "from forge.toolkit import _Http\n",
    ], ids=["bare", "toolkit", "app", "from-forge", "from-app",
            "testing-name", "private-name"])
    def test_forge_import_forms_refused_for_tools(self, body):
        with pytest.raises(LintError):
            lint_source(body + "def run(args, ctx):\n    return 1\n")

    def test_toolkit_from_import_stays_ok(self):
        lint_source("from forge.toolkit import ToolError, MAX_RESPONSE_BYTES\n"
                    "def run(args, ctx):\n    raise ToolError('x')\n")

    def test_test_kind_import_forms(self):
        lint_source("from forge.toolkit.testing import FakeCtx\n"
                    "import tool\nfrom tool import run\n"
                    "def test_x():\n    assert run is tool.run\n", kind="test")
        # the import-form of the toolkit family is refused for tests too
        for body in ("import forge\n", "import forge.toolkit\n",
                     "import forge.toolkit.testing\n", "import tool\n"):
            if body == "import tool\n":
                continue
            with pytest.raises(LintError):
                lint_source(body + "def test_x():\n    assert 1\n",
                            kind="test")
        # kind='test' may not reach into the runtime toolkit root either
        with pytest.raises(LintError, match="allowlist"):
            lint_source("from forge.toolkit import ToolError\n"
                        "def test_x():\n    assert ToolError\n", kind="test")

    def test_tool_kind_cannot_import_tool_module(self):
        with pytest.raises(LintError, match="allowlist"):
            lint_source("import tool\ndef run(args, ctx):\n    return 1\n")

    def test_daemon_forwards_rules(self):
        from forge.runner import daemon
        assert not daemon.run_lint("import forge\n"
                                   "def run(args, ctx):\n    return 1\n")["ok"]
        assert daemon.run_lint("import datetime\n"
                               "def run(args, ctx):\n    return datetime.sys\n"
                               )["ok"] is False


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
