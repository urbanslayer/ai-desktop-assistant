"""Tool manifest + proposal validation (docs/TOOL_FORGE.md 'Tool format').

Pure stdlib, shared by forge-api (planning gate, deploy gate) and usable by
the hub docs. All caps are the contract's.
"""
from __future__ import annotations

import json
import re

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{2,5})?$")
SECRET_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

MAX_DESC = 160
MAX_KEYWORDS = 8
MAX_PARAMS = 6
MAX_PARAMS_CHARS = 600
MAX_HOSTS = 5
MAX_SECRETS = 3
MAX_TIMEOUT_S = 20
MAX_OUTPUT_CHARS = 2000
MAX_NEED = 400
MAX_EXAMPLES = 3


class SpecError(ValueError):
    pass


def _str_list(v, field, limit, item_max=40):
    if not isinstance(v, list) or len(v) > limit:
        raise SpecError(f"{field} must be a list of <= {limit} items")
    for x in v:
        if not isinstance(x, str) or not x or len(x) > item_max:
            raise SpecError(f"{field} items must be short strings")
    return [x.strip() for x in v]


def validate_manifest(m) -> dict:
    """Validate + normalise a manifest; raise SpecError on any contract break."""
    if not isinstance(m, dict):
        raise SpecError("manifest must be an object")
    name = m.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise SpecError(f"bad tool name {name!r}")
    desc = m.get("description")
    if not isinstance(desc, str) or not 0 < len(desc) <= MAX_DESC:
        raise SpecError(f"description must be 1..{MAX_DESC} chars")
    keywords = _str_list(m.get("keywords", []), "keywords", MAX_KEYWORDS)
    params = m.get("parameters")
    if not isinstance(params, dict):
        raise SpecError("parameters must be a JSON Schema object")
    props = params.get("properties", {})
    if not isinstance(props, dict) or len(props) > MAX_PARAMS:
        raise SpecError(f"parameters allow <= {MAX_PARAMS} properties")
    if len(json.dumps(params, separators=(",", ":"))) > MAX_PARAMS_CHARS:
        raise SpecError(f"parameters schema exceeds {MAX_PARAMS_CHARS} chars")
    if m.get("risk") not in ("read", "act"):
        raise SpecError('risk must be "read" or "act"')
    hosts = _str_list(m.get("hosts", []), "hosts", MAX_HOSTS, item_max=80)
    for h in hosts:
        if not HOST_RE.fullmatch(h.lower()) or re.fullmatch(r"[\d.]+", h.split(":")[0]):
            raise SpecError(f"host {h!r} must be a hostname (no IP literal)")
    secrets = m.get("secrets", [])
    if not isinstance(secrets, list) or len(secrets) > MAX_SECRETS:
        raise SpecError(f"secrets allow <= {MAX_SECRETS} names")
    for s in secrets:
        if not isinstance(s, str) or not SECRET_RE.fullmatch(s):
            raise SpecError(f"bad secret name {s!r} (UPPER_SNAKE)")
    try:
        timeout_s = float(m.get("timeout_s", 10))
    except (TypeError, ValueError):
        raise SpecError("timeout_s must be a number") from None
    if not 1 <= timeout_s <= MAX_TIMEOUT_S:
        raise SpecError(f"timeout_s must be 1..{MAX_TIMEOUT_S}")
    try:
        max_out = int(m.get("max_output_chars", 2000))
    except (TypeError, ValueError):
        raise SpecError("max_output_chars must be an integer") from None
    if not 100 <= max_out <= MAX_OUTPUT_CHARS:
        raise SpecError(f"max_output_chars must be 100..{MAX_OUTPUT_CHARS}")
    return {
        "name": name, "version": int(m.get("version") or 1),
        "description": desc.strip(), "keywords": keywords,
        "parameters": params, "risk": m["risk"],
        "hosts": [h.lower() for h in hosts], "secrets": list(secrets),
        "timeout_s": timeout_s, "max_output_chars": max_out,
    }


def validate_proposal(body) -> dict:
    if not isinstance(body, dict):
        raise SpecError("proposal body must be a JSON object")
    need = body.get("need")
    if not isinstance(need, str) or not need.strip() or len(need) > MAX_NEED:
        raise SpecError(f"need must be a string of 1..{MAX_NEED} chars")
    examples = body.get("examples", [])
    if not isinstance(examples, list) or len(examples) > MAX_EXAMPLES:
        raise SpecError(f"examples allow <= {MAX_EXAMPLES} items")
    examples = _str_list(examples, "examples", MAX_EXAMPLES, item_max=200)
    names = body.get("existing_tool_names", [])
    if not isinstance(names, list):
        raise SpecError("existing_tool_names must be a list")
    names = [str(n) for n in names if ID_RE.fullmatch(str(n))][:2000]
    return {
        "need": need.strip(),
        "examples": examples,
        "persona": str(body.get("persona") or "")[:64],
        "existing_tool_names": names,
    }
