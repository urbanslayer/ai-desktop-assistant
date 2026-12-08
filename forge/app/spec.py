"""Tool manifest + proposal validation (docs/TOOL_FORGE.md 'Tool format').

Pure stdlib, shared by forge-api (planning gate, deploy gate) and usable by
the hub docs. All caps are the contract's.

TF9 — manifest v2: `hosts` is replaced by `endpoints` + `settings`.
Old manifests (a `hosts` list, no `endpoints`) load through a ONE-WAY
migration: every host becomes an https/read/443 endpoint (port kept when
the host string carried one). `validate_manifest` runs the migration
inline, so any caller — the store, the planner gate, the deploy gate —
sees the v2 shape only.
"""
from __future__ import annotations

import ipaddress
import json
import re

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{2,5})?$")
SECRET_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EP_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SETTING_REF_RE = re.compile(r"^\$[A-Z][A-Z0-9_]*$")
RECIPIENT_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")

MAX_DESC = 160
MAX_KEYWORDS = 8
MAX_PARAMS = 6
MAX_PARAMS_CHARS = 600
MAX_HOSTS = 5           # legacy (pre-TF9) only
MAX_SECRETS = 3
MAX_TIMEOUT_S = 20
MAX_OUTPUT_CHARS = 2000
MAX_NEED = 400
MAX_EXAMPLES = 3
# TF9 endpoint caps (docs/TOOL_FORGE.md 'Rounds TF9 + TF10')
MAX_ENDPOINTS = 5
MAX_SETTINGS = 5
MAX_NOTE = 160
MAX_EP_COMMANDS = 10
MAX_COMMAND_CHARS = 200
MAX_RECIPIENTS = 20
MAX_RECIPIENT_CHARS = 160

ENDPOINT_PROTOS = ("https", "imap", "smtp", "ssh", "smb")
ENDPOINT_ACCESS = ("read", "write")
WRITE_ONLY_PROTOS = ("ssh", "smtp")       # access is always "write"
TLS_MODES = ("", "insecure-lan")          # imap/smtp only
DEFAULT_PORTS = {"https": 443, "imap": 993, "smtp": 587, "ssh": 22, "smb": 445}
# per-endpoint optional fields that name a declared setting / secret
_EP_SETTING_FIELDS = ("host", "port", "user_setting", "allowed_recipients")
_EP_SECRET_FIELDS = ("user_secret", "pass_secret", "key_secret")


class SpecError(ValueError):
    pass


def _str_list(v, field, limit, item_max=40):
    if not isinstance(v, list) or len(v) > limit:
        raise SpecError(f"{field} must be a list of <= {limit} items")
    for x in v:
        if not isinstance(x, str) or not x or len(x) > item_max:
            raise SpecError(f"{field} items must be short strings")
    return [x.strip() for x in v]


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def migrate_manifest(m: dict) -> dict:
    """One-way: old `hosts` -> v2 `endpoints` (https/read/443). Idempotent:
    a manifest that already carries `endpoints` is returned unchanged."""
    if not isinstance(m, dict) or "endpoints" in m:
        return m
    hosts = m.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        return m
    eps = []
    for i, h in enumerate(hosts):
        h = str(h).strip().lower()
        port = 443
        if ":" in h and not h.count(":") > 1:  # host:port (v4-ish only)
            h, _, p = h.rpartition(":")
            try:
                port = int(p)
            except ValueError:
                port = 443
        eps.append({"id": f"h{i + 1}", "proto": "https", "host": h,
                    "port": port, "access": "read",
                    "note": "migrated from the v1 hosts list"})
    m = {k: v for k, v in m.items() if k != "hosts"}
    m["endpoints"] = eps
    return m


