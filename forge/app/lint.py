"""Static AST lint for self-made tool code (docs/TOOL_FORGE.md, exact rules).

Runs in forge-api (every cloud reply, before deploy) AND inside forge-runner
before every pytest run / tool call. Stdlib only.

The import allowlist, forbidden builtins and dunder rules are the contract's;
violations raise LintError with a line number (messages never echo big chunks
of the source).
"""
from __future__ import annotations

import ast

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


def _module_ok(dotted: str) -> bool:
    if dotted == "forge" or dotted == "forge.toolkit" \
            or dotted.startswith("forge.toolkit."):
        return True
    if dotted == "urllib.parse":
        return True
    root = dotted.split(".", 1)[0]
    return root in _TOP_LEVELS


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


FORBIDDEN_CALLS = {
    "exec", "eval", "compile", "__import__", "open", "globals", "locals",
    "vars", "breakpoint", "input", "exit", "quit", "help", "memoryview",
}
_REFLECT_ATTRS = {"getattr", "setattr", "delattr"}


def _reject(node, why):
    raise LintError(f"line {getattr(node, 'lineno', '?')}: {why}")


class _Checker(ast.NodeVisitor):
    def visit_Import(self, node):
        for a in node.names:
            if not _module_ok(a.name):
                _reject(node, f"import {a.name!r} is not on the allowlist")

    def visit_ImportFrom(self, node):
        if node.level:
            _reject(node, "relative imports are forbidden")
        mod = node.module or ""
        if not _module_ok(mod):
            _reject(node, f"import from {mod!r} is not on the allowlist")
        for a in node.names:
            if _is_dunder(a.name) or a.name == "*":
                _reject(node, f"import name {a.name!r} is forbidden")

    def visit_Name(self, node):
        if _is_dunder(node.id):
            _reject(node, f"dunder name {node.id!r} is forbidden")

    def visit_Attribute(self, node):
        if _is_dunder(node.attr):
            _reject(node, f"dunder attribute .{node.attr} is forbidden")
        self.generic_visit(node)

    def visit_Call(self, node):
        fn = node.func
        fname = fn.id if isinstance(fn, ast.Name) else \
            fn.attr if isinstance(fn, ast.Attribute) else ""
        if fname in _REFLECT_ATTRS:
            if not node.args or not isinstance(node.args[0], ast.Constant) \
                    or not isinstance(node.args[0].value, str):
                _reject(node, f"{fname}() needs a literal attribute name")
            if _is_dunder(str(node.args[0].value)):
                _reject(node, f"{fname}() on a dunder attribute is forbidden")
        if isinstance(fn, ast.Name) and fn.id in FORBIDDEN_CALLS:
            _reject(node, f"call to {fn.id}() is forbidden")
        if isinstance(fn, ast.Attribute) and fn.attr in FORBIDDEN_CALLS \
                and isinstance(fn.value, ast.Name) \
                and fn.value.id in ("builtins", "builtin"):
            _reject(node, f"call to builtins.{fn.attr}() is forbidden")
        self.generic_visit(node)


def lint_source(code: str) -> None:
    """Raise LintError unless ``code`` satisfies the tool contract."""
    if not code.strip():
        raise LintError("empty tool source")
    lines = code.splitlines()
    if len(lines) > 300:
        raise LintError(f"tool source has {len(lines)} lines (max 300)")
    try:
        tree = ast.parse(code, filename="tool.py")
    except SyntaxError:
        raise LintError("syntax error") from None
    if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == "run" for n in tree.body):
        raise LintError("tool source must define def run(args, ctx) at module level")
    _Checker().visit(tree)
