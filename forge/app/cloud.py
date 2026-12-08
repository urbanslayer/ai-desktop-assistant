"""Cloud orchestrator backends + the local implementer (docs/TOOL_FORGE.md).

The cloud PLANS (manifest + frozen tests), REVIEWS and, after 2 failed
reviews, WRITES the implementation. It never sees chat history.

backends:
  claude-code  the `claude` CLI headless (-p) with the owner's subscription
               token; exact argv pinned by tests; token lives only in the
               subprocess env and is scrubbed from any message.
  openai       any OpenAI-compatible /chat/completions with json_schema
               output (json_object fallback on 400); cost from usage.cost
               (OpenRouter), else priced tokens, else cost_unknown.
  fake         scripted backend for tests + RIKO_FORGE_FAKE_BACKENDS=1.

The local model ("auto" = the RESIDENT chat model only, docs/MODEL_AUTO.md)
implements under the frozen tests; it never triggers a model load.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

# scratch-only fake recipient for the TF9SMTP fake plan (public-repo rule:
# test address space only; the container check sends to this exact address)
MAIL_ALLOWED_TO = "owner" + "@mail.local"

CLAUDE_CLI = "claude"
# pinned in forge/Dockerfile; kept here for the argv-pinning test message
CLAUDE_VERSION = "2.1.337"


class CloudError(Exception):
    pass


class NoResidentModel(Exception):
    pass


class CloudReply:
    def __init__(self, data: dict, *, cost: float | None = None,
                 notional_cost: float = 0.0, cost_unknown: bool = False):
        self.data = data
        self.cost = cost                  # billable spend (paid backends only)
        self.notional_cost = notional_cost  # logged only (claude-code)
        self.cost_unknown = cost_unknown


# --------------------------------------------------------------------------
# tiny JSON-Schema subset validator (for json_object fallback + replies)
# --------------------------------------------------------------------------

def validate_against(data, schema, path="$"):
    if not isinstance(schema, dict):
        return
    t = schema.get("type")
    if t == "object":
        if not isinstance(data, dict):
            raise CloudError(f"{path}: expected object")
        for req in schema.get("required", []):
            if req not in data:
                raise CloudError(f"{path}: missing required {req!r}")
        for k, sub in (schema.get("properties") or {}).items():
            if k in data:
                validate_against(data[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(data, list):
            raise CloudError(f"{path}: expected array")
        for i, item in enumerate(data):
            validate_against(item, schema.get("items") or {}, f"{path}[{i}]")
    elif t == "string":
        if not isinstance(data, str):
            raise CloudError(f"{path}: expected string")
        if "maxLength" in schema and len(data) > schema["maxLength"]:
            raise CloudError(f"{path}: string too long")
    elif t == "integer":
        if not isinstance(data, int) or isinstance(data, bool):
            raise CloudError(f"{path}: expected integer")
    elif t == "number":
        if not isinstance(data, (int, float)) or isinstance(data, bool):
            raise CloudError(f"{path}: expected number")
    elif t == "boolean":
        if not isinstance(data, bool):
            raise CloudError(f"{path}: expected boolean")
    if "enum" in schema and data not in schema["enum"]:
        raise CloudError(f"{path}: {data!r} not in enum")


def _http_json(url: str, payload: dict, headers: dict, timeout: float):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(64 * 1024))
        except Exception:
            body = {}
        return exc.code, body
    except Exception as exc:
        raise CloudError(f"backend unreachable: {type(exc).__name__}") from None


# --------------------------------------------------------------------------
# claude-code backend
# --------------------------------------------------------------------------

def claude_argv(schema: dict, model: str, budget_usd: float | None) -> list[str]:
    """The ONE pinned invocation shape (contract + acceptance)."""
    argv = [CLAUDE_CLI, "-p", "--output-format", "json",
            "--json-schema", json.dumps(schema, separators=(",", ":")),
            "--tools", "", "--strict-mcp-config", "--no-session-persistence",
            "--model", model]
    if budget_usd is not None:
        argv += ["--max-budget-usd", f"{float(budget_usd):.4f}"]
    return argv


class ClaudeCodeBackend:
    """One-shot `claude -p` per step. token: CLAUDE_CODE_OAUTH_TOKEN, present
    ONLY in the subprocess env; HOME + cwd are throwaway temp dirs."""

    name = "claude-code"
    paid = False  # subscription: notional cost logged, not capped

    def __init__(self, token: str, model: str = "sonnet", *, runner=None,
                 cli: str = CLAUDE_CLI, timeout: float = 600.0):
        self.token = token
        self.model = model
        self.cli = cli
        self.timeout = timeout
        self.runner = runner or self._default_runner

    def _default_runner(self, argv, prompt: str, env: dict, cwd: str,
                        timeout: float):
        return subprocess.run(argv, input=prompt, capture_output=True,
                              text=True, env=env, cwd=cwd, timeout=timeout)

    def _scrub(self, text: str) -> str:
        return text.replace(self.token, "***") if self.token else text

    def complete(self, system: str, user: str, schema: dict,
                 budget_left: float | None = None) -> CloudReply:
        if not self.token:
            raise CloudError("claude-code: no token configured")
        home = tempfile.mkdtemp(prefix="forge-claude-home-")
        cwd = tempfile.mkdtemp(prefix="forge-claude-cwd-")
        try:
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": home,
                "CLAUDE_CODE_OAUTH_TOKEN": self.token,
            }
            argv = claude_argv(schema, self.model, budget_left)
            prompt = f"{system}\n\n---\n\n{user}\n"
            try:
                proc = self.runner(argv, prompt, env, cwd, self.timeout)
            except Exception as exc:
                raise CloudError(self._scrub(
                    f"claude-code run failed: {type(exc).__name__}")) from None
            if getattr(proc, "returncode", 1) != 0:
                raise CloudError(self._scrub(
                    f"claude-code exited {proc.returncode}: "
                    f"{self._scrub(str(getattr(proc, 'stderr', ''))[:300])}"))
            try:
                env_json = json.loads(proc.stdout)
            except (json.JSONDecodeError, TypeError):
                raise CloudError("claude-code returned non-JSON output") from None
            if not isinstance(env_json, dict) or env_json.get("is_error"):
                raise CloudError("claude-code error: "
                                 f"subtype={env_json.get('subtype')!r}"
                                 if isinstance(env_json, dict)
                                 else "claude-code error envelope")
            data = env_json.get("structured_output")
            if data is None and isinstance(env_json.get("result"), str):
                try:
                    data = json.loads(env_json["result"])
                except json.JSONDecodeError:
                    data = None
            if not isinstance(data, dict):
                raise CloudError("claude-code envelope has no structured_output")
            validate_against(data, schema)
            try:
                notional = float(env_json.get("total_cost_usd") or 0.0)
            except (TypeError, ValueError):
                notional = 0.0
            return CloudReply(data, cost=None, notional_cost=notional)
        finally:
            shutil.rmtree(home, ignore_errors=True)
            shutil.rmtree(cwd, ignore_errors=True)


# --------------------------------------------------------------------------
# openai-compatible backend
# --------------------------------------------------------------------------

class OpenAIBackend:
    name = "openai"
    paid = True

    def __init__(self, base_url: str, key: str, model: str, *,
                 price_in: float = 0.0, price_out: float = 0.0,
                 transport=None, timeout: float = 300.0, max_tokens: int = 8000):
        self.base_url = base_url.rstrip("/")
        self.key = key
        self.model = model
        self.price_in = float(price_in or 0)
        self.price_out = float(price_out or 0)
        self.timeout = timeout
        self.max_tokens = max_tokens
        self._http = transport or _http_json

    def _post(self, payload: dict):
        status, body = self._http(f"{self.base_url}/chat/completions", payload,
                                  {"authorization": f"Bearer {self.key}"},
                                  self.timeout)
        return status, body

    def complete(self, system: str, user: str, schema: dict,
                 budget_left: float | None = None) -> CloudReply:
        if not self.base_url or not self.model:
            raise CloudError("openai: base_url/model not configured")
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": user}]
        common = {"model": self.model, "messages": messages,
                  "max_tokens": self.max_tokens, "temperature": 0}
        fmt = {"type": "json_schema", "json_schema":
               {"name": "step", "schema": schema, "strict": True}}
        status, body = self._post({**common, "response_format": fmt})
        fallback = False
        if status == 400:
            text = json.dumps(body).lower()
            if "response_format" in text or "json_schema" in text:
                status, body = self._post(
                    {**common, "response_format": {"type": "json_object"}})
                fallback = True
        if status != 200:
            raise CloudError(f"openai backend error {status}")
        try:
            content = body["choices"][0]["message"]["content"]
            data = json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            raise CloudError("openai backend returned unusable content") from None
        if fallback:
            validate_against(data, schema)  # provider didn't enforce the schema
        usage = body.get("usage") or {}
        cost = None
        unknown = False
        try:
            raw_cost = usage.get("cost")
            if raw_cost is not None:
                cost = float(raw_cost)
        except (TypeError, ValueError):
            cost = None
        if cost is None:
            if self.price_in > 0 or self.price_out > 0:
                cost = (int(usage.get("prompt_tokens") or 0) * self.price_in
                        + int(usage.get("completion_tokens") or 0) * self.price_out) / 1e6
            else:
                cost, unknown = 0.0, True
        return CloudReply(data, cost=cost, notional_cost=cost or 0.0,
                          cost_unknown=unknown)


# --------------------------------------------------------------------------
# fake backends (tests + RIKO_FORGE_FAKE_BACKENDS=1 container check)
# --------------------------------------------------------------------------

class ScriptedCloud:
    """Cloud stub replaying a list of replies; each item is a dict (data), a
    CloudReply, or a CloudError instance (raised). Records every prompt.

    TF9: assess-schema calls (feasibility check) do NOT consume the build
    script and land in .assess_calls, so every pre-TF9 test's script and
    .calls indices stay valid. To script an assess reply explicitly, put
    ``{"__assess__": {...reply...}}`` at the needed position — assess calls
    pop those in order. Otherwise a canned feasible reply is derived from
    the next scripted plan item (its validated manifest), so the approved
    option always matches what the plan will build."""

    name = "fake"
    paid = True

    def __init__(self, script: list):
        self.script = list(script)
        self.calls: list[dict] = []
        self.assess_calls: list[dict] = []

    @staticmethod
    def _is_assess(schema) -> bool:
        return isinstance(schema, dict) and schema.get("required") == [
            "verdict", "summary", "options", "questions"]

    def _canned_assess(self) -> dict:
        from .spec import SpecError, validate_manifest
        eps, setnames, secretnames = [], [], []
        for item in self.script:
            if isinstance(item, dict) and "__assess__" not in item \
                    and isinstance(item.get("manifest"), dict):
                try:
                    m = validate_manifest(copy.deepcopy(item["manifest"]))
                    eps = m["endpoints"]
                    setnames = [s if isinstance(s, str) else s.get("name", "")
                                for s in m["settings"]]
                    secretnames = list(m["secrets"])
                except SpecError:
                    pass
                break
        risk = "write" if any(e.get("access") == "write" for e in eps) \
            else "read"
        return {"verdict": "feasible",
                "summary": "scripted default assessment",
                "options": [{"id": "a", "kind": "forge_tool",
                             "title": "build the tool",
                             "summary": "scripted", "endpoints": eps,
                             "settings": setnames, "secrets": secretnames,
                             "owner_setup": "", "risk": risk,
                             "est_cost_usd": 0.3}],
                "questions": []}

    def complete(self, system, user, schema, budget_left=None) -> CloudReply:
        if self._is_assess(schema):
            self.assess_calls.append({"system": system, "user": user,
                                      "schema": schema,
                                      "budget_left": budget_left})
            if self.script and isinstance(self.script[0], dict) \
                    and "__assess__" in self.script[0]:
                item = self.script.pop(0)["__assess__"]
            else:
                item = self._canned_assess()
            if isinstance(item, CloudError):
                raise item
            if isinstance(item, CloudReply):
                return item
            return CloudReply(item, cost=0.0, notional_cost=0.0)
        self.calls.append({"system": system, "user": user, "schema": schema,
                           "budget_left": budget_left})
        if not self.script:
            raise CloudError("ScriptedCloud: script exhausted")
        item = self.script.pop(0)
        if isinstance(item, CloudError):
            raise item
        if isinstance(item, CloudReply):
            return item
        return CloudReply(item, cost=0.0, notional_cost=0.0)


class ScriptedLocal:
    """Local-model stub: returns tool.py bodies; items may be Exception."""

    def __init__(self, replies: list):
        self.replies = list(replies)
        self.calls: list[dict] = []

    def implement(self, prompt: str) -> str:
        self.calls.append({"prompt": prompt})
        if not self.replies:
            raise CloudError("ScriptedLocal: script exhausted")
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return str(item)


class FakeCloudFromEnv:
    """Deterministic cloud for the container check (fake backends switch):
    plans a fixed `echo_back` tool, always reviews pass unless the tool code
    says REVIEW_FAIL. TF9: requests tagged TF9IMAP / TF9SMTP / TF9SSH /
    TF9SMB get the
    matching brokered-protocol plan (endpoints + settings + secrets), and a
    feasibility-assess call answers with the canned feasible assessment
    derived from the plan the request will get."""

    name = "fake"
    paid = False

    _ASSESS_REQUIRED = ["verdict", "summary", "options", "questions"]

    PLAN = {
        "feasible": True,
        "manifest": {
            "name": "echo_back", "version": 1,
            "description": "Echo the given text back.",
            "keywords": ["echo", "test"],
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"]},
            "risk": "read", "hosts": [], "secrets": [],
            "timeout_s": 10, "max_output_chars": 500,
        },
        "test_tool_py": (
            "from forge.toolkit.testing import FakeCtx\n"
            "import tool\n"
            "def test_echo():\n"
            "    out = tool.run({'text': 'hi'}, FakeCtx())\n"
            "    assert out == 'echo: hi'\n"),
        "implementation_notes": "Return 'echo: ' + args['text'].",
    }

    _PARAMS_EMPTY = {"type": "object", "properties": {}, "required": []}

    PLAN_TF9 = {
        "TF9BAD": {
            "name": "meta_probe",
            "description": "Probe: endpoint at the metadata address.",
            "keywords": ["probe", "metadata"],
            "endpoints": [{
                "id": "mail", "proto": "imap", "host": "169.254.169.254",
                "port": 143, "access": "read", "tls": "insecure-lan",
                "user_secret": "IMAP_USER", "pass_secret": "IMAP_PASS",
                "note": "always-refused class"}],
            "settings": [], "secrets": ["IMAP_USER", "IMAP_PASS"],
            "test_tool_py": (
                "import tool\n"
                "def test_never():\n"
                "    assert True\n"),
        },
        "TF9SELF": {
            "name": "self_probe",
            "description": "Probe: endpoint at forge-api's own address.",
            "keywords": ["probe", "self"],
            "endpoints": [{
                "id": "mail", "proto": "imap", "host": "forge-api",
                "port": 3143, "access": "read", "tls": "insecure-lan",
                "user_secret": "IMAP_USER", "pass_secret": "IMAP_PASS",
                "note": "forge-internal address"}],
            "settings": [], "secrets": ["IMAP_USER", "IMAP_PASS"],
            "test_tool_py": (
                "import tool\n"
                "def test_never():\n"
                "    assert True\n"),
        },
        "TF9IMAP": {
            "name": "mail_latest",
            "description": "Latest subject from the fake IMAP mailbox.",
            "keywords": ["mail", "inbox", "imap"],
            "endpoints": [{
                "id": "mail", "proto": "imap", "host": "greenmail",
                "port": 3143, "access": "read", "tls": "insecure-lan",
                "user_secret": "IMAP_USER", "pass_secret": "IMAP_PASS",
                "note": "greenmail on the scratch network"}],
            "settings": [], "secrets": ["IMAP_USER", "IMAP_PASS"],
            "test_tool_py": (
                "from forge.toolkit.testing import FakeCtx\n"
                "import tool\n"
                "def test_latest():\n"
                "    ctx = FakeCtx(imap={'mail': {'search': {'messages': ["
                "{'uid': 1, 'subject': 's', 'from': 'f@x'}]}}})\n"
                "    out = tool.run({}, ctx)\n"
                "    assert out == 'SUBJ:s|FROM:f@x'\n"),
        },
        "TF9SMTP": {
            "name": "mail_send",
            "description": "Send a short note to the owner's allowed address.",
            "keywords": ["mail", "send", "smtp"],
            "parameters": {
                "type": "object",
                "properties": {"to": {"type": "string"},
                               "body": {"type": "string"}},
                "required": ["to"]},
            "endpoints": [{
                "id": "relay", "proto": "smtp", "host": "greenmail",
                "port": 3025, "access": "write", "tls": "insecure-lan",
                "user_secret": "SMTP_USER", "pass_secret": "SMTP_PASS",
                "allowed_recipients": [MAIL_ALLOWED_TO],
                "note": "greenmail on the scratch network"}],
            "settings": [], "secrets": ["SMTP_USER", "SMTP_PASS"],
            "test_tool_py": (
                "from forge.toolkit.testing import FakeCtx\n"
                "import tool\n"
                "def test_send():\n"
                "    ctx = FakeCtx(smtp={'relay': {'send': {'ok': True}}})\n"
                "    out = tool.run({'to': 'owner@mail.local'}, ctx)\n"
                "    assert out == 'SENT:owner@mail.local'\n"),
        },
        "TF9SSH": {
            "name": "box_uptime",
            "description": "Run uptime on the ssh box and return stdout.",
            "keywords": ["ssh", "uptime", "server"],
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": []},
            "endpoints": [{
                "id": "box", "proto": "ssh", "host": "$SSH_HOST",
                "port": 2222, "access": "write", "commands": ["uptime"],
                "user_secret": "SSH_USER", "pass_secret": "SSH_PASS",
                "note": "openssh on the scratch network"}],
            "settings": ["SSH_HOST"],
            "secrets": ["SSH_USER", "SSH_PASS"],
            "test_tool_py": (
                "from forge.toolkit.testing import FakeCtx\n"
                "import tool\n"
                "def test_uptime():\n"
                "    ctx = FakeCtx(ssh={'box': {'run': {'stdout': 'up',"
                " 'exit': 0}}})\n"
                "    assert tool.run({}, ctx) == 'up'\n"),
        },
        "TF9SMB": {
            "name": "share_peek",
            "description": "List the smb share and read notes.txt.",
            "keywords": ["smb", "share", "files"],
            "endpoints": [{
                "id": "files", "proto": "smb", "host": "samba", "port": 445,
                "access": "read", "user_secret": "SMB_USER",
                "pass_secret": "SMB_PASS", "note": "samba scratch share"}],
            "settings": [], "secrets": ["SMB_USER", "SMB_PASS"],
            "test_tool_py": (
                "from forge.toolkit.testing import FakeCtx\n"
                "import tool\n"
                "def test_peek():\n"
                "    ctx = FakeCtx(smb={'files': {'list': {'entries': ["
                "{'name': 'notes.txt'}]}, 'read': {'text': 'hello'}}})\n"
                "    assert tool.run({}, ctx) == 'NOTES:hello'\n"),
        },
    }

    @classmethod
    def _plan_for(cls, user: str) -> dict:
        """Full plan dict for a request text (marker routing)."""
        for marker, spec in cls.PLAN_TF9.items():
            if marker in user:
                man = {
                    "name": spec["name"], "version": 1,
                    "description": spec["description"],
                    "keywords": spec["keywords"],
                    "parameters": spec.get("parameters", cls._PARAMS_EMPTY),
                    # manifest vocabulary: read|act (option vocabulary is
                    # read|write — do not mix the two)
                    "risk": "act" if any(
                        e.get("access") == "write" for e in
                        spec["endpoints"]) else "read",
                    "endpoints": spec["endpoints"],
                    "settings": spec["settings"],
                    "secrets": spec["secrets"],
                    "timeout_s": 20, "max_output_chars": 500,
                }
                return {"feasible": True, "manifest": man,
                        "test_tool_py": spec["test_tool_py"],
                        "implementation_notes":
                            "See test_tool_py; use the brokered ctx client."}
        return json.loads(json.dumps(cls.PLAN))

    def complete(self, system, user, schema, budget_left=None) -> CloudReply:
        if isinstance(schema, dict) and schema.get("required") \
                == self._ASSESS_REQUIRED:
            plan = self._plan_for(user)
            eps = plan["manifest"].get("endpoints", [])
            return CloudReply(
                {"verdict": "feasible",
                 "summary": "fake feasible assessment",
                 "options": [{"id": "a", "kind": "forge_tool",
                              "title": "build the tool",
                              "summary": "fake", "endpoints": eps,
                              "settings": [s if isinstance(s, str)
                                           else s.get("name", "")
                                           for s in plan["manifest"].get(
                                               "settings", [])],
                              "secrets": plan["manifest"].get("secrets", []),
                              "owner_setup": "",
                              # ASSESS option vocabulary is read|write;
                              # manifest risk is read|act — map explicitly.
                              "risk": "write" if any(
                                  e.get("access") == "write"
                                  for e in eps) else "read",
                              "est_cost_usd": 0.2}],
                 "questions": []}, cost=0.0)
        if "verdict" in json.dumps(schema):
            failed = "REVIEW_FAIL" in user
            return CloudReply(
                {"verdict": "fail" if failed else "pass",
                 "findings": ["REVIEW_FAIL marker present"] if failed else [],
                 "risk_notes": "", "host_justification": "no hosts"},
                cost=0.0)
        return CloudReply(self._plan_for(user), cost=0.0)


class FakeLocalFromEnv:
    _BODIES = {
        "mail_latest": (
            "def run(args, ctx):\n"
            "    res = ctx.imap('mail').search(folder='INBOX', limit=5)\n"
            "    msgs = res.get('messages') or []\n"
            "    if not msgs:\n"
            "        return 'SUBJ:|FROM:'\n"
            "    top = msgs[0]\n"
            "    return 'SUBJ:' + top.get('subject', '') + '|FROM:' + "
            "top.get('from', '')\n"),
        "box_uptime": (
            "def run(args, ctx):\n"
            "    res = ctx.ssh('box').run(command=str(args.get('cmd') or "
            "'uptime'))\n"
            "    return str(res.get('stdout', ''))\n"),
        "mail_send": (
            "def run(args, ctx):\n"
            "    to = str(args.get('to') or '')\n"
            "    ctx.smtp('relay').send(to=[to], subject='tf9 note',\n"
            "                           text=str(args.get('body') or 'hi')"
            ")\n"
            "    return 'SENT:' + to\n"),
        "share_peek": (
            "def run(args, ctx):\n"
            "    lst = ctx.smb('files').list(share='public', path='')\n"
            "    names = [e.get('name') for e in lst.get('entries', [])]\n"
            "    if 'notes.txt' not in names:\n"
            "        return 'NOTES:'\n"
            "    r = ctx.smb('files').read(share='public', path='notes.txt')"
            "\n"
            "    return 'NOTES:' + str(r.get('text', ''))\n"),
    }

    def implement(self, prompt: str) -> str:
        for name, body in self._BODIES.items():
            if name in prompt:
                return "REVIEW_FAIL\n" + body if "REVIEW_FAIL" in prompt \
                    else body
        body = ("def run(args, ctx):\n"
                "    return 'echo: ' + str(args.get('text', ''))\n")
        return "REVIEW_FAIL\n" + body if "REVIEW_FAIL" in prompt else body


# --------------------------------------------------------------------------
# local model (radiance): resident-model rule, docs/MODEL_AUTO.md
# --------------------------------------------------------------------------

class LocalLLM:
    def __init__(self, url: str, key: str = "", model: str = "auto", *,
                 transport=None, timeout: float = 300.0):
        self.url = url.rstrip("/")
        if not self.url.endswith("/v1"):
            self.url += "/v1"
        self.key = key
        self.model = model
        self.timeout = timeout
        self._http = transport or _http_json
        self._last_used = ""

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def ready(self) -> tuple[bool, str]:
        """(ok, detail) for /status: configured + a resident model resolves."""
        if not self.configured:
            return False, "not configured"
        try:
            return True, self.resolve()
        except Exception as exc:
            return False, type(exc).__name__

    def resolve(self) -> str:
        if self.model != "auto":
            return self.model
        headers = {"authorization": f"Bearer {self.key}"} if self.key else {}
        req = urllib.request.Request(f"{self.url}/models", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                listing = json.loads(resp.read(4 * 1024 * 1024))
        except Exception as exc:
            raise NoResidentModel(f"local llm unreachable: {type(exc).__name__}") from None
        entries = [m for m in (listing.get("data") or []) if isinstance(m, dict)]

        def chat_capable(m):
            caps = m.get("capabilities")
            return caps.get("chat", True) if isinstance(caps, dict) else True

        entries = [m for m in entries if chat_capable(m)]
        if not entries:
            raise NoResidentModel("local llm lists no chat models")
        if any("state" in m for m in entries):
            residents = [m["id"] for m in entries if m.get("state") == "resident"]
            if not residents:
                raise NoResidentModel("no resident chat model (never loading here)")
            if self._last_used in residents:  # sticky
                return self._last_used
            self._last_used = residents[0]
            return self._last_used
        ids = [m["id"] for m in entries]
        if self._last_used in ids:
            return self._last_used
        self._last_used = ids[0]
        return self._last_used

    def implement(self, prompt: str) -> str:
        model = self.resolve()
        status, body = self._http(
            f"{self.url}/chat/completions",
            {"model": model, "max_tokens": 8000, "temperature": 0.2,
             "messages": [{"role": "user", "content": prompt}]},
            {"authorization": f"Bearer {self.key}"} if self.key else {},
            self.timeout)
        if status != 200:
            raise CloudError(f"local llm error {status}")
        try:
            return body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise CloudError("local llm returned unusable content") from None