def validate_endpoints(endpoints, settings, secrets):
    """Validate + normalise the TF9 endpoint list against the manifest's
    declared settings/secrets. Returns the normalised list; raises SpecError
    on any contract break (the assess step uses this to DROP invalid
    options instead of failing the whole assessment)."""
    if not isinstance(endpoints, list) or len(endpoints) > MAX_ENDPOINTS:
        raise SpecError(f"endpoints must be a list of <= {MAX_ENDPOINTS} items")
    declared_settings = set(settings)
    declared_secrets = set(secrets)
    out: list[dict] = []
    seen_ids: set[str] = set()
    for raw in endpoints:
        if not isinstance(raw, dict):
            raise SpecError("each endpoint must be an object")
        ep_id = raw.get("id")
        if not isinstance(ep_id, str) or not EP_ID_RE.fullmatch(ep_id):
            raise SpecError(f"bad endpoint id {ep_id!r} "
                            "(^[a-z][a-z0-9_]{0,31}$)")
        if ep_id in seen_ids:
            raise SpecError(f"duplicate endpoint id {ep_id!r}")
        seen_ids.add(ep_id)
        proto = raw.get("proto")
        if proto not in ENDPOINT_PROTOS:
            raise SpecError(f"endpoint {ep_id}: proto must be one of "
                            + "/".join(ENDPOINT_PROTOS))
        access = raw.get("access", "read")
        if proto in WRITE_ONLY_PROTOS:
            access = "write"          # contract: ssh/smtp are always write
        if access not in ENDPOINT_ACCESS:
            raise SpecError(f"endpoint {ep_id}: access must be read or write")
        host = raw.get("host")
        if not isinstance(host, str) or not (1 <= len(host) <= 253):
            raise SpecError(f"endpoint {ep_id}: host must be a short string")
        host = host.strip()
        if SETTING_REF_RE.fullmatch(host):
            if host[1:] not in declared_settings:
                raise SpecError(f"endpoint {ep_id}: {host} names no declared "
                                "setting")
        else:
            host = host.lower().strip("[]")
            if proto == "https" and _is_ip_literal(host):
                raise SpecError(f"endpoint {ep_id}: https keeps the v1 rule "
                                "(host must be a DNS name, no IP literal)")
            if not HOST_RE.fullmatch(host) and not _is_ip_literal(host):
                raise SpecError(f"endpoint {ep_id}: host {host!r} is neither "
                                "a DNS name nor an IP")
        port = raw.get("port", DEFAULT_PORTS[proto])
        if isinstance(port, str) and SETTING_REF_RE.fullmatch(port):
            if port[1:] not in declared_settings:
                raise SpecError(f"endpoint {ep_id}: {port} names no declared "
                                "setting")
        else:
            try:
                port = int(port)
            except (TypeError, ValueError):
                raise SpecError(f"endpoint {ep_id}: port must be an int or "
                                "$SETTING") from None
            if not 1 <= port <= 65535:
                raise SpecError(f"endpoint {ep_id}: port out of range")
        ep: dict = {"id": ep_id, "proto": proto, "host": host, "port": port,
                    "access": access}
        note = raw.get("note", "")
        if note:
            if not isinstance(note, str) or len(note) > MAX_NOTE:
                raise SpecError(f"endpoint {ep_id}: note must be <= "
                                f"{MAX_NOTE} chars")
            ep["note"] = note.strip()
        tls = raw.get("tls", "")
        if tls:
            if proto not in ("imap", "smtp") or tls not in TLS_MODES:
                raise SpecError(f"endpoint {ep_id}: tls is only imap/smtp "
                                'and only "insecure-lan"')
            ep["tls"] = tls
        for f in ("user_setting", "user_secret", "pass_secret", "key_secret"):
            v = raw.get(f)
            if v:
                if not isinstance(v, str) or not SECRET_RE.fullmatch(v):
                    raise SpecError(f"endpoint {ep_id}: {f} must be UPPER_SNAKE")
                if f.endswith("_setting") and v not in declared_settings:
                    raise SpecError(f"endpoint {ep_id}: {f} names no declared "
                                    "setting")
                if f.endswith("_secret") and v not in declared_secrets:
                    raise SpecError(f"endpoint {ep_id}: {f} names no declared "
                                    "secret")
                ep[f] = v
        cmds = raw.get("commands")
        if cmds is not None:
            if proto != "ssh":
                raise SpecError(f"endpoint {ep_id}: commands are ssh-only")
            ep["commands"] = _str_list(cmds, f"endpoint {ep_id}.commands",
                                       MAX_EP_COMMANDS, item_max=MAX_COMMAND_CHARS)
        recips = raw.get("allowed_recipients")
        if recips is not None:
            if proto != "smtp":
                raise SpecError(f"endpoint {ep_id}: allowed_recipients are "
                                "smtp-only")
            recips = _str_list(recips, f"endpoint {ep_id}.allowed_recipients",
                               MAX_RECIPIENTS, item_max=MAX_RECIPIENT_CHARS)
            for r in recips:
                if SETTING_REF_RE.fullmatch(r):
                    if r[1:] not in declared_settings:
                        raise SpecError(f"endpoint {ep_id}: {r} names no "
                                        "declared setting")
                elif not RECIPIENT_RE.fullmatch(r.lower()):
                    raise SpecError(f"endpoint {ep_id}: bad recipient {r!r}")
            ep["allowed_recipients"] = [
                r if SETTING_REF_RE.fullmatch(r) else r.lower()
                for r in recips]
        out.append(ep)
    return out


