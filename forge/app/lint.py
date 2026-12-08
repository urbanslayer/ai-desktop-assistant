"""Static AST lint for self-made tool code (docs/TOOL_FORGE.md, exact rules).

Runs in forge-api (every cloud reply, before deploy) AND inside forge-runner
before every pytest run / tool call. Stdlib only.

The import allowlist, forbidden builtins and dunder rules are the contract's;
violations raise LintError with a line number (messages never echo big chunks
of the source).

TF3a hardening (see docs/TOOL_FORGE.md "TF3a notes"):
- frame/code/traceback attributes (gi_frame, f_globals, co_code, …) and ANY
  attribute starting with "_" (privates + all dunders) are refused;
- ``str.format``/``str.format_map``/``format()`` are refused entirely (they
  reach dunders through format specs); f-strings stay allowed — the AST
  already checks them; ``string.Formatter``/``string.Template`` likewise;
- ``operator.attrgetter``/``operator.methodcaller`` refused (dynamic names);
- forbidden builtins are refused as bare NAME loads too (``f = vars; f()``,
  ``type(ctx)``, ``help``, …), not only as direct calls;
- ``match`` class patterns with "_"-prefixed keyword attributes refused;
- toolkit access: a tool may import only public names from ``forge.toolkit``;
  ``forge.toolkit.testing`` is allowed only with kind="test" (test_tool.py);
- escape-hatch calls refused: uuid.getnode (MAC leak), dataclasses.
  make_dataclass, typing.get_type_hints, namedtuple(..., module=) and the
  enum functional API with module=.

TF4 hardening (see docs/TOOL_FORGE.md "TF4 notes"):
- module-attribute wall: an attribute access can name a module object
  (``datetime.sys``, ``collections.sys``, ``string.re``, ``json.decoder.sys``,
  ``re.enum.sys.modules``, ``typing.sys.modules['os']``…). At import time the
  lint walks every allowlisted module plus its public submodules (and the
  toolkit) and collects every attribute name whose value is a module object;
  that set, plus a fixed list of interpreter-gut names (sys os modules
  builtins importlib subprocess socket ctypes io types inspect gc codecs
  warnings) and the escape-hatch helpers (file_digest, ForwardRef, …), is
  DENY_ATTRS. ANY Attribute node whose attr is in it is refused — no matter
  what the base object is, so ``x = datetime; x.sys`` is caught too. The only
  exception: the full dotted chain spells out an allowlisted module path we
  walked (``urllib.parse``, ``collections.abc``, ``json.decoder`` as an
  intermediate), which the contract imports allow anyway. Two module-valued
  names stay allowed as member names because honest code needs them
  everywhere (``resp.json()``, ``x.parse``) — see _DENY_EXCEPTIONS.
- forge imports: ``import forge``/``import forge.toolkit``/… are refused
  outright (they bind module objects tools then walk); kind="tool" may use
  only ``from forge.toolkit import <public names>``, kind="test" only
  ``from forge.toolkit.testing import …`` plus ``import tool``/
  ``from tool import run``.
"""
from __future__ import annotations

import ast
import importlib
import pkgutil
import types as _types

# Contract allowlist (exact). ``urllib`` ONLY as ``urllib.parse``; submodules
# of a listed top-level package are allowed (e.g. collections.abc,
# html.entities), exact-only for urllib.parse.
ALLOWED_MODULES = {
    "json", "re", "math", "datetime", "time", "zoneinfo", "decimal",
    "fractions", "statistics", "string", "textwrap", "unicodedata", "html",
    "html.parser", "urllib.parse", "base64", "hashlib", "hmac", "uuid",
    "collections", "itertools", "functools", "operator", "dataclasses",
    "typing", "enum",
}
_TOP_LEVELS = {m.split(".")[0] for m in ALLOWED_MODULES} - {"urllib"}


class LintError(ValueError):
    pass


