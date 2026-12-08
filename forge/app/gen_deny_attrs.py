"""Generate the committed static module-attribute tables in ``lint.py`` (TF7).

The lint used to derive DENY_ATTRS (and the walked module-path set) by walking
the allowlisted modules on the *current* interpreter at import time. The
result changed with the Python version (e.g. ``collections.abc`` stopped being
visible to ``pkgutil.iter_modules`` on 3.14, while ``time``/``annotationlib``
newly appeared as module-valued attributes), so the same tool body linted
differently on 3.12 and 3.14.

Run this on EVERY supported interpreter and merge — it unions its fresh walk
with the table currently committed in ``lint.py``, so re-running per version
grows the table to the union without manual diffing:

    uv run --python 3.12 python -m forge.app.gen_deny_attrs --write
    uv run --python 3.14 python -m forge.app.gen_deny_attrs --write

Without ``--write`` it prints the merged Python source block to stdout. A test
(``tests/test_forge_lint.py::TestTF7StaticTables``) asserts the walk on the
current interpreter stays a subset of the committed tables, so a new Python
that introduces a module-valued attribute fails loudly instead of silently
changing lint behaviour; regenerating + committing is the fix.

Stdlib only; never imported by the lint itself.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from forge.app import lint

_BEGIN = "# BEGIN GENERATED (forge/app/gen_deny_attrs.py)"
_END = "# END GENERATED"
_ATTRS_RE = re.compile(r"_STATIC_MODULE_ATTRS = \((.*?)\)", re.S)
_PATHS_RE = re.compile(r"_STATIC_MODULE_PATHS = \((.*?)\)", re.S)


def _names(source: str, regex) -> set[str]:
    m = regex.search(source)
    if not m:
        raise SystemExit(f"lint.py: marker {regex.pattern!r} not found")
    return set(re.findall(r'"([^"]+)"', m.group(1)))


def render(names: set[str], paths: set[str]) -> str:
    def block(var: str, items: set[str]) -> str:
        lines = "\n".join(f'    "{n}",' for n in sorted(items))
        return f"{var} = (\n{lines}\n)"

    return (f"{_BEGIN}\n"
            "# import-time walk replaced: sorted union of the module walks on\n"
            "# CPython 3.12 and 3.14 (see lint.py header; regen with\n"
            "# `python -m forge.app.gen_deny_attrs --write` per interpreter).\n"
            f"{block('_STATIC_MODULE_ATTRS', names)}\n\n"
            f"{block('_STATIC_MODULE_PATHS', paths)}\n"
            f"{_END}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true",
                    help="rewrite the generated block inside lint.py in place")
    args = ap.parse_args()

    path = Path(lint.__file__)
    source = path.read_text()
    committed_attrs = _names(source, _ATTRS_RE)
    committed_paths = _names(source, _PATHS_RE)

    walked_attrs, walked_paths = lint._walk_module_attrs()
    attrs = committed_attrs | walked_attrs
    paths = committed_paths | walked_paths

    # the interpreter may not expose a name as an importable path even when
    # another one does (collections.abc on 3.14 pkgutil); keep every name the
    # walks found as a path, membership there is checked statically.
    block = render(attrs, paths)
    if args.write:
        new = re.sub(
            rf"{re.escape(_BEGIN)}.*?{re.escape(_END)}", block, source, count=1,
            flags=re.S)
        if new == source and (attrs != committed_attrs or paths != committed_paths):
            raise SystemExit("generated block not found; add the markers first")
        path.write_text(new)
        print(f"lint.py rewritten: {len(attrs)} attr names, {len(paths)} paths")
    else:
        print(block)
    print(f"# walked on {sys.version.split()[0]}: "
          f"+{len(attrs - committed_attrs)} attrs, +{len(paths - committed_paths)} paths",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