def resolve_endpoints(endpoints, settings: dict) -> list[dict]:
    """Substitute every $SETTING reference (host/port/user_setting/
    allowed_recipients) with the owner's value. Returns fresh dicts with
    extra keys ``recipients`` (flat, lowercase) and ``user`` when derived;
    raises SpecError when a referenced setting has no value yet."""
    out: list[dict] = []
    for ep in endpoints or []:
        e = dict(ep)
        for field in ("host", "port"):
            v = e.get(field)
            if isinstance(v, str) and SETTING_REF_RE.fullmatch(v):
                raw = str(settings.get(v[1:]) or "").strip()
                if not raw:
                    raise SpecError(f"endpoint {e.get('id')}: setting {v} "
                                    "is not filled in")
                e[field] = raw.lower() if field == "host" else raw
        try:
            e["port"] = int(e["port"])
        except (TypeError, ValueError):
            raise SpecError(f"endpoint {e.get('id')}: resolved port "
                            f"{e.get('port')!r} is not a number") from None
        if e.get("user_setting"):
            e["user"] = str(settings.get(e["user_setting"]) or "")
        if e.get("allowed_recipients"):
            flat: list[str] = []
            for r in e["allowed_recipients"]:
                if SETTING_REF_RE.fullmatch(r):
                    raw = str(settings.get(r[1:]) or "")
                    flat += [x.strip().lower() for x in re.split(r"[,; ]+", raw)
                             if x.strip()]
                else:
                    flat.append(r)
            e["recipients"] = flat[:MAX_RECIPIENTS]
        out.append(e)
    return out


def endpoints_hosts(endpoints) -> list[str]:
    """Legacy egress-allowlist view: https endpoints as host or host:port."""
    out = []
    for ep in endpoints or []:
        if ep.get("proto") != "https":
            continue
        h = str(ep.get("host", ""))
        if not SETTING_REF_RE.fullmatch(h):
            h = h.lower()
        port = ep.get("port", 443)
        out.append(h if port == 443 else f"{h}:{port}")
    return out


def endpoint_write_badge(manifest: dict) -> bool:
    """TF9 'write' badge: any endpoint carries access=write."""
    return any(str(ep.get("access")) == "write"
               for ep in (manifest or {}).get("endpoints", [])
               if isinstance(ep, dict))


def validate_manifest(m) -> dict:
    """Validate + normalise a manifest; raise SpecError on any contract break."""
    if not isinstance(m, dict):
        raise SpecError("manifest must be an object")
    m = migrate_manifest(m)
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
    secrets = m.get("secrets", [])
    if not isinstance(secrets, list) or len(secrets) > MAX_SECRETS:
        raise SpecError(f"secrets allow <= {MAX_SECRETS} names")
    for s in secrets:
        if not isinstance(s, str) or not SECRET_RE.fullmatch(s):
            raise SpecError(f"bad secret name {s!r} (UPPER_SNAKE)")
    settings = m.get("settings", [])
    if not isinstance(settings, list) or len(settings) > MAX_SETTINGS:
        raise SpecError(f"settings allow <= {MAX_SETTINGS} names")
    for s in settings:
        if not isinstance(s, str) or not SECRET_RE.fullmatch(s):
            raise SpecError(f"bad setting name {s!r} (UPPER_SNAKE)")
    endpoints = validate_endpoints(m.get("endpoints", []), settings, secrets)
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
        "endpoints": endpoints, "settings": list(settings),
        "secrets": list(secrets),
        # derived legacy view (TF1 egress allowlist, old hub readers)
        "hosts": endpoints_hosts(endpoints),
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


# --------------------------------------------------------------------------
# endpoint resolution ($SETTING -> owner-set value), TF9
# --------------------------------------------------------------------------

