"""Tool-forge client, env-default MCP server, poller and /api/forge/* routes
(docs/TOOL_FORGE.md round TF2).

The forge service (forge/ in this repo, eve :8006) lets Riko propose and
build NEW tools when nothing existing fits; the owner approves, reviews and
deploys on the hub page's Forge tab. Both env vars are required for the
service to count as *configured*: RIKO_FORGE_URL (base URL, no trailing
slash) and RIKO_FORGE_KEY (bearer key, constant-time compared there).

The hub side keeps the forge out of the prompt budget: its env-default MCP
server `forge` is `gating: relevant` (the pack is NEVER in the always-set;
tools arrive only via manifest-keyword / semantic / find_tools hits, appended
at the END) and `default_permission: ask` (owner decision 3: every self-made
tool asks, whatever its readOnlyHint says). Header values keep the
`${RIKO_FORGE_KEY}` template: the key lives in the hub environment, is
expanded at connect time only (mcpmanager), and never enters the database,
API responses or logs. Nothing here stores anything in the hub DB except the
per-tool permission (a tools.permissions map entry for mcp_forge__<name>).

Proxy rules (skill): bodies are never logged, no upstream redirects are
followed, responses are size-capped and must be application/json, and every
upstream path is built from a fixed template with an id matching
FORGE_ID_RE — '../x' or an absolute URL in an id is refused before any
request leaves the hub.
"""
from __future__ import annotations

import hmac
import re
import threading
import time

import requests
from fastapi import Request

try:  # dual import (house script-mode style)
    from .tools.registry import ToolSpec
except (ImportError, SystemError):  # standalone: hub/ is on sys.path
    from tools.registry import ToolSpec  # type: ignore[no-redef]

SERVER_NAME = "forge"
ADMIN_TIMEOUT_S = 10.0      # dead forge must not stall the page
TEST_TIMEOUT_S = 30.0       # POST /config/test makes one tiny cloud call
NOT_CONFIGURED_MSG = "forge not configured (RIKO_FORGE_URL/RIKO_FORGE_KEY)"
UNREACHABLE_MSG = "forge unreachable"
MAX_RESPONSE_BYTES = 2_000_000     # proxy size cap on any forge answer
FORGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# manifest caps re-validated HUB-side (docs/TOOL_FORGE.md "Hub side"):
# a violating tool is never offered and the page shows the reason.
DESC_MAX_CHARS = 160
PARAMS_MAX = 6
SCHEMA_MAX_CHARS = 600
OUTPUT_MAX_CHARS = 2000      # result cap: min(manifest, this), CB2 shaper

# the ONE stable-prefix line, present only while forge is configured (<=120
# chars; pinned by tests/test_hub_tool_budget.py's upper-bound block)
PROMPT_LINE = ("Missing a tool? Use find_tools; if nothing fits, "
               "propose_tool asks the owner.")
assert len(PROMPT_LINE) <= 120

POLL_INTERVAL_S = 60.0       # GET /status cadence (tools_version + events)
KEYWORDS_MAX = 64            # manifest keywords mirrored into the pack vocab
PROPOSE_RESULT_MAX = 1200    # plain-line result cap for propose_tool

# TF10: the ONE queued note for the proposing persona's next
# person-originated turn (docs/TOOL_FORGE.md 'Hub side (TF10)'). ≤ 300
# chars, at most one per proposal; it rides the VOLATILE post-history
# system message, never the stable prefix (docs/API.md 'Prompt cache
# layout' — messages[0] must stay byte-identical or cache-0).
ASSESS_NOTE_MAX = 300
ASSESS_NOTE_PENDING_MAX = 4  # pending notes per persona (defensive bound)


def assessment_note(persona_id: str, row: dict) -> str:
    """The system-note text for a proposal that just reached `assessed`
    (contract wording, ≤ ASSESS_NOTE_MAX chars): the first option's title
    as '<title>' (fallback: the need) + the assessment summary. '' when
    the row cannot produce one (no persona — the note is per persona)."""
    if not str(persona_id or ""):
        return ""
    a = row.get("assessment")
    if not isinstance(a, dict):
        a = {}
    opts = a.get("options")
    if not isinstance(opts, list):
        opts = []
    title = ""
    for o in opts:
        if isinstance(o, dict) and str(o.get("title") or "").strip():
            title = str(o["title"]).strip()[:80]
            break
    if not title:
        title = str(row.get("need") or "").strip().replace("\n", " ")[:60]
    summary = str(a.get("summary") or "").strip().replace("\n", " ")
    joiner = " " if summary.endswith((".", "!", "?")) else ". "
    note = (f"Forge checked your proposal '{title}': {summary}"
            f"{joiner}Options are on the Forge tab.")
    if len(note) > ASSESS_NOTE_MAX:
        keep = ASSESS_NOTE_MAX - (len(note) - len(summary)) - 1
        summary = summary[:max(0, keep)] + "…"
        joiner = " " if summary.endswith((".", "!", "?")) else ". "
        note = (f"Forge checked your proposal '{title}': {summary}"
                f"{joiner}Options are on the Forge tab.")[:ASSESS_NOTE_MAX]
    return note


def valid_id(value: str) -> bool:
    """Proposal/build/tool ids accepted by the /api/forge/* templates."""
    return bool(FORGE_ID_RE.fullmatch(str(value or "")))