def _module_ok(dotted: str, kind: str = "tool") -> bool:
    # TF4: the forge family is exact per kind, never a module-object import
    if kind == "tool" and dotted == "forge.toolkit":
        return True  # from-import of public names only (see visit_Import)
    if kind == "test" and dotted in ("forge.toolkit.testing", "tool"):
        return True  # the frozen tests import FakeCtx and the tool module
    if dotted == "urllib.parse":
        return True
    root = dotted.split(".", 1)[0]
    return root in _TOP_LEVELS


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


# TF3a: builtins whose mere NAME load is dangerous (aliasing, walrus,
# passing as a value). exec/eval/compile/__import__/open/globals/locals/vars
# plus the reflection and interactive escapes. getattr/setattr/delattr are
# banned wholesale (TF1 note); hasattr stays allowed with a literal name.
# print is allowed: the driver points fd 1 at /dev/null, so a tool can never
# forge the result line (TF3a runtime fix C).
FORBIDDEN_NAMES = {
    "exec", "eval", "compile", "open", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "type", "help", "input", "breakpoint",
    "memoryview", "dir", "format", "exit", "quit", "copyright", "credits",
    "license",
}
# kept as an alias so the call site keeps a single table
FORBIDDEN_CALLS = FORBIDDEN_NAMES
_REFLECT_ATTRS = {"hasattr"}

# TF3a: attributes that hand out frames/code objects or raw bytecode, plus
# escape-hatch helpers. ANY attribute starting with "_" is refused on top.
BANNED_ATTR_NAMES = {
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "ag_await", "tb_frame", "tb_next",
    "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "f_trace",
    "co_code", "co_consts", "co_names",
    "format", "format_map",                      # str.format reaches dunders
    "Formatter", "Template",                     # string module escape hatch
    "attrgetter", "methodcaller",                # operator dynamic names
    "getnode",                                   # uuid: MAC address leak
    "make_dataclass", "get_type_hints",          # dynamic class/type tricks
}
# names imported straight from a module (e.g. ``from operator import attrgetter``)
BANNED_IMPORT_NAMES = {
    "Formatter", "Template", "attrgetter", "methodcaller", "getnode",
    "make_dataclass", "get_type_hints",
    # TF4: escape-hatch helpers that must not be reachable by name either
    "file_digest",            # hashlib.file_digest(fileobj) — an open() alias
    "ForwardRef",             # typing: lazily EVALs its string later
    "evaluate_forward_ref",
}
# functional-API classes that accept a cosmetic ``module=``/3rd positional to
# fake __module__; refuse that form (the class-statement form is fine).
_FUNCTIONAL_ENUMS = {"Enum", "IntEnum", "IntFlag", "Flag", "StrEnum",
                     "ReprEnum", "FlagBoundary"}

# TF4 module-attribute wall. Names refused as attribute access regardless of
# what object they are on: the always-list below (interpreter guts + the
# escape helpers a chain can still reach) merged with every attribute name
# that resolves to a MODULE object on any allowlisted module, its public
# submodules, or the forge toolkit — walked once at import time, below.
_ALWAYS_DENY = frozenset({
    "sys", "os", "modules", "builtins", "importlib", "subprocess", "socket",
    "ctypes", "io", "types", "inspect", "gc", "codecs", "warnings",
    "file_digest", "ForwardRef", "evaluate_forward_ref",
})
# Module-valued names we deliberately do NOT deny: they double as ordinary,
# commonly needed member names, and walking INTO them cannot escape (the
# attributes that leak out of json/urllib.parse/copy — sys, re, types … —
# stay denied, so an exception is a convenience, never a hole).
# ``json``: the toolkit's response facade exposes ``.json()`` and every HTTP
# tool calls it; ``parse``: the tail of every honest ``urllib.parse`` /
# ``html.parser`` chain the import rules allow; ``copy``: ``dict.copy()`` /
# ``list.copy()`` are everyday honest calls.
_DENY_EXCEPTIONS = frozenset({"json", "parse", "copy"})


