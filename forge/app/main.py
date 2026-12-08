"""riko-forge API app: bearer-authed admin API, egress proxy, build queue, /mcp.

Run with: python -m forge.app   (or uvicorn "forge.app.main:app")
Refuses to start without RIKO_FORGE_KEY. Everything except GET /health and
POST /egress/<token> (per-call sandbox token) requires
Authorization: Bearer <key>, constant-time compared.

Env (see forge/.env.example):
  RIKO_FORGE_KEY           required bearer key
  RIKO_FORGE_PORT          default 8006
  RIKO_FORGE_DATA          default /data
  RIKO_FORGE_RUNNER_URL    default http://forge-runner:8100
  RIKO_FORGE_EGRESS_URL    URL the runner uses to reach THIS api's proxy
                           (default http://127.0.0.1:8006)
  RIKO_FORGE_LOCAL_LLM_URL / _KEY / _MODEL   radiance ("auto" = resident only)
  RIKO_FORGE_FAKE_BACKENDS test-only scripted cloud+local (container check)
  RIKO_FORGE_ALLOW_FAKE    the ONLY thing that lets FAKE_BACKENDS (and
                           skip_lint / loopback egress fakes) be honoured
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import time
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import __version__
from .cloud import (ClaudeCodeBackend, CloudError, FakeCloudFromEnv,
                    FakeLocalFromEnv, OpenAIBackend)
from .config import mask_config
from .egress import EgressProxy
from .lint import LintError, lint_source
from .mcp_ep import ForgeMcp
from .pipeline import Pipeline
from .runner_client import RunnerClient
from .spec import ID_RE, SpecError, validate_manifest, validate_proposal
from .store import Store, now_iso

logger = logging.getLogger("riko-forge")

DEFAULT_PORT = 8006
ACTIVE_STATES = ("approved", "planning", "implementing", "testing", "reviewing")
ID_PATH = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ForgeService:
    def __init__(self, key: str, data_dir: str, *, cloud=None, local=None,
                 runner=None, allow_fake: bool | None = None):
        if not key:
            raise RuntimeError("RIKO_FORGE_KEY is not set — refusing to start")
        self.key = key
        self.data_dir = data_dir
        self.store = Store(data_dir)
        self.allow_fake = (self.store.kv_get("allow_fake") == "1"
                           if allow_fake is None else allow_fake) \
            or os.environ.get("RIKO_FORGE_ALLOW_FAKE", "") == "1"
        self._fake_backends = (os.environ.get("RIKO_FORGE_FAKE_BACKENDS", "") == "1"
                               and self.allow_fake)
        self.egress = EgressProxy(allow_loopback=self.allow_fake)
        self.runner = runner or RunnerClient(
            os.environ.get("RIKO_FORGE_RUNNER_URL", "http://forge-runner:8100"))
        self._cloud_override = cloud
        self._local = local if local is not None else (
            FakeLocalFromEnv() if self._fake_backends else None)
        self._local_ready_cache: tuple[float, tuple[bool, str]] = (0.0, (False, ""))
        self.pipeline = Pipeline(self.store, self.config, self._make_cloud,
                                 self._local_llm(), self.runner,
                                 on_change=self._notify_change)
        self.mcp = ForgeMcp(self)
        self.admin = self._build_admin()
        self._proxy_base = os.environ.get(
            "RIKO_FORGE_EGRESS_URL", f"http://127.0.0.1:{DEFAULT_PORT}").rstrip("/")
        self._watchers: list[asyncio.Queue] = []

    # -- wiring ----------------------------------------------------------------
    def config(self) -> dict:
        return self.store.config()

    def _make_cloud(self):
        if self._cloud_override is not None:
            return self._cloud_override() if callable(self._cloud_override) \
                else self._cloud_override
        if self._fake_backends:
            return FakeCloudFromEnv()
        cfg = self.config()
        if cfg["backend"] == "openai":
            oc = cfg["openai"]
            return OpenAIBackend(oc["base_url"], oc["key"], oc["model"],
                                 price_in=oc["price_in"], price_out=oc["price_out"])
        return ClaudeCodeBackend(cfg["claude_code"]["token"],
                                 cfg["claude_code"]["model"] or "sonnet")

    def _local_llm(self):
        if self._local is not None:
            return self._local
        from .cloud import LocalLLM
        url = os.environ.get("RIKO_FORGE_LOCAL_LLM_URL", "")
        if not url:
            return _DisabledLocal()
        return LocalLLM(url, os.environ.get("RIKO_FORGE_LOCAL_LLM_KEY", ""),
                        os.environ.get("RIKO_FORGE_LOCAL_LLM_MODEL", "auto"))

    def _notify_change(self):
        for q in list(self._watchers):
            with contextlib.suppress(Exception):
                q.put_nowait(None)

    # -- ASGI root -----------------------------------------------------------
    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        if not (path == "/health" or path.startswith("/egress/")):
            if not self._authorized(scope):
                await JSONResponse({"error": "unauthorized"},
                                   status_code=401)(scope, receive, send)
                return
        if path == "/mcp" or path.startswith("/mcp/"):
            await self.mcp.manager.handle_request(scope, receive, send)
            return
        await self.admin(scope, receive, send)

    def _authorized(self, scope) -> bool:
        header = ""
        for raw_key, raw_value in scope.get("headers", []):
            if raw_key == b"authorization":
                header = raw_value.decode("latin-1")
                break
        prefix = "Bearer "
        if not header.startswith(prefix):
            return False
        return hmac.compare_digest(header[len(prefix):].strip(), self.key)

    @contextlib.asynccontextmanager
    async def _main_lifespan(self):
        self.pipeline.start()
        cm = self.mcp.manager.run()
        await cm.__aenter__()
        try:
            yield
        finally:
            self.pipeline.stop()
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)

    async def _lifespan(self, scope, receive, send):
        message = await receive()
        if message["type"] != "lifespan.startup":
            return
        cm = self._main_lifespan()
        try:
            await cm.__aenter__()
            await send({"type": "lifespan.startup.complete"})
        except Exception:
            await send({"type": "lifespan.startup.failed"})
            return
        message = await receive()
        if message["type"] == "lifespan.shutdown":
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)
            await send({"type": "lifespan.shutdown.complete"})

    # -- admin API -----------------------------------------------------------
    def _build_admin(self) -> Starlette:
        R = Route
        return Starlette(routes=[
            R("/health", self.h_health, methods=["GET"]),
            R("/status", self.h_status, methods=["GET"]),
            R("/config", self.h_config_get, methods=["GET"]),
            R("/config", self.h_config_put, methods=["PUT"]),
            R("/config/test", self.h_config_test, methods=["POST"]),
            R("/proposals", self.h_proposals_post, methods=["POST"]),
            R("/proposals", self.h_proposals_get, methods=["GET"]),
            R("/proposals/{pid}", self.h_proposal_get, methods=["GET"]),
            R("/proposals/{pid}/approve", self.h_approve, methods=["POST"]),
            R("/proposals/{pid}/reject", self.h_reject, methods=["POST"]),
            R("/builds/{bid}", self.h_build_get, methods=["GET"]),
            R("/builds/{bid}/log", self.h_build_log, methods=["GET"]),
            R("/builds/{bid}/files", self.h_build_files, methods=["GET"]),
            R("/builds/{bid}/deploy", self.h_deploy, methods=["POST"]),
            R("/builds/{bid}/cancel", self.h_cancel, methods=["POST"]),
            R("/builds/{bid}/secrets", self.h_build_secrets, methods=["PUT"]),
            R("/tools", self.h_tools_get, methods=["GET"]),
            R("/tools/{name}", self.h_tool_put, methods=["PUT"]),
            R("/tools/{name}", self.h_tool_delete, methods=["DELETE"]),
            R("/egress/{token}", self.h_egress, methods=["POST"]),
        ])

    async def h_health(self, request):
        return JSONResponse({"ok": True, "version": __version__})

    def _local_ready(self) -> tuple[bool, str]:
        now = time.time()
        ts, val = self._local_ready_cache
        if now - ts < 5:
            return val
        llm = self._local_llm()
        if hasattr(llm, "ready"):
            val = llm.ready()
        else:
            val = (False, "fake/off")
        self._local_ready_cache = (now, val)
        return val

    async def h_status(self, request):
        cfg = self.config()
        ready = (bool(cfg["claude_code"]["token"]) if cfg["backend"] == "claude-code"
                 else bool(cfg["openai"]["base_url"] and cfg["openai"]["model"]))
        if self._fake_backends:
            ready = True
        return JSONResponse({
            "backend": cfg["backend"],
            "backend_ready": ready,
            "local_llm_ready": self._local_ready()[0],
            "tools_version": self.store.tools_version(),
            "live_tools": len(self.store.list_tools()),
            "open_proposals": self.store.open_proposal_count(),
            "builds_today": self.store.builds_today(),
            "spend_month_usd": round(self.store.spend_month_usd(), 4),
            "caps": cfg["caps"],
            "queue": {"running": len([b for b in self.store.queued_builds()]),
                      "waiting": self.pipeline.queue_size()},
        })

    async def h_config_get(self, request):
        return JSONResponse(mask_config(self.config()))

    async def h_config_put(self, request):
        patch, err = await self._json(request)
        if err:
            return err
        try:
            cfg = self.store.patch_config(patch)
        except Exception as exc:
            return JSONResponse({"error": str(exc)[:300]}, status_code=400)
        return JSONResponse({"config": mask_config(cfg)})

    async def h_config_test(self, request):
        cfg = self.config()
        backend = self._make_cloud()
        schema = {"type": "object", "required": ["ok"],
                  "properties": {"ok": {"type": "boolean"}}}
        t0 = time.monotonic()
        try:
            reply = await asyncio.to_thread(
                backend.complete, "Reply with exactly {\"ok\": true} and nothing else.",
                "config test", schema, None)
            ok = bool(getattr(reply, "data", {}).get("ok"))
            error = "" if ok else "unexpected reply"
        except Exception as exc:
            ok, error = False, str(exc)[:200]
            if getattr(backend, "token", ""):
                error = error.replace(backend.token, "***")
        return JSONResponse({"ok": ok,
                             "latency_ms": int((time.monotonic() - t0) * 1000),
                             "error": error})

    # -- proposals ------------------------------------------------------------
    async def h_proposals_post(self, request):
        body, err = await self._json(request)
        if err:
            return err
        try:
            data = validate_proposal(body)
        except SpecError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        caps = self.config()["caps"]
        if self.store.open_proposal_count() >= int(caps["open_proposals"]):
            return JSONResponse({"error": f"at most {caps['open_proposals']} open "
                                          "proposals right now"}, status_code=429)
        if self._tool_slot_count() >= int(caps["max_tools"]):
            return JSONResponse({"error": f"at most {caps['max_tools']} self-made "
                                          "tools"}, status_code=429)
        pid = self.store.create_proposal(data)
        return JSONResponse({"id": pid, "state": "proposed"}, status_code=201)

    def _tool_slot_count(self) -> int:
        """live tools + builds that would produce a new tool."""
        n = self.store.tool_count()
        for bid in self.store.queued_builds() + [
                b["id"] for b in self._builds_in_state(("awaiting_owner",))]:
            b = self.store.get_build(bid)
            if b and b["data"].get("manifest"):
                m = b["data"]["manifest"]["name"]
                t = self.store.get_tool(m)
                if not t or t["retired"]:
                    n += 1
        return n

    def _builds_in_state(self, states):
        rows = []
        with self.store._lock:
            q = ("SELECT id FROM builds WHERE state IN ("
                 + ",".join("?" * len(states)) + ")")
            rows = [dict(r) for r in self.store.db.execute(q, states).fetchall()]
        return rows

    async def h_proposals_get(self, request):
        state = request.query_params.get("state") or None
        return JSONResponse({"proposals": self.store.list_proposals(state)})

    async def h_proposal_get(self, request):
        pid = request.path_params.get("pid", "")
        if not ID_PATH.fullmatch(pid):
            return JSONResponse({"error": "bad id"}, status_code=400)
        p = self.store.get_proposal(pid)
        return JSONResponse(p) if p else JSONResponse({"error": "no such proposal"},
                                                      status_code=404)

    async def h_approve(self, request):
        pid = request.path_params.get("pid", "")
        if not ID_PATH.fullmatch(pid):
            return JSONResponse({"error": "bad id"}, status_code=400)
        p = self.store.get_proposal(pid)
        if not p or p["state"] != "proposed":
            return JSONResponse({"error": "not a proposed proposal"}, status_code=409)
        body, err = await self._json(request)
        if err:
            return err
        need = p["body"]["need"]
        if isinstance(body.get("need"), str) and 0 < len(body["need"].strip()) <= 400:
            need = body["need"].strip()
        caps = self.config()["caps"]
        if self.store.spend_month_usd() >= float(caps["month_usd"]):
            return JSONResponse(
                {"error": f"monthly spend cap reached "
                          f"(${self.store.spend_month_usd():.2f})"},
                status_code=429)
        if self.store.unknown_calls_month() >= int(caps["max_calls_unknown_price"]):
            return JSONResponse({"error": "monthly cloud-call cap reached "
                                          "(prices unknown)"}, status_code=429)
        data = dict(p["body"])
        data["need"] = need
        bid = self.store.create_build(pid, data)
        self.store.set_proposal(pid, state="approved", build_id=bid)
        self.pipeline.enqueue(bid)
        return JSONResponse({"id": pid, "state": "approved", "build_id": bid},
                            status_code=200)

    async def h_reject(self, request):
        pid = request.path_params.get("pid", "")
        if not ID_PATH.fullmatch(pid):
            return JSONResponse({"error": "bad id"}, status_code=400)
        p = self.store.get_proposal(pid)
        if not p or p["state"] != "proposed":
            return JSONResponse({"error": "not a proposed proposal"}, status_code=409)
        self.store.set_proposal(pid, state="rejected")
        return JSONResponse({"id": pid, "state": "rejected"})

    # -- builds ---------------------------------------------------------------
    async def h_build_get(self, request):
        bid = self._bid(request)
        if isinstance(bid, JSONResponse):
            return bid
        b = self.store.get_build(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        d = b["data"]
        return JSONResponse({
            "id": bid, "proposal_id": b["proposal_id"], "state": b["state"],
            "manifest": d.get("manifest"), "tests_ok": d.get("tests_ok"),
            "test_output": d.get("test_output"), "review": d.get("review"),
            "review_rounds": d.get("review_rounds", 0),
            "cost_usd": d.get("cost_usd", 0.0),
            "notional_usd": d.get("notional_usd", 0.0),
            "cost_unknown": bool(d.get("cost_unknown")),
            "error": d.get("error"), "created": b["created"],
            "updated": b["updated"]})

    def _bid(self, request):
        bid = request.path_params.get("bid", "")
        if not ID_PATH.fullmatch(bid):
            return JSONResponse({"error": "bad id"}, status_code=400)
        return bid

    async def h_build_log(self, request):
        bid = self._bid(request)
        if isinstance(bid, JSONResponse):
            return bid
        return JSONResponse({"build_id": bid, "log": self.store.build_log(bid)})

    async def h_build_files(self, request):
        bid = self._bid(request)
        if isinstance(bid, JSONResponse):
            return bid
        b = self.store.get_build(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        d = b["data"]
        return JSONResponse({"manifest": d.get("manifest"),
                             "tool_py": d.get("tool_py_final") or d.get("tool_py"),
                             "test_tool_py": d.get("test_tool_py")})

    async def h_deploy(self, request):
        bid = self._bid(request)
        if isinstance(bid, JSONResponse):
            return bid
        b = self.store.get_build(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        if b["state"] != "awaiting_owner":
            return JSONResponse({"error": f"build is {b['state']}, not awaiting_owner"},
                                status_code=409)
        d = b["data"]
        manifest = d.get("manifest")
        if not manifest:
            return JSONResponse({"error": "build has no manifest"}, status_code=409)
        try:
            manifest = validate_manifest(manifest)
        except SpecError as exc:
            return JSONResponse({"error": f"manifest invalid: {exc}"},
                                status_code=409)
        tool_py = str(d.get("tool_py_final") or "")
        test_py = str(d.get("test_tool_py") or "")
        # secrets gate first (cheap, clearer 409)
        missing = [s for s in manifest["secrets"]
                   if not self.store.tool_secrets(manifest["name"]).get(s)]
        if missing:
            return JSONResponse({"error": "secrets not set",
                                 "missing": missing}, status_code=409)
        # re-run lint + the frozen tests on the stored files
        try:
            lint_source(tool_py)
        except LintError as exc:
            return JSONResponse({"error": f"lint failed on deploy: {exc}"},
                                status_code=409)
        res = await asyncio.to_thread(self.runner.run_tests, tool_py, test_py)
        if not res.get("ok"):
            return JSONResponse({"error": "tests are not green on deploy",
                                 "output": str(res.get("output") or "")[:4000]},
                                status_code=409)
        name = manifest["name"]
        prev = self.store.get_tool(name)
        version = (int(prev["version"]) + 1) if prev else int(manifest["version"] or 1)
        manifest["version"] = version
        vdir = os.path.join(self.store.tools_dir, name, f"v{version}")
        os.makedirs(vdir, exist_ok=True)
        files = {"manifest.json": json.dumps(manifest, indent=1),
                 "tool.py": tool_py, "test_tool.py": test_py}
        for fname, content in files.items():
            with open(os.path.join(vdir, fname), "w") as f:
                f.write(content)
        self.store.upsert_tool(manifest)
        self.store.update_build(bid, state="live", deployed_at=now_iso())
        self.store.set_proposal(b["proposal_id"], state="live")
        self._notify_change()
        return JSONResponse({"ok": True, "name": name, "version": version,
                             "tools_version": self.store.tools_version()})

    async def h_build_secrets(self, request):
        """Owner sets the tool's required secrets before the first deploy
        (the tool row may not exist yet — deploy gates on these being set)."""
        bid = self._bid(request)
        if isinstance(bid, JSONResponse):
            return bid
        b = self.store.get_build(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        manifest = b["data"].get("manifest") or {}
        allowed = set(manifest.get("secrets") or [])
        body, err = await self._json(request)
        if err:
            return err
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"},
                                status_code=400)
        for k, v in body.items():
            if k not in allowed:
                return JSONResponse({"error": f"manifest declares no secret {k!r}"},
                                    status_code=400)
            if v is None:
                self.store.set_tool_secret(manifest["name"], k, None)
            elif isinstance(v, str) and v.strip():
                self.store.set_tool_secret(manifest["name"], k, v.strip())
        return JSONResponse({"ok": True})

    async def h_cancel(self, request):
        bid = self._bid(request)
        if isinstance(bid, JSONResponse):
            return bid
        b = self.store.get_build(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        if b["state"] not in ACTIVE_STATES:
            return JSONResponse({"error": f"build is {b['state']}, not cancellable"},
                                status_code=409)
        if b["state"] == "approved" and self.pipeline.queue_size() > 0:
            self.store.update_build(bid, state="cancelled", cancel_requested=True)
            self.store.build_log_append(bid, "cancelled before start")
        else:
            self.store.update_build(bid, cancel_requested=True)
        return JSONResponse({"ok": True, "cancel_requested": True})

    # -- tools ------------------------------------------------------------
    async def h_tools_get(self, request):
        out = []
        for t in self.store.list_tools(live_only=False):
            if t["retired"]:
                continue
            manifest = t["manifest"]
            out.append({
                "manifest": manifest, "version": t["version"],
                "enabled": bool(t["enabled"]), "calls": t["calls"],
                "last_error": t["last_error"],
                "secrets": {s: {"set": bool(v)} for s, v in
                            ((lambda d: [(k, d.get(k)) for k in manifest["secrets"]])(
                                self.store.tool_secrets(t["name"])))},
            })
        return JSONResponse({"tools": out, "tools_version": self.store.tools_version()})

    async def h_tool_put(self, request):
        name = request.path_params.get("name", "")
        t = self.store.get_tool(name) if ID_PATH.fullmatch(name) else None
        if not t or t["retired"]:
            return JSONResponse({"error": "no such tool"}, status_code=404)
        body, err = await self._json(request)
        if err:
            return err
        if "enabled" in body:
            self.store.set_tool(name, enabled=bool(body["enabled"]))
        secrets = body.get("secrets")
        if secrets is not None:
            if not isinstance(secrets, dict):
                return JSONResponse({"error": "secrets must be an object"},
                                    status_code=400)
            allowed = set(t["manifest"]["secrets"])
            for k, v in secrets.items():
                if k not in allowed:
                    return JSONResponse({"error": f"tool {name} declares no "
                                                  f"secret {k!r}"}, status_code=400)
                if v is None:
                    self.store.set_tool_secret(name, k, None)
                elif isinstance(v, str) and v.strip():
                    self.store.set_tool_secret(name, k, v.strip())
        return JSONResponse({"ok": True, "enabled": bool(
            self.store.get_tool(name)["enabled"])})

    async def h_tool_delete(self, request):
        name = request.path_params.get("name", "")
        t = self.store.get_tool(name) if ID_PATH.fullmatch(name) else None
        if not t or t["retired"]:
            return JSONResponse({"error": "no such tool"}, status_code=404)
        self.store.set_tool(name, retired=True)   # kept on disk, off MCP
        self._notify_change()
        return JSONResponse({"ok": True, "retired": True})

    # -- egress proxy -------------------------------------------------------
    async def h_egress(self, request):
        body, err = await self._json(request, limit=256 * 1024)
        if err:
            return err
        token = request.path_params.get("token", "")
        result = await asyncio.to_thread(self.egress.handle, token, body)
        if result.get("error"):
            return JSONResponse({"error": result["error"]}, status_code=403
                                if "refused" in result["error"]
                                or "token" in result["error"] else 502)
        return JSONResponse(result)

    # -- tool call (MCP + future) -------------------------------------------
    async def call_tool(self, name: str, args: dict) -> dict:
        t = self.store.get_tool(name)
        if not t or t["retired"] or not t["enabled"]:
            return {"ok": False, "error": f"tool {name!r} is not live/enabled"}
        manifest = t["manifest"]
        vdir = os.path.join(self.store.tools_dir, name, f"v{t['version']}")
        try:
            with open(os.path.join(vdir, "tool.py")) as f:
                tool_py = f.read()
        except OSError:
            return {"ok": False, "error": "tool files missing on disk"}
        token = self.egress.mint(name, manifest["hosts"],
                                 ttl_s=manifest["timeout_s"] + 60)
        try:
            res = await asyncio.to_thread(
                self.runner.call, tool_py=tool_py, args=args,
                secrets=self.store.tool_secrets(name),
                proxy_url=self._proxy_base, proxy_token=token,
                timeout_s=manifest["timeout_s"],
                max_output_chars=manifest["max_output_chars"])
        except Exception as exc:
            self.store.note_call(name, False, str(exc))
            return {"ok": False, "error": "runner unreachable"}
        finally:
            self.egress.revoke(token)
        if res.get("ok"):
            self.store.note_call(name, True)
            return {"ok": True, "result": res.get("result"),
                    "truncated": bool(res.get("truncated"))}
        self.store.note_call(name, False, str(res.get("error") or ""))
        return {"ok": False, "error": str(res.get("error") or "call failed")}

    # -- misc ------------------------------------------------------------
    async def _json(self, request, limit: int = 256 * 1024):
        try:
            raw = await request.body()
        except Exception:
            return None, JSONResponse({"error": "unreadable body"}, status_code=400)
        if len(raw) > limit:
            return None, JSONResponse({"error": "body too large"}, status_code=413)
        if not raw:
            return {}, None
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return None, JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(body, dict):
            return None, JSONResponse({"error": "body must be a JSON object"},
                                      status_code=400)
        return body, None


class _DisabledLocal:
    def implement(self, prompt: str) -> str:
        raise CloudError("RIKO_FORGE_LOCAL_LLM_URL is not configured")

    def ready(self):
        return False, "not configured"


def create_app(*, key: str | None = None, data_dir: str | None = None,
               cloud=None, local=None, runner=None,
               allow_fake: bool | None = None) -> ForgeService:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)sZ %(levelname)s %(name)s %(message)s")
    key = key if key is not None else os.environ.get("RIKO_FORGE_KEY", "")
    data_dir = data_dir or os.environ.get("RIKO_FORGE_DATA", "/data")
    return ForgeService(key, data_dir, cloud=cloud, local=local, runner=runner,
                        allow_fake=allow_fake)


def main() -> None:
    service = create_app()
    port = int(os.environ.get("RIKO_FORGE_PORT", DEFAULT_PORT))
    uvicorn.run(service, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