class ForgeError(Exception):
    """A forge failure the routes map to HTTP honestly.
    kind: 'not_configured' (503) | 'unreachable' (502, includes redirects,
    oversize and non-JSON answers) | 'rejected' (forge's own 4xx passthrough).
    `status` is forge's HTTP status when it answered; `payload` is forge's
    own JSON error body (e.g. deploy's {error, missing: [names]})."""

    def __init__(self, kind: str, message: str, status: int = 0,
                 payload: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}


def _mask_forge_config(cfg):
    """Belt on the forge config view: the two secret slots (openai.key,
    claude_code.token) can only ever leave the hub as {set: bool}. Targeted
    (not the generic mask) because config-carrying schemas use arbitrary
    property names."""
    if not isinstance(cfg, dict):
        return cfg
    out = dict(cfg)
    for sec in ("openai", "claude_code"):
        s = out.get(sec)
        if not isinstance(s, dict):
            continue
        s = dict(s)
        for k in ("key", "token"):
            if k in s:
                v = s[k]
                s[k] = ({"set": bool(v.get("set"))} if isinstance(v, dict)
                        else {"set": bool(str(v or "").strip())})
        out[sec] = s
    return out


def mask_secrets(obj: object) -> object:
    """Deep re-mask (belt, like hub/homelab.py): secret-shaped keys holding
    a real string become {set: true|false}; a stray plaintext secret can
    never reach a client or the hub DB."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and re.search(
                    r"(secret|password|passwd|token|api_?key|apikey|key"
                    r"|credential|authorization)s?$", k, re.IGNORECASE):
                if isinstance(v, dict) and "set" in v:
                    out[k] = {"set": bool(v["set"])}
                else:
                    out[k] = {"set": bool(str(v or "").strip())}
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(v) for v in obj]
    return obj


def schema_violation(description: str, parameters: dict,
                     schema_json: str = "") -> str:
    """'' when a forge tool's schema fits the manifest caps, else the short
    reason shown on the page (and the reason it is not offered)."""
    desc = str(description or "")
    if len(desc) > DESC_MAX_CHARS:
        return f"description {len(desc)} chars (max {DESC_MAX_CHARS})"
    props = (parameters or {}).get("properties") or {}
    if len(props) > PARAMS_MAX:
        return f"{len(props)} parameters (max {PARAMS_MAX})"
    schema = schema_json or ""
    if len(schema) > SCHEMA_MAX_CHARS:
        return f"input schema {len(schema)} chars (max {SCHEMA_MAX_CHARS})"
    return ""


def _tool_row_violation(row: dict) -> str:
    m = row.get("manifest") if isinstance(row.get("manifest"), dict) else row
    import json as _json
    schema = m.get("input_schema") or m.get("parameters") or {}
    try:
        text = _json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        text = str(schema)
    return schema_violation(m.get("description", ""), schema, text)


def _rows_of(raw, key: str) -> list:
    """Accept BOTH answer shapes: a bare JSON list (the TF2 fake) and the
    real forge's {"<key>": [...]} wrapper. The real forge wins; the hub
    normalizes so the page and the poller always see one plain list."""
    if isinstance(raw, dict):
        raw = raw.get(key)
    return raw if isinstance(raw, list) else []


def _norm_proposal(row) -> dict:
    """One proposal row -> the FLAT shape the page and _diff_states read:
    the real forge nests the proposal text under `body` ({need, examples,
    persona, existing_tool_names}) and carries only {id, state, created,
    build_id} at the top level. `tools` mirrors existing_tool_names (the
    TF2 page/test name)."""
    if not isinstance(row, dict):
        return {}
    out = dict(row)
    body = out.pop("body", None)
    if isinstance(body, dict):
        for k in ("need", "examples", "persona"):
            out.setdefault(k, body.get(k))
        if "existing_tool_names" in body:
            out.setdefault("tools", body.get("existing_tool_names"))
    for k in ("need", "persona"):
        if not isinstance(out.get(k), str):
            out[k] = ""
    ex = out.get("examples")
    out["examples"] = ex if isinstance(ex, list) else []
    tl = out.get("tools")
    out["tools"] = tl if isinstance(tl, list) else []
    return out


_BUILD_STATE_FETCH_MAX = 25   # page/poller lists are small; never fan out


def _with_build_states(client, rows: list) -> list:
    """The real GET /proposals rows carry NO build_state (builds are a
    separate resource) — fetch it for the proposals whose build is still
    moving (state 'approved'); everything else is terminal anyway."""
    budget = _BUILD_STATE_FETCH_MAX
    states = getattr(client, "_states", None) or {}
    for p in rows:
        bid = str(p.get("build_id") or "")
        if not bid or p.get("build_state") is not None or budget <= 0:
            continue
        # TF10: fetch while the build may still move ('approved') AND the
        # first time any build id appears — a fast forge can fail the build
        # before the hub ever polled during the 'approved' window, and the
        # diff needs the b: key to exist to report the failure.
        if str(p.get("state") or "") != "approved" and f"b:{bid}" in states:
            continue
        budget -= 1
        try:
            p["build_state"] = str(client.get_build(bid).get("state") or "")
        except ForgeError:
            p["build_state"] = ""
    return rows


def _norm_tool_row(row) -> dict:
    """One live-tool row -> the FLAT shape the page reads. The real forge
    wraps its manifest: {manifest:{name,description,…,secrets:[names]},
    version, enabled, calls, last_error, secrets:{NAME:{set}}}. Flatten the
    manifest to the top level but KEEP `manifest`, and keep the row-level
    secrets map (the set-flags) — it must not be clobbered by the manifest's
    secrets NAME list."""
    if not isinstance(row, dict):
        return {}
    m = row.get("manifest")
    if not isinstance(m, dict):
        return dict(row)
    out = dict(m)
    out["manifest"] = m
    out.setdefault("name", str(m.get("name") or ""))
    for k in ("version", "enabled", "calls", "last_error"):
        out[k] = row.get(k)
    sec = row.get("secrets")
    out["secrets"] = sec if isinstance(sec, dict) else {}
    # TF10: row-level settings map ({NAME: visible value|null}) — keep it,
    # same no-clobber rule as the secret set-flags above
    st = row.get("settings")
    out["settings"] = st if isinstance(st, dict) else {}
    return out


class ForgeClient:
    """One configured-or-not forge. Blocking calls run on FastAPI threadpool
    threads; the poller runs on its own daemon thread. `sync` is the hub's
    're-apply the env-default server list' callback, `reconnect` reconnects
    the `forge` MCP server, `get_tools`/`save_permission` reach the hub's own
    tool rows/permissions for the permission route."""

    def __init__(self, url: str = "", key: str = "", events=None):
        self.url = str(url or "").strip().rstrip("/")
        self.key = str(key or "").strip()
        self.events = events
        self._lock = threading.Lock()
        self.keywords: list[str] = []         # manifest keywords (pack vocab)
        self.tool_caps: dict[str, int] = {}   # raw tool name -> max_output_chars
        self.violations: dict[str, str] = {}  # model name -> not-offered reason
        self._tools_version: int | None = None
        self._states: dict[str, str] | None = None   # poll event baseline
        # TF10 assessment notes: persona_id -> pending notes (FIFO) + the
        # proposal ids that already queued one (at most one per proposal
        # ever). In-memory by design: a hub restart drops pending notes,
        # the facts stay on the Forge tab.
        self._notes_lock = threading.Lock()
        self._notes: dict[str, list] = {}
        self._noted_pids: set = set()

    def queue_assessment_note(self, persona_id: str, pid: str,
                              text: str) -> bool:
        """Queue the ONE note for a proposal that just reached `assessed`
        (docs/TOOL_FORGE.md 'Hub side (TF10)'): at most one per proposal,
        bounded pending queue per persona."""
        if not persona_id or not pid or not text or pid in self._noted_pids:
            return False
        with self._notes_lock:
            if pid in self._noted_pids:
                return False
            self._noted_pids.add(pid)
            q = self._notes.setdefault(persona_id, [])
            if len(q) < ASSESS_NOTE_PENDING_MAX:
                q.append(text[:ASSESS_NOTE_MAX])
            return True

    def take_assessment_note(self, persona_id: str) -> str:
        """Pop the oldest pending note (consumed once, on the persona's
        next person-originated turn; timer turns never touch it)."""
        with self._notes_lock:
            q = self._notes.get(persona_id) or []
            return q.pop(0) if q else ""

    @property
    def configured(self) -> bool:
        return bool(self.url and self.key)

    # ── forge API (docs/TOOL_FORGE.md "Forge API") ──────────────────────
    def _call(self, method: str, path: str, body: dict | None = None,
              timeout: float = ADMIN_TIMEOUT_S):
        if not self.configured:
            raise ForgeError("not_configured", NOT_CONFIGURED_MSG)
        try:
            r = requests.request(method, self.url + path, json=body,
                                 headers={"Authorization": f"Bearer {self.key}"},
                                 timeout=timeout, allow_redirects=False)
        except requests.RequestException:
            # never the URL/params: bodies and addresses stay unlogged here
            raise ForgeError("unreachable", UNREACHABLE_MSG)
        if r.is_redirect or 300 <= r.status_code < 400:
            # the hub follows NO upstream redirects (proxy rule)
            raise ForgeError("unreachable", UNREACHABLE_MSG)
        if r.status_code >= 400:
            detail = ""
            payload: dict = {}
            try:
                parsed = r.json()
                if isinstance(parsed, dict):
                    payload = parsed
                    detail = str(payload.get("error") or payload.get("detail")
                                 or "")[:200]
            except Exception:
                pass
            raise ForgeError("rejected", f"forge answered HTTP {r.status_code}"
                               f"{': ' + detail if detail else ''}"[:300],
                             status=r.status_code, payload=payload)
        ctype = str(r.headers.get("content-type") or "")
        if "json" not in ctype.lower():
            raise ForgeError("unreachable", UNREACHABLE_MSG)
        if len(r.content) > MAX_RESPONSE_BYTES:
            raise ForgeError("unreachable", UNREACHABLE_MSG)
        try:
            return r.json()
        except Exception:
            raise ForgeError("unreachable", UNREACHABLE_MSG)

    def status(self) -> dict:
        return self._call("GET", "/status")

    def get_config(self):
        return _mask_forge_config(self._call("GET", "/config"))

    def put_config(self, body: dict):
        # the real forge answers {"config": {...}}; the TF2 fake answered bare
        raw = self._call("PUT", "/config", body)
        if isinstance(raw, dict) and isinstance(raw.get("config"), dict):
            raw = raw["config"]
        return _mask_forge_config(raw)

    def test_config(self, body: dict | None = None) -> dict:
        return self._call("POST", "/config/test", body, TEST_TIMEOUT_S)

    def list_proposals(self, state: str = "") -> list:
        q = f"?state={state}" if valid_id(state) else ""
        rows = [_norm_proposal(p)
                for p in _rows_of(self._call("GET", "/proposals" + q),
                                  "proposals")]
        return _with_build_states(self, rows)

    def get_proposal(self, pid: str):
        return _with_build_states(
            self, [_norm_proposal(self._call("GET", f"/proposals/{pid}"))])[0]

    def approve_proposal(self, pid: str, body: dict | None = None):
        return self._call("POST", f"/proposals/{pid}/approve", body)

    def reject_proposal(self, pid: str):
        return self._call("POST", f"/proposals/{pid}/reject")

    def get_build(self, bid: str) -> dict:
        return self._call("GET", f"/builds/{bid}")

    def build_log(self, bid: str):
        return self._call("GET", f"/builds/{bid}/log")

    def build_files(self, bid: str):
        return self._call("GET", f"/builds/{bid}/files")

    def deploy_build(self, bid: str):
        return self._call("POST", f"/builds/{bid}/deploy")

    def cancel_build(self, bid: str):
        return self._call("POST", f"/builds/{bid}/cancel")

    def assess_proposal(self, pid: str):
        """TF10: owner retry of a failed feasibility check (only an
        assess_failed proposal re-queues; counts vs assessments_per_day)."""
        return self._call("POST", f"/proposals/{pid}/assess", {})

    def put_build_settings(self, bid: str, settings: dict):
        """TF10: PUT /builds/{bid}/settings — FLAT body {NAME: value|null}
        like secrets, but the values are plain and VISIBLE (host names,
        user names)."""
        return self._call("PUT", f"/builds/{bid}/settings", settings)

    def list_tools(self) -> list:
        # NOTE: rows carry arbitrary input_schema property names ("api_key"
        # is a legal *parameter* name), so the generic mask stays OFF here;
        # forge rows only ever hold {NAME: {set}} secret markers.
        return [_norm_tool_row(r)
                for r in _rows_of(self._call("GET", "/tools"), "tools")]

    def put_tool(self, name: str, body: dict):
        # Owner-authored REQUEST body: plaintext secret VALUES under
        # "secrets" are forwarded untouched (the masking belt only ever
        # applies to RESPONSES — masking a request would refuse the very
        # write the owner just made).
        return self._call("PUT", f"/tools/{name}", body)

    def put_build_secrets(self, name: str, secrets: dict):
        """PUT /builds/{bid}/secrets — the REAL forge takes a FLAT body
        {NAME: "value" | null} (blank/absent = unchanged, null = clear),
        not the page's {"secrets": {...}} wrapper."""
        return self._call("PUT", f"/builds/{name}/secrets", secrets)

    def retire_tool(self, name: str):
        return self._call("DELETE", f"/tools/{name}")

    # ── proposal submission (propose_tool executor) ─────────────────────
    def submit_proposal(self, need: str, examples: list[str],
                        persona: str, tool_names: list[str]) -> dict:
        """POST /proposals — returns {ok, id, state} or {ok: false, error}.
        Never raises: <1 s contract call, unreachable reports a plain reason
        (docs/TOOL_FORGE.md: the turn never waits for a build)."""
        if not self.configured:
            return {"ok": False, "error": NOT_CONFIGURED_MSG}
        try:
            out = self._call("POST", "/proposals", {
                "need": need, "examples": examples, "persona": persona,
                # the real field name (validate_proposal); the TF2 fake
                # ignored it and read "tools" — fake aligned TF3b onward
                "existing_tool_names": [str(n) for n in tool_names
                                        if valid_id(n)][:512]},
                timeout=ADMIN_TIMEOUT_S)
        except ForgeError as e:
            if e.kind == "rejected" and e.status == 429:
                return {"ok": False, "error": e.message or "forge cap reached",
                        "status": 429}
            return {"ok": False, "error": e.message,
                    "status": e.status or 502}
        return {"ok": True, "id": str(out.get("id") or ""),
                "state": str(out.get("state") or "")}

    # ── env-default MCP server ──────────────────────────────────────────
    def server(self) -> list[dict]:
        """The env-default `forge` MCP server (empty when not configured).
        `gating: relevant` keeps the pack out of the always-set; the
        `${RIKO_FORGE_KEY}` placeholder expands at connect time only."""
        if not self.configured:
            return []
        return [{"name": SERVER_NAME, "transport": "http", "enabled": True,
                 "url": f"{self.url}/mcp",
                 "headers": {"Authorization": "Bearer ${RIKO_FORGE_KEY}"},
                 "gating": "relevant", "default_permission": "ask"}]

    # ── hub-side schema revalidation + result caps ──────────────────────
    def note_manifests(self, rows: list) -> None:
        """Refresh keywords / result caps / violation reasons from forge's
        GET /tools rows (called by the poller)."""
        kw: list[str] = []
        caps: dict[str, int] = {}
        viols: dict[str, str] = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "")
            model = f"mcp_{SERVER_NAME}__{name}" if name else ""
            m = row.get("manifest") if isinstance(row.get("manifest"),
                                                  dict) else row
            for k in (m.get("keywords") or [])[:8]:
                k = str(k).strip().lower()
                if k and k not in kw:
                    kw.append(k)
            try:
                caps[name] = max(100, int(m.get("max_output_chars")
                                          or OUTPUT_MAX_CHARS))
            except (TypeError, ValueError):
                caps[name] = OUTPUT_MAX_CHARS
            reason = _tool_row_violation(row) or str(row.get("schema_issue")
                                                     or "")
            if reason and model:
                viols[model] = reason
        with self._lock:
            self.keywords = kw[:KEYWORDS_MAX]
            self.tool_caps = caps
            self.violations = viols

    def keywords_snapshot(self) -> list[str]:
        with self._lock:
            return list(self.keywords)

    def filter_specs(self, specs: list) -> list:
        """Drop forge pack tools whose schema violates the manifest caps
        (never offered; the reason shows on the page) and cap the rest's
        results at min(manifest.max_output_chars, 2000) BEFORE the CB2
        shaper runs (docs/TOOL_FORGE.md 'Hub side')."""
        if not self.configured:
            return specs
        out = []
        for s in specs:
            if getattr(s, "server", "") != SERVER_NAME:
                out.append(s)
                continue
            name = str(getattr(s, "display", "") or "")
            try:
                import json as _json
                schema_json = _json.dumps(
                    getattr(s, "parameters", None) or {},
                    ensure_ascii=False, separators=(",", ":"))
            except Exception:
                schema_json = ""
            reason = schema_violation(getattr(s, "description", ""),
                                      getattr(s, "parameters", None) or {},
                                      schema_json)
            if reason:
                self.violations[s.name] = reason
                continue
            self.violations.pop(s.name, None)
            cap = min(int(self.tool_caps.get(name) or OUTPUT_MAX_CHARS),
                      OUTPUT_MAX_CHARS)
            out.append(self._capped(s, cap))
        return out

    @staticmethod
    def _capped(spec, cap: int):
        """Same spec, run() wrapped with the result-size cap (the CB2
        shaper/truncate still runs afterwards in the toolloop)."""
        raw_run = spec.run

        def run(args, ctx=None, _r=raw_run, _cap=cap):
            payload = _r(args, ctx) if getattr(spec, "needs_ctx", False) \
                else _r(args)
            return _cap_payload(payload, _cap)

        return ToolSpec(
            name=spec.name, display=spec.display, description=spec.description,
            parameters=spec.parameters, source=spec.source, risk=spec.risk,
            run=run, label=spec.label, client_id=spec.client_id,
            available=spec.available,
            permission_override=spec.permission_override,
            permission_default=spec.permission_default,
            server=spec.server, needs_ctx=False)


