"""Capability sheet for the TF9 feasibility assessment step.

GENERATED from the real code (toolkit CLIENT_OPS, spec caps, addrrule
refusal classes) — never hand-written prose, so the sheet a plan is judged
against cannot drift from what the broker actually allows. The tests assert
the sheet mentions every toolkit operation and every refusal class.
"""
from __future__ import annotations

from ..toolkit import CLIENT_OPS
from . import spec
from .addrrule import REFUSED_CLASSES

#: hard rules the feasibility reply must respect (single source of truth
#: for the assess prompt AND the hub-side capability question)
RULES = (
    "The runner sandbox has NO network. ctx.http is the only https path "
    "(per-call allowlist, https only, 1MB response cap).",
    "Protocol access is BROKERED: forge-api opens the connection, holds the "
    "credential values (they never enter the sandbox), and applies all rules.",
    "One tool call may make at most 20 protocol operations total; one "
    "connection per operation (no persistent sessions, no watchers, no "
    "background polling - a tool runs only when riko calls it).",
    "Endpoints: <= 5 per tool; every host/port/protocol/access must be "
    "declared in the manifest and is owner-approved before use.",
    "Endpoint secrets: <= 3 UPPER_SNAKE names per tool; the owner fills the "
    "values after approval.",
    "Settings: <= 5 plain non-secret values (folder names, share names, "
    "recipient allowlists...) filled by the owner; referenced as $NAME.",
    "Secret VALUES must never appear in tool output or logs.",
)


def toolkit_lines() -> list[str]:
    out = ["ctx.http.get(url) / ctx.http.post(url, json_body=None) -> "
           "response.status / .headers / .text / .json() (https only, "
           "1MB cap); ctx.secret(NAME) -> str|None; ctx.log(str)"]
    for proto in ("imap", "smtp", "ssh", "smb"):
        out.append(f"ctx.{proto}(endpoint_id) -> facade:")
        for op, spec_ in CLIENT_OPS[proto].items():
            args = ", ".join(f"{k}={v!r}" for k, v in spec_["args"].items())
            out.append(f"  .{op}({args})  [min access: {spec_['access']}] — "
                       f"{spec_['doc']}")
    return out


def endpoint_lines() -> list[str]:
    return [
        f"protocols: {'/'.join(spec.ENDPOINT_PROTOS)}; access: "
        f"{'/'.join(spec.ENDPOINT_ACCESS)} (always write for "
        f"{'/'.join(spec.WRITE_ONLY_PROTOS)}); "
        f"max {spec.MAX_ENDPOINTS} endpoints, {spec.MAX_SETTINGS} settings, "
        f"{spec.MAX_SECRETS} secrets per tool",
        "endpoint auth: user via user_setting (a $SETTING) or user_secret (a "
        "secret NAME); password/key via pass_secret / key_secret (secret "
        "names); tls: default verified, \"insecure-lan\" only for plain-LAN "
        "self-signed servers; smtp endpoints carry an owner recipient "
        "allowlist; ssh endpoints carry an owner command-prefix allowlist "
        "and the host key is pinned at deploy (a swapped key is refused).",
    ]


def refused_lines() -> list[str]:
    return ["address rules (re-checked after DNS, at connect time) — always "
            "refused: " + "; ".join(REFUSED_CLASSES),
            "https endpoints: public addresses only (no IP literals).",
            "imap/smtp/ssh/smb endpoints: a private/LAN address is allowed "
            "only when this exact endpoint was owner-approved; port must "
            "equal the endpoint port."]


def capability_sheet() -> str:
    """Plain-text capability contract handed to the assess step."""
    lines = ["CAPABILITY SHEET (forge v2, generated from code — binding):"]
    lines += [f"- {r}" for r in RULES]
    lines.append("TOOLKIT (exact surface):")
    lines += [f"- {l}" for l in toolkit_lines()]
    lines.append("ENDPOINTS & SETTINGS:")
    lines += [f"- {l}" for l in endpoint_lines()]
    lines.append("ADDRESS RULES:")
    lines += [f"- {l}" for l in refused_lines()]
    return "\n".join(lines)