def _walk_module_attrs():
    """(deny_names, walked_module_paths) computed deterministically.

    Two passes so results never depend on import order: first import the
    roots, every public submodule (recursively) and the toolkit family, then
    collect every public attribute whose value is a module object.
    """
    roots = sorted(ALLOWED_MODULES) + ["forge.toolkit", "forge.toolkit.testing"]
    seen: list[str] = []
    known: set[str] = set()
    queue = list(roots)
    while queue:
        name = queue.pop(0)
        if name in known:
            continue
        known.add(name)
        try:
            mod = importlib.import_module(name)
        except Exception:
            continue
        if not isinstance(mod, _types.ModuleType):
            continue
        seen.append(name)
        if getattr(mod, "__path__", None) is not None:  # package: submodules
            try:
                subs = sorted(m.name for m in pkgutil.iter_modules(mod.__path__)
                              if not m.name.startswith("_"))
            except Exception:
                subs = []
            queue.extend(f"{name}.{s}" for s in subs)
    deny: set[str] = set()
    for name in seen:
        mod = importlib.import_module(name)
        for attr_name, value in list(vars(mod).items()):
            if attr_name.startswith("_"):
                continue
            if isinstance(value, _types.ModuleType):
                deny.add(attr_name)
    return deny, frozenset(seen)


_DYNAMIC_DENY, _WALKED_MODULE_PATHS = _walk_module_attrs()

# The final, deterministic deny set (frozenset; a test pins membership).
DENY_ATTRS: frozenset = (_ALWAYS_DENY | _DYNAMIC_DENY) - _DENY_EXCEPTIONS


def _reject(node, why):
    raise LintError(f"line {getattr(node, 'lineno', '?')}: {why}")


def _dotted_prefix(node):
    """Dotted name for a plain Name/Attribute chain (``a.b.c``), else None."""
    parts = [node.attr]
    cur = node.value
    while True:
        if isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        elif isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
        return None