def _cap_payload(payload, cap: int):
    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
        text = payload["text"]
        if len(text) > cap:
            payload = dict(payload)
            payload["text"] = (text[:cap]
                               + f"\n[truncated: forge output capped at "
                                 f"{cap} chars]")
    elif isinstance(payload, str) and len(payload) > cap:
        payload = (payload[:cap]
                   + f"\n[truncated: forge output capped at {cap} chars]")
    return payload


# ── poller ────────────────────────────────────────────────────────────────
class ForgePoller:
    """GET /status every `interval_s` (and on demand after a hub-side
    deploy/retire): reconnects the forge MCP server ONLY when
    tools_version changes, mirrors keywords/caps/violations from GET /tools
    while it is up, and publishes `forge_update` only on a real state
    change. All failures are swallowed (a dead forge must never touch chat);
    `stop` is a threading.Event so shutdown is instant."""

    def __init__(self, forge: ForgeClient, sync=None, reconnect=None):
        self.forge = forge
        self.sync = sync
        self.reconnect = reconnect
        self._wake = threading.Event()

    def wake(self) -> None:
        """Poll right now (hub deploy/retire routes call this)."""
        self._wake.set()

    def poll_once(self) -> dict:
        """One pass; returns a small outcome dict (tests observe it)."""
        out = {"polled": False, "reconnected": False, "events": []}
        try:
            status = self.forge.status()
        except ForgeError:
            return out
        out["polled"] = True
        version = status.get("tools_version")
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = None
        prev = self.forge._tools_version
        if prev is not None and version is not None and version != prev:
            try:
                if self.sync:
                    self.sync()
                if self.reconnect:
                    self.reconnect(SERVER_NAME)
                out["reconnected"] = True
            except Exception:
                pass
        if version is not None:
            self.forge._tools_version = version
        try:
            self.forge.note_manifests(self.forge.list_tools())
        except ForgeError:
            pass
        out["events"] = self._diff_states()
        return out

    def _diff_states(self) -> list[dict]:
        """Publish `forge_update` for proposals/builds whose state changed
        since the last poll (the FIRST poll only seeds the baseline)."""
        events: list[dict] = []
        try:
            proposals = self.forge.list_proposals()
        except ForgeError:
            return events
        seen: dict[str, str] = {}
        rows_by_id: dict[str, dict] = {}
        for p in proposals if isinstance(proposals, list) else []:
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or "")
            state = str(p.get("state") or "")
            if not pid or not state:
                continue
            seen[f"p:{pid}"] = state
            rows_by_id[pid] = p
            bid = str(p.get("build_id") or "")
            bstate = str(p.get("build_state") or "")
            if bid and bstate:
                seen[f"b:{bid}"] = bstate
        base = self.forge._states
        if base is None:
            self.forge._states = seen
            return events
        for key, state in seen.items():
            old = base.get(key)
            # TF10: a proposal can appear ALREADY assessed (fast forge,
            # slow poll). Its owner still gets the note and the page still
            # gets the event — fire on first sight for the actionable
            # states; fresh 'proposed' rows stay silent.
            if old is None and state not in ("assessed", "assess_failed",
                                             "handoff", "failed"):
                continue
            if old != state:
                kind, ident = key.split(":", 1)
                payload = ({"proposal_id": ident, "state": state}
                           if kind == "p" else
                           {"build_id": ident, "state": state})
                events.append(payload)
                if kind == "p" and state == "assessed":
                    # TF10: the ONE note for the proposing persona's next
                    # person-originated turn (at most one per proposal)
                    row = rows_by_id.get(ident) or {}
                    note = assessment_note(str(row.get("persona") or ""),
                                           row)
                    if note:
                        self.forge.queue_assessment_note(
                            str(row.get("persona") or ""), ident, note)
                if self.forge.events is not None:
                    try:
                        self.forge.events.publish("forge_update", **payload)
                    except Exception:
                        pass
        self.forge._states = seen
        return events

    def run_forever(self, stop: threading.Event,
                    interval_s: float = POLL_INTERVAL_S) -> None:
        while not stop.is_set():
            if self.forge.configured:
                try:
                    self.poll_once()
                except Exception:
                    pass
            # wake() polls early (deploy/retire); stop exits immediately
            self._wake.wait(interval_s)
            self._wake.clear()


