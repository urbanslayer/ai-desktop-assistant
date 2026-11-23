"""riko-ops ASGI app: bearer-authed admin API + streamable-HTTP MCP endpoints.

Run with:  python -m ops.app   (or uvicorn "ops.app.main:app")

Refuses to start without RIKO_OPS_KEY. Everything except ``GET /health``
requires ``Authorization: Bearer $RIKO_OPS_KEY`` (constant-time compare).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from typing import Any, Callable

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import __version__
from .backends import BackendSupervisor
from .config import BACKENDS, ConfigError, ConfigStore, deep_merge, is_configured, mask, validate
from .gateway import BackendGateway, tool_result_failed
from .ssh import ensure_keypair, private_key_mode

logger = logging.getLogger("riko-ops")

DEFAULT_PORT = 8004
LINUX_TEST_TOOL = "get_system_information"
TEST_WAIT_S = 75.0  # the opnsense child can spend ~30 s probing before serving


class OpsService:
    """Owns the config store, the ssh keypair, the supervisor and the three
    MCP gateway endpoints; exposes them as one ASGI app."""

    def __init__(self, key: str, data_dir: str,
                 backend_cmds: dict[str, list[str]] | None = None,
                 *, init_timeout: float = 60.0, call_timeout: float = 60.0,
                 extra_env: dict[str, dict[str, str]] | None = None):
        if not key:
            raise RuntimeError("RIKO_OPS_KEY is not set — refusing to start")
        self.key = key
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.store = ConfigStore(data_dir)
        self._cfg = self.store.load()
        self.ssh_public_key, self.ssh_fingerprint = ensure_keypair(data_dir)
        self.supervisor = BackendSupervisor(
            data_dir, lambda: self._cfg, backend_cmds,
            init_timeout=init_timeout, call_timeout=call_timeout,
            extra_env=extra_env)
        self.gateways = {name: BackendGateway(name, self.supervisor,
                                              lambda: self._cfg)
                         for name in BACKENDS}
        self.asgi_app = self._build_admin_app()
        self._lifespan_cm: Any = None

    # -- ASGI root -----------------------------------------------------------
    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        if not self._authorized(scope):
            await JSONResponse({"error": "unauthorized"},
                               status_code=401)(scope, receive, send)
            return
        if path.startswith("/mcp/"):
            name = path[len("/mcp/"):].strip("/").split("/")[0]
            gw = self.gateways.get(name)
            if gw is None:
                await JSONResponse({"error": f"unknown backend {name!r}"},
                                   status_code=404)(scope, receive, send)
                return
            await gw.manager.handle_request(scope, receive, send)
            return
        await self.asgi_app(scope, receive, send)

    def _authorized(self, scope) -> bool:
        # the only unauthenticated route
        if scope.get("path") == "/health" and scope.get("method") == "GET":
            return True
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
        self.supervisor.start()
        cms = [gw.manager.run() for gw in self.gateways.values()]
        entered = []
        try:
            for cm in cms:
                entered.append(await cm.__aenter__())
            yield
        finally:
            for cm, rv in reversed(list(zip(cms, entered))):
                with contextlib.suppress(Exception):
                    await cm.__aexit__(None, None, None)
            await self.supervisor.stop()

    async def _lifespan(self, scope, receive, send):
        startup_failed = False
        async with self._main_lifespan():
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
                else:
                    return
        return

    # -- admin API -----------------------------------------------------------
    def _build_admin_app(self) -> Starlette:
        return Starlette(routes=[
            Route("/health", self.h_health, methods=["GET"]),
            Route("/admin/status", self.h_status, methods=["GET"]),
            Route("/admin/config", self.h_config_get, methods=["GET"]),
            Route("/admin/config", self.h_config_put, methods=["PUT"]),
            Route("/admin/ssh-key", self.h_ssh_key, methods=["GET"]),
            Route("/admin/test/{name}", self.h_test, methods=["POST"]),
        ])

    async def h_health(self, request):
        return JSONResponse({"ok": True, "version": __version__})

    async def h_status(self, request):
        return JSONResponse({"backends": {
            name: self.supervisor.status(name) for name in BACKENDS}})

    async def h_config_get(self, request):
        return JSONResponse(mask(self._cfg))

    async def h_config_put(self, request):
        try:
            patch = await request.json()
        except json.JSONDecodeError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(patch, dict):
            return JSONResponse({"error": "body must be a JSON object"},
                                status_code=400)
        try:
            validate(patch)
            merged = deep_merge(self._cfg, patch)
            validate(merged)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        old = self._cfg
        self._cfg = merged
        self.store.save(merged)
        restarted = self.supervisor.restart_changed(old, merged)
        return JSONResponse({"config": mask(merged), "restarted": restarted})

    async def h_ssh_key(self, request):
        return JSONResponse({"public_key": self.ssh_public_key,
                             "fingerprint": self.ssh_fingerprint})

    async def h_test(self, request):
        name = request.path_params.get("name", "")
        if name not in BACKENDS:
            return JSONResponse({"error": f"unknown backend {name!r}"},
                                status_code=404)
        body: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            body = await request.json()
        if not isinstance(body, dict):
            body = {}
        self.supervisor.restart(name)
        state, error = await self._wait_state(name)
        out: dict[str, Any] = {"state": state,
                               "tools": self.supervisor.status(name)["allowed"],
                               "error": error}
        if name == "linux" and body.get("host"):
            alias = body["host"]
            ok = False
            if state == "ready":
                try:
                    result = await self.supervisor.call(
                        name, LINUX_TEST_TOOL, {"host": alias}, timeout=45)
                    ok = not tool_result_failed(result)
                    if not ok:
                        error = "test call failed"
                except Exception:
                    error = "test call failed"
            else:
                error = error or f"backend not ready ({state})"
            out["ok"] = ok
            out["error"] = error
        return JSONResponse(out)

    async def _wait_state(self, name: str) -> tuple[str, str | None]:
        rt = self.supervisor.runtimes[name]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TEST_WAIT_S
        while loop.time() < deadline:
            if rt.state in ("ready", "error", "off"):
                return rt.state, rt.error
            await asyncio.sleep(0.2)
        return rt.state, rt.error or "timed out waiting for backend"


def create_app(*, key: str | None = None, data_dir: str | None = None,
               backend_cmds: dict[str, list[str]] | None = None,
               init_timeout: float = 60.0,
               call_timeout: float = 60.0,
               extra_env: dict[str, dict[str, str]] | None = None) -> OpsService:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)sZ %(levelname)s %(name)s %(message)s")
    key = key if key is not None else os.environ.get("RIKO_OPS_KEY", "")
    data_dir = data_dir or os.environ.get("RIKO_OPS_DATA", "/data")
    return OpsService(key, data_dir, backend_cmds,
                      init_timeout=init_timeout, call_timeout=call_timeout,
                      extra_env=extra_env)


def main() -> None:
    service = create_app()
    port = int(os.environ.get("RIKO_OPS_PORT", DEFAULT_PORT))
    uvicorn.run(service, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