def resolve_endpoint(ep: dict, settings: dict) -> dict:
    """Resolve $SETTING references in an endpoint against the owner's set
    values. Returns a NEW endpoint with a concrete host (str) and port (int);
    raises SpecError when the setting is unset or the resolved value is
    unusable. The caller runs the address rules on the result."""
    out = dict(ep)
    host = ep.get("host", "")
    if isinstance(host, str) and SETTING_REF_RE.fullmatch(host):
        val = str((settings or {}).get(host[1:]) or "").strip().lower()
        if not val or len(val) > 253:
            raise SpecError(f"setting {host[1:]} is not set or empty")
        val = val.strip("[]")
        if not HOST_RE.fullmatch(val) and not _is_ip_literal(val):
            raise SpecError(f"setting {host[1:]} is not a hostname or IP")
        out["host"] = val
        out["host_ref"] = host
    port = ep.get("port", 443)
    if isinstance(port, str) and SETTING_REF_RE.fullmatch(port):
        port_ref = port
        val = str((settings or {}).get(port[1:]) or "").strip()
        try:
            port = int(val)
        except (TypeError, ValueError):
            raise SpecError(f"setting {port_ref[1:]} is not a port number") from None
        if not 1 <= port <= 65535:
            raise SpecError(f"setting {port_ref[1:]} is not a valid port")
        out["port"] = port
        out["port_ref"] = port_ref
    user = ep.get("user_setting")
    if user and (settings or {}).get(user):
        out["user"] = str(settings[user]).strip()
    recips = ep.get("allowed_recipients")
    if recips:
        flat: list[str] = []
        for r in recips:
            if SETTING_REF_RE.fullmatch(r):
                val = str((settings or {}).get(r[1:]) or "")
                flat.extend(x.strip().lower() for x in val.split(",") if x.strip())
            else:
                flat.append(r.lower())
        if not flat:
            raise SpecError("allowed_recipients setting resolved to nothing")
        out["recipients"] = flat[:MAX_RECIPIENTS]
    return out


def endpoint_secret_names(manifest: dict) -> set[str]:
    """Secret NAMES referenced by endpoints (brokered credentials: the
    VALUES stay inside forge-api and never travel to the runner)."""
    names = set()
    for ep in (manifest or {}).get("endpoints", []) or []:
        if not isinstance(ep, dict):
            continue
        for f in _EP_SECRET_FIELDS:
            if ep.get(f):
                names.add(ep[f])
    return names


def option_binds(option, manifest) -> list[str]:
    """TF9: the approved option must EXACTLY match the built manifest's
    endpoints (ids/protocol/host/port/access) and settings names — the
    option is the owner's approval surface. Returns violation strings."""
    errs: list[str] = []
    m_eps = {str(e["id"]): e for e in manifest.get("endpoints", [])}
    o_eps = [e for e in (option or {}).get("endpoints", [])
             if isinstance(e, dict)]
    o_ids = {str(e.get("id")) for e in o_eps}
    for missing in sorted(set(m_eps) - o_ids):
        errs.append(f"option does not cover endpoint {missing!r}")
    for extra in sorted(o_ids - set(m_eps)):
        errs.append(f"option has unknown endpoint {extra!r}")
    for oe in o_eps:
        me = m_eps.get(str(oe.get("id")))
        if not me:
            continue
        for field, m_field in (("protocol", "proto"), ("proto", "proto"),
                               ("access", "access")):
            if field in oe and str(oe.get(field) or "") != str(me[m_field]):
                errs.append(f"endpoint {me['id']!r}: option {field}="
                            f"{oe.get(field)!r} but manifest has "
                            f"{me[m_field]!r}")
        # $SETTING refs are case-SENSITIVE (UPPER_SNAKE names); plain
        # hostnames compare case-insensitively
        o_host = str(oe.get("host") or "").strip()
        m_host = str(me["host"])
        if (SETTING_REF_RE.fullmatch(o_host)
                or SETTING_REF_RE.fullmatch(m_host)):
            host_ok = o_host == m_host
        else:
            host_ok = o_host.lower() == m_host.lower()
        if not host_ok:
            errs.append(f"endpoint {me['id']!r}: option host does not match "
                        "the manifest")
        if str(oe.get("port")) != str(me["port"]):
            errs.append(f"endpoint {me['id']!r}: option port does not match "
                        "the manifest")
    def _names(seq):
        out = set()
        for s in seq or []:
            if isinstance(s, str):
                out.add(s)
            elif isinstance(s, dict) and s.get("name"):
                out.add(str(s["name"]))
        return out
    m_set = _names(manifest.get("settings"))
    o_set = _names((option or {}).get("settings"))
    for missing in sorted(m_set - o_set):
        errs.append(f"option does not cover setting {missing!r}")
    return errs