# ── /api/forge/* routes (registered by server.py) ─────────────────────────
def register_routes(app, forge: ForgeClient, poller: ForgePoller, *,
                    mcp_manager=None, mcp_servers=None,
                    save_permission=None, get_permission=None) -> None:
    """Hub-side mirror of the forge admin API (docs/API.md 'Tool forge').
    Not configured → 503 with the exact contract message; unreachable → 502;
    forge's own 4xx pass through; ids are validated before any request.
    `save_permission(name, permission)` persists
    tools.permissions[mcp_forge__<name>] in server.py."""

    def fail(e: ForgeError):
        from fastapi.responses import JSONResponse
        # the real forge answers 400 (bad body / unknown secret name) and
        # 409 (state gates: deploy without secrets, approve twice) — both
        # are owner-facing and pass through with the forge's own message
        code = (503 if e.kind == "not_configured"
                else 502 if e.kind == "unreachable"
                else e.status if e.status in (400, 404, 409, 422, 429)
                else 502)
        return JSONResponse({"error": e.message, "detail": e.message},
                            status_code=code)

    def err(code: int, msg: str):
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": msg, "detail": msg}, status_code=code)

    def bad_id(*ids):
        """None when every id fits the template regex, else a 400 — the id
        NEVER reaches a forge URL (fixed templates only)."""
        from fastapi.responses import JSONResponse
        for v in ids:
            if not valid_id(v):
                return JSONResponse(
                    {"error": "invalid id", "detail":
                     "ids must match ^[A-Za-z0-9_-]{1,64}$"},
                    status_code=400)
        return None

    def rows_with_hub_state(rows):
        """Annotate GET /tools rows with the hub-side view: not-offered
        reason and the current permission selection (empty = the per-server
        default `ask`, owner decision 3)."""
        out = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            row = dict(row)
            model = f"mcp_{SERVER_NAME}__{row.get('name') or ''}"
            row["schema_violation"] = (forge.violations.get(model)
                                       or _tool_row_violation(row))
            # per-tool permission: empty = the server default (ask); the
            # page shows this as its current selection.
            try:
                row["permission"] = (get_permission(model)
                                     if get_permission else "") or ""
            except Exception:
                row["permission"] = ""
            out.append(row)
        return out

    @app.get("/api/forge/status")
    def forge_status():
        mcp_rows = []
        if mcp_manager is not None and mcp_servers is not None:
            mcp_rows = [r for r in mcp_manager.status(mcp_servers())
                        if r.get("name") == SERVER_NAME]
        if not forge.configured:
            return {"configured": False, "reachable": False,
                    "error": NOT_CONFIGURED_MSG, "status": {},
                    "proposals_awaiting": 0, "builds_awaiting": 0,
                    "violations": dict(forge.violations), "mcp": mcp_rows}
        try:
            status = forge.status()
            try:
                _tools = forge.list_tools()   # noqa: F841 — reachability too
            except ForgeError:
                pass
        except ForgeError as e:
            return {"configured": True, "reachable": False,
                    "error": e.message, "status": {},
                    "proposals_awaiting": 0, "builds_awaiting": 0,
                    "violations": dict(forge.violations), "mcp": mcp_rows}
        # the REAL forge: proposals carry the awaiting state, live tool rows
        # do not (TF2 counted a manifest.state that only the fake had).
        # builds_awaiting = an approved proposal whose build sits in
        # awaiting_owner (owner-decision gate before deploy).
        # TF10: with the feasibility check the awaiting-approval state is
        # `assessed` (options picked on the page); `assess_failed` counts
        # too — the owner is the only one who can hit Retry assessment.
        awaiting_p = 0
        open_p = 0
        try:
            for p in forge.list_proposals():
                pst = str(p.get("state") or "")
                if pst in ("assessed", "assess_failed"):
                    open_p += 1
                elif (pst == "approved"
                      and str(p.get("build_state") or "") == "awaiting_owner"):
                    awaiting_p += 1
        except ForgeError:
            pass
        return {"configured": True, "reachable": True, "error": "",
                "status": status, "proposals_awaiting": open_p,
                "builds_awaiting": awaiting_p,
                "violations": dict(forge.violations), "mcp": mcp_rows}

    @app.get("/api/forge/config")
    def forge_get_config():
        try:
            return forge.get_config()
        except ForgeError as e:
            return fail(e)

    @app.put("/api/forge/config")
    async def forge_put_config(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(422, "body must be a JSON object")
        try:
            out = forge.put_config(body)
        except ForgeError as e:
            return fail(e)
        poller.wake()
        return {"config": out}

    @app.post("/api/forge/config/test")
    async def forge_test_config(request: Request):
        body = None
        raw = await request.body()
        if raw:
            try:
                body = __import__("json").loads(raw)
            except Exception:
                return err(400, "invalid JSON body")
        try:
            return forge.test_config(body if isinstance(body, dict) else None)
        except ForgeError as e:
            return fail(e)

    @app.get("/api/forge/proposals")
    def forge_proposals(state: str = ""):
        if state and not valid_id(state):
            return bad_id(state)
        try:
            return forge.list_proposals(state)
        except ForgeError as e:
            return fail(e)

    @app.get("/api/forge/proposals/{pid}")
    def forge_proposal(pid: str):
        if bad_id(pid):
            return bad_id(pid)
        try:
            return forge.get_proposal(pid)
        except ForgeError as e:
            return fail(e)

    @app.post("/api/forge/proposals/{pid}/approve")
    async def forge_approve(pid: str, request: Request):
        if bad_id(pid):
            return bad_id(pid)
        body = None
        raw = await request.body()
        if raw:
            try:
                body = __import__("json").loads(raw)
            except Exception:
                return err(400, "invalid JSON body")
            if not isinstance(body, dict):
                return err(422, "body must be a JSON object")
        # TF10: approval means PICKING an option ({option: "a", need?}).
        # The hub only checks the shape; the forge enforces that the
        # proposal is `assessed` and the option id exists (409/400).
        if body is not None and "option" in body:
            opt = body["option"]
            if not isinstance(opt, str) or not valid_id(opt):
                return err(422, "option must be an id matching "
                                "^[A-Za-z0-9_-]{1,64}$")
        if body is not None and "need" in body and not isinstance(
                body["need"], str):
            return err(422, "need must be a string")
        try:
            out = forge.approve_proposal(pid, body)
        except ForgeError as e:
            return fail(e)
        poller.wake()
        return out

    @app.post("/api/forge/proposals/{pid}/assess")
    def forge_assess(pid: str):
        """TF10: retry the feasibility check of an assess_failed proposal
        (forge 409s any other state; caps.assessments_per_day -> 429)."""
        if bad_id(pid):
            return bad_id(pid)
        try:
            out = forge.assess_proposal(pid)
        except ForgeError as e:
            return fail(e)
        poller.wake()
        return out

    @app.post("/api/forge/proposals/{pid}/reject")
    def forge_reject(pid: str):
        if bad_id(pid):
            return bad_id(pid)
        try:
            out = forge.reject_proposal(pid)
        except ForgeError as e:
            return fail(e)
        poller.wake()
        return out

    @app.get("/api/forge/builds/{bid}")
    def forge_build(bid: str):
        if bad_id(bid):
            return bad_id(bid)
        try:
            return forge.get_build(bid)
        except ForgeError as e:
            return fail(e)

    @app.get("/api/forge/builds/{bid}/log")
    def forge_build_log(bid: str):
        if bad_id(bid):
            return bad_id(bid)
        try:
            return forge.build_log(bid)
        except ForgeError as e:
            return fail(e)

    @app.get("/api/forge/builds/{bid}/files")
    def forge_build_files(bid: str):
        if bad_id(bid):
            return bad_id(bid)
        try:
            return forge.build_files(bid)
        except ForgeError as e:
            return fail(e)

    @app.post("/api/forge/builds/{bid}/deploy")
    def forge_deploy(bid: str):
        if bad_id(bid):
            return bad_id(bid)
        try:
            out = forge.deploy_build(bid)
        except ForgeError as e:
            if e.status == 409 and (isinstance(e.payload.get("missing"), list)
                                    or isinstance(
                                        e.payload.get("missing_set"), list)):
                # the real forge's combined gate (TF11): {error, missing:
                # [SECRETS], missing_set: [SETTINGS]} — the page shows
                # exactly which ones, on both hint lines
                miss = [str(m)[:64] for m in e.payload.get("missing")
                        or []][:32]
                miss_set = [str(m)[:64] for m in e.payload.get("missing_set")
                            or []][:32]
                parts = []
                if miss:
                    parts.append("secrets not set: " + ", ".join(miss))
                if miss_set:
                    parts.append("settings not set: " + ", ".join(miss_set))
                msg = ("; ".join(parts)
                       or e.message or "not deployable")
                from fastapi.responses import JSONResponse
                return JSONResponse({"error": msg, "detail": msg,
                                     "missing": miss,
                                     "missing_set": miss_set},
                                    status_code=409)
            return fail(e)
        poller.wake()      # deploy changes tools_version: apply it now
        return out

    @app.put("/api/forge/builds/{bid}/secrets")
    async def forge_build_secrets(bid: str, request: Request):
        """Owner sets a build's declared tool secrets BEFORE the first
        deploy (docs/TOOL_FORGE.md TF1 'pre-deploy secrets route' gap,
        TF3b). Page body {secrets: {NAME: "value" | null}}; the real forge
        takes the FLAT map. Values are write-only: forwarded once, never
        logged, never stored hub-side; the response re-masks to
        {NAME: {set}} so the plaintext never comes back."""
        if bad_id(bid):
            return bad_id(bid)
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(422, "body must be a JSON object")
        secrets = body.get("secrets")
        if not isinstance(secrets, dict):
            return err(422, "secrets must be an object")
        flat: dict[str, object] = {}
        for k, v in secrets.items():
            if not valid_id(k):
                return err(422, "secret names must match "
                                "^[A-Za-z0-9_-]{1,64}$")
            if v is not None and not isinstance(v, str):
                return err(422, "secret values must be strings or null")
            flat[k] = v
        try:
            forge.put_build_secrets(bid, flat)
        except ForgeError as e:
            return fail(e)
        poller.wake()      # deployability changed; refresh the page state
        return {"ok": True,
                "secrets": {k: {"set": v is not None and str(v).strip() != ""}
                            for k, v in flat.items()}}

    @app.put("/api/forge/builds/{bid}/settings")
    async def forge_build_settings(bid: str, request: Request):
        """TF10: owner sets a build's declared tool SETTINGS (host names,
        user names — plain owner values, NOT secrets). Page body
        {settings: {NAME: "value" | null}}; the forge takes the FLAT map
        like secrets. Values are visible: they round-trip plainly."""
        if bad_id(bid):
            return bad_id(bid)
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(422, "body must be a JSON object")
        settings = body.get("settings")
        if not isinstance(settings, dict):
            return err(422, "settings must be an object")
        flat: dict[str, object] = {}
        for k, v in settings.items():
            if not valid_id(k):
                return err(422, "setting names must match "
                                "^[A-Za-z0-9_-]{1,64}$")
            if v is not None and not isinstance(v, str):
                return err(422, "setting values must be strings or null")
            flat[k] = v
        try:
            forge.put_build_settings(bid, flat)
        except ForgeError as e:
            return fail(e)
        poller.wake()      # deployability changed; refresh the page state
        return {"ok": True, "settings": flat}

    @app.post("/api/forge/builds/{bid}/cancel")
    def forge_cancel(bid: str):
        if bad_id(bid):
            return bad_id(bid)
        try:
            out = forge.cancel_build(bid)
        except ForgeError as e:
            return fail(e)
        poller.wake()
        return out

    @app.get("/api/forge/tools")
    def forge_tools_route():
        try:
            rows = forge.list_tools()
        except ForgeError as e:
            return fail(e)
        return rows_with_hub_state(rows)

    @app.put("/api/forge/tools/{name}")
    async def forge_put_tool(name: str, request: Request):
        if bad_id(name):
            return bad_id(name)
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(422, "body must be a JSON object")
        secrets = body.get("secrets")
        if secrets is not None:
            if not isinstance(secrets, dict):
                return err(422, "secrets must be an object")
            for v in secrets.values():
                if v is not None and not isinstance(v, str):
                    return err(422, "secret values must be strings or null")
        # TF10: {settings: {NAME: value|null}} — same shape as secrets, but
        # the values are plain and visible (they round-trip in responses)
        settings = body.get("settings")
        if settings is not None:
            if not isinstance(settings, dict):
                return err(422, "settings must be an object")
            for k, v in settings.items():
                if not valid_id(k):
                    return err(422, "setting names must match "
                                    "^[A-Za-z0-9_-]{1,64}$")
                if v is not None and not isinstance(v, str):
                    return err(422, "setting values must be strings or null")
        try:
            out = forge.put_tool(name, body)
        except ForgeError as e:
            return fail(e)
        poller.wake()
        return out

    @app.delete("/api/forge/tools/{name}")
    def forge_retire_tool(name: str):
        if bad_id(name):
            return bad_id(name)
        try:
            out = forge.retire_tool(name)
        except ForgeError as e:
            return fail(e)
        poller.wake()      # retire changes tools_version: apply it now
        return out

    @app.put("/api/forge/tools/{name}/permission")
    async def forge_tool_permission(name: str, request: Request):
        """Hub-side setting for mcp_forge__<name> (ask | always | never),
        stored as an explicit tools.permissions entry; it beats the
        per-server `default_permission: ask`."""
        if bad_id(name):
            return bad_id(name)
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        perm = str((body or {}).get("permission") or "") if isinstance(
            body, dict) else ""
        if perm not in ("ask", "always", "never"):
            return err(422, "permission must be ask, always or never")
        if save_permission is None:
            return fail(ForgeError("not_configured", NOT_CONFIGURED_MSG))
        try:
            save_permission(f"mcp_{SERVER_NAME}__{name}", perm)
        except Exception:
            return err(500, "could not save permission")
        return {"ok": True, "name": f"mcp_{SERVER_NAME}__{name}",
                "permission": perm}

    # Last: anything else under /api/forge/ (an id carrying an encoded
    # slash — '../x', an absolute URL — never matched a fixed template, so
    # no request ever left the hub) is an invalid id, never a silent 404.
    def _forge_unknown(tail: str = ""):
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": "invalid id", "detail":
                             "ids must match ^[A-Za-z0-9_-]{1,64}$"},
                            status_code=400)

    for _m in ("get", "post", "put", "delete"):
        getattr(app, _m)(f"/api/forge/{{tail:path}}")(
            lambda tail="": _forge_unknown(tail))