class _Checker(ast.NodeVisitor):
    def __init__(self, kind: str = "tool"):
        self.kind = kind

    def visit_Import(self, node):
        for a in node.names:
            if a.name == "forge" or a.name.startswith("forge."):
                # TF4: ``import forge...`` binds a MODULE object a tool then
                # walks (forge.toolkit.testing, forge.app…); refuse it and
                # point at the from-import form the contract allows.
                if self.kind == "tool" and a.name.startswith("forge.toolkit.testing"):
                    _reject(node, "forge.toolkit.testing is for test_tool.py only")
                _reject(node, "import forge is forbidden: use "
                              "'from forge.toolkit import <public names>'")
            if not _module_ok(a.name, self.kind):
                _reject(node, f"import {a.name!r} is not on the allowlist")

    def visit_ImportFrom(self, node):
        if node.level:
            _reject(node, "relative imports are forbidden")
        mod = node.module or ""
        if mod == "forge" or mod.startswith("forge."):
            if self.kind == "tool" and mod == "forge.toolkit":
                pass  # the one forge form a tool may use (public names below)
            elif self.kind == "test" and mod == "forge.toolkit.testing":
                pass  # FakeCtx for the frozen tests
            elif self.kind == "tool" and mod.startswith("forge.toolkit.testing"):
                _reject(node, "forge.toolkit.testing is for test_tool.py only")
            else:
                _reject(node, f"import from {mod!r} is not on the allowlist")
        elif not _module_ok(mod, self.kind):
            _reject(node, f"import from {mod!r} is not on the allowlist")
        for a in node.names:
            if a.name.startswith("_") or a.name == "*":
                _reject(node, f"import name {a.name!r} is forbidden")
            if a.name in BANNED_IMPORT_NAMES:
                _reject(node, f"import name {a.name!r} is forbidden")
            if (self.kind == "tool" and mod == "forge.toolkit"
                    and a.name == "testing"):
                _reject(node, "forge.toolkit.testing is for test_tool.py only")

    def visit_Name(self, node):
        if _is_dunder(node.id):
            _reject(node, f"dunder name {node.id!r} is forbidden")
        if node.id in FORBIDDEN_NAMES:
            # any load counts, not just a call: f = vars; f() / (e := print)
            _reject(node, f"use of {node.id} is forbidden")

    def visit_Attribute(self, node):
        if node.attr == "__init__" and self._is_super(node.value):
            # the one dunder honest classes need: super().__init__(...)
            self.generic_visit(node)
            return
        if node.attr.startswith("_"):
            # dunders AND privates: ctx._secrets, ctx.http._token, __class__…
            _reject(node, f"private/dunder attribute .{node.attr} is forbidden")
        if node.attr in BANNED_ATTR_NAMES:
            _reject(node, f"attribute .{node.attr} is forbidden")
        if node.attr in DENY_ATTRS:
            # TF4 module-attribute wall: the name is (or was ever) a module
            # object reachable from an allowlisted module. Refused no matter
            # what the base object is (x = datetime; x.sys). The only pass:
            # the chain spells out an allowlisted module path we walked
            # (urllib.parse, collections.abc, html.parser, json.decoder…).
            dotted = _dotted_prefix(node)
            if not (dotted and dotted in _WALKED_MODULE_PATHS):
                _reject(node, f"attribute .{node.attr} is forbidden "
                              "(module-attribute wall)")
        self.generic_visit(node)

    @staticmethod
    def _is_super(node):
        if isinstance(node, ast.Call):
            node = node.func
        return isinstance(node, ast.Name) and node.id == "super"

    def visit_MatchClass(self, node):
        for k in node.kwd_attrs:
            if k.startswith("_"):
                # case object(__class__=c) reaches dunders through the matcher
                _reject(node, f"match-class keyword {k!r} is forbidden")
        self.generic_visit(node)

    def visit_Call(self, node):
        fn = node.func
        fname = fn.id if isinstance(fn, ast.Name) else \
            fn.attr if isinstance(fn, ast.Attribute) else ""
        if fname in _REFLECT_ATTRS:
            name_arg = node.args[1] if len(node.args) >= 2 else next(
                (kw.value for kw in node.keywords if kw.arg == "name"), None)
            if not isinstance(name_arg, ast.Constant) \
                    or not isinstance(name_arg.value, str):
                _reject(node, f"{fname}() needs a literal attribute name")
            if str(name_arg.value).startswith("_"):
                _reject(node, f"{fname}() on a private attribute is forbidden")
        if fname == "namedtuple" \
                and any(kw.arg == "module" for kw in node.keywords):
            _reject(node, "namedtuple(module=...) is forbidden")
        if fname in _FUNCTIONAL_ENUMS \
                and (any(kw.arg == "module" for kw in node.keywords)
                     or len(node.args) >= 3):
            _reject(node, "enum functional API with module= is forbidden")
        if isinstance(fn, ast.Name) and fn.id in FORBIDDEN_NAMES:
            _reject(node, f"call to {fn.id}() is forbidden")
        if isinstance(fn, ast.Attribute) and fn.attr in FORBIDDEN_NAMES \
                and isinstance(fn.value, ast.Name) \
                and fn.value.id in ("builtins", "builtin"):
            _reject(node, f"call to builtins.{fn.attr}() is forbidden")
        self.generic_visit(node)


def lint_source(code: str, kind: str = "tool") -> None:
    """Raise LintError unless ``code`` satisfies the tool contract.

    kind="tool" (default): a tool.py body — run() required, no testing module.
    kind="test": a test_tool.py body (frozen cloud tests) — additionally
    allowed to import forge.toolkit.testing and has no run() requirement.
    """
    if not code.strip():
        raise LintError("empty tool source")
    lines = code.splitlines()
    if len(lines) > 300:
        raise LintError(f"tool source has {len(lines)} lines (max 300)")
    try:
        tree = ast.parse(code, filename="tool.py")
    except SyntaxError:
        raise LintError("syntax error") from None
    if kind == "tool" and not any(
            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == "run" for n in tree.body):
        raise LintError("tool source must define def run(args, ctx) at module level")
    _Checker(kind).visit(tree)
