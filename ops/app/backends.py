"""Backend supervisor: spawn each stdio MCP backend, hold a client session,
isolate failures, retry with backoff, restart only what changed.

Every backend gets an explicit, minimal environment — never the gateway's own
(enforced by tests): no RIKO_OPS_KEY leak, no stray OPNSENSE_SSH_* settings
(vespo92's SSH/CLI features stay off), no inherited HOME surprises.

Backend commands (installed at image build time, see ops/Dockerfile) can be
overridden per instance via ``backend_cmds`` so the test-suite can drive fake
stdio servers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Tool

from .config import is_configured
from .opnsense_tools import OPNSENSE_ALLOWLIST
from .ssh import write_ssh_config

logger = logging.getLogger("riko-ops.backends")

INIT_TIMEOUT = 60.0      # opnsense may spend 30 s probing the firewall first
LIST_TIMEOUT = 30.0
CALL_TIMEOUT = 60.0
PING_INTERVAL = 5.0
PING_TIMEOUT = 10.0
BACKOFF_START = 2.0
BACKOFF_MAX = 60.0

BASE_ENV = {
    "PATH": "/opt/backends/linux/bin:/opt/backends/proxmox/bin:/usr/local/bin:/usr/bin:/bin",
    "PYTHONUNBUFFERED": "1",
}

DEFAULT_CMDS = {
    "linux": ["/opt/backends/linux/bin/linux-mcp-server"],
    "proxmox": ["/opt/backends/proxmox/bin/proxmox-mcp-plus"],
    "opnsense": ["node", "/opt/opnsense-mcp/dist/index.js"],
}


def tool_read_only(tool: Tool) -> bool:
    """True when the tool carries ``annotations.readOnlyHint: true`` (wire).
    The python attribute name differs across mcp SDK versions."""
    ann = tool.annotations
    if ann is None:
        return False
    for attr in ("read_only_hint", "readOnlyHint"):
        value = getattr(ann, attr, None)
        if value is not None:
            return bool(value)
    return False


def effective_allowlist(name: str, sec: dict[str, Any],
                        tools: list[Tool]) -> set[str]:
    """Allowed = in ``allow``, OR (``allow_readonly_annotated`` AND
    ``readOnlyHint`` AND not in ``deny``). For opnsense the ``allow`` list is
    the curated static one (it annotates nothing)."""
    deny = set(sec.get("deny") or ())
    extra = set(sec.get("extra_allow") or ())
    if name == "opnsense":
        base = set(OPNSENSE_ALLOWLIST)
    elif sec.get("allow_readonly_annotated", True):
        base = {t.name for t in tools if tool_read_only(t)}
    else:
        base = set()
    return (base | extra) - deny


def allowed_tools(name: str, sec: dict[str, Any], tools: list[Tool]) -> list[Tool]:
    allow = effective_allowlist(name, sec, tools)
    return [t for t in tools if t.name in allow]


@dataclass
class BackendRuntime:
    name: str
    state: str = "off"          # off|starting|ready|error
    error: str | None = None
    tools: list[Tool] = field(default_factory=list)
    session: ClientSession | None = None
    launch_count: int = 0

    @property
    def ready(self) -> bool:
        return self.state == "ready" and self.session is not None


class BackendSupervisor:
    def __init__(self, data_dir: str,
                 config_provider: Callable[[], dict[str, Any]],
                 backend_cmds: dict[str, list[str]] | None = None,
                 *, init_timeout: float = INIT_TIMEOUT,
                 call_timeout: float = CALL_TIMEOUT,
                 extra_env: dict[str, dict[str, str]] | None = None):
        self.data_dir = data_dir
        self._config = config_provider
        self._cmds = {name: list(cmd) for name, cmd in DEFAULT_CMDS.items()}
        for name, cmd in (backend_cmds or {}).items():
            self._cmds[name] = list(cmd)
        self._extra_env = {name: dict(env) for name, env in (extra_env or {}).items()}
        self.init_timeout = init_timeout
        self.call_timeout = call_timeout
        # TOFU host-key pre-population via ssh-keyscan; disabled by tests and
        # can be turned off operationally with RIKO_OPS_SSH_KEYSCAN=0.
        self.keyscan_enabled = os.environ.get("RIKO_OPS_SSH_KEYSCAN", "1") != "0"
        self.runtimes = {name: BackendRuntime(name)
                         for name in ("linux", "proxmox", "opnsense")}
        self._tasks: dict[str, asyncio.Task] = {}
        self._wakes: dict[str, asyncio.Event] = {}
        self._stops: dict[str, asyncio.Event] = {}
        self._stopped = False
        self._proxmox_cfg_path = os.path.join(data_dir, "proxmox_config.json")

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        for name, rt in self.runtimes.items():
            self._wakes[name] = asyncio.Event()
            self._stops[name] = asyncio.Event()
            self._wakes[name].set()  # initial (re)evaluation
            self._tasks[name] = asyncio.create_task(
                self._supervise(name), name=f"riko-ops-{name}")

    async def stop(self) -> None:
        self._stopped = True
        for ev in self._stops.values():
            ev.set()
        for ev in self._wakes.values():
            ev.set()
        for task in self._tasks.values():
            task.cancel()
        for task in self._tasks.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

    def restart(self, name: str) -> None:
        """Wake the supervisor for one backend so its session is rebuilt."""
        if name in self._wakes:
            self._wakes[name].set()

    def restart_changed(self, old: dict[str, Any], new: dict[str, Any]) -> list[str]:
        """Restart only the backends whose settings actually changed."""
        changed = []
        for name in self.runtimes:
            if json.dumps(old.get(name), sort_keys=True) != json.dumps(new.get(name), sort_keys=True):
                changed.append(name)
                self.restart(name)
        return changed

    # -- queries ------------------------------------------------------------
    def status(self, name: str) -> dict[str, Any]:
        rt = self.runtimes[name]
        sec = self._config().get(name, {})
        allowed = allowed_tools(name, sec, rt.tools) if rt.tools else []
        return {
            "configured": is_configured(name, sec),
            "enabled": bool(sec.get("enabled")),
            "state": rt.state,
            "error": rt.error,
            "tools": len(rt.tools),
            "allowed": len(allowed),
        }

    async def call(self, name: str, tool: str,
                   arguments: dict[str, Any] | None,
                   timeout: float | None = None) -> Any:
        rt = self.runtimes[name]
        if not rt.ready:
            raise RuntimeError(f"backend {name} not ready ({rt.state})")
        return await asyncio.wait_for(
            rt.session.call_tool(tool, arguments or {}),
            timeout or self.call_timeout)

    # -- internals -----------------------------------------------------------
    def _env_base(self, name: str) -> dict[str, str]:
        env = dict(BASE_ENV)
        env.update(self._extra_env.get(name, {}))
        return env

    def _build_spec(self, name: str, sec: dict[str, Any]) -> StdioServerParameters | None:
        cmd = self._cmds[name]
        if shutil.which(cmd[0]) is None and not os.path.isabs(cmd[0]):
            return None
        if os.path.isabs(cmd[0]) and not os.path.exists(cmd[0]):
            return None
        if name == "linux":
            sshhome = write_ssh_config(self.data_dir, sec.get("hosts") or [])
            env = self._env_base("linux")
            env.update({
                "HOME": sshhome,
                # the server always passes known_hosts explicitly — point it
                # at ours so accept-new has somewhere to write:
                "LINUX_MCP_KNOWN_HOSTS_PATH": os.path.join(self.data_dir, "ssh", "known_hosts"),
                "LINUX_MCP_HOST_MODE": "remote-only",
                "LINUX_MCP_LOG_OUTPUT": "stderr",
            })
            return StdioServerParameters(command=cmd[0], args=cmd[1:], env=env)
        if name == "proxmox":
            allow = sorted(effective_allowlist("proxmox", sec,
                                              self.runtimes["proxmox"].tools))
            cfg = self._proxmox_config(sec)
            self._write_private_json(self._proxmox_cfg_path, cfg)
            host, port = self._split_url(sec.get("url", ""), 8006)
            env = self._env_base("proxmox")
            env.update({
                "PROXMOX_MCP_CONFIG": self._proxmox_cfg_path,
                "PROXMOX_HOST": host, "PROXMOX_PORT": str(port),
                "MCP_TRANSPORT": "stdio",
                "PROXMOX_JOBS_SQLITE_PATH": os.path.join(self.data_dir, "proxmox-jobs.sqlite3"),
            })
            if allow:
                env["MCP_TOOL_ALLOWLIST"] = ",".join(allow)
            return StdioServerParameters(command=cmd[0], args=cmd[1:], env=env)
        # opnsense — API settings only; NEVER any SSH settings.
        env = self._env_base("opnsense")
        env.update({
            "OPNSENSE_HOST": sec.get("url", ""),
            "OPNSENSE_API_KEY": sec.get("api_key", ""),
            "OPNSENSE_API_SECRET": sec.get("api_secret", ""),
            "OPNSENSE_VERIFY_SSL": "true" if sec.get("verify_tls", True) else "false",
            "OPNSENSE_READ_ONLY": "true",
        })
        return StdioServerParameters(command=cmd[0], args=cmd[1:], env=env)

    @staticmethod
    def _split_url(url: str, default_port: int) -> tuple[str, int]:
        from urllib.parse import urlparse

        u = urlparse(url)
        return u.hostname or "", u.port or default_port

    def _proxmox_config(self, sec: dict[str, Any]) -> dict[str, Any]:
        host, port = self._split_url(sec.get("url", ""), 8006)
        token_id = sec.get("token_id", "")
        user, _, token_name = token_id.partition("!")
        verify = bool(sec.get("verify_tls", True))
        return {
            "proxmox": {"host": host, "port": port, "timeout": 30,
                        "verify_ssl": verify, "service": "PVE"},
            "auth": {"user": user, "token_name": token_name,
                     "token_value": sec.get("token_secret", "")},
            "logging": {"level": "INFO"},
            "mcp": {"transport": "STDIO"},
            # verify_ssl=false is only accepted by the backend with dev_mode
            # set; that flag does nothing else (verified in 0.7.2 source).
            "security": {"dev_mode": not verify},
            "command_policy": {
                "mode": "deny_all",
                "high_risk_mode": "enforce",
                "allow_patterns": [],
            },
        }

    @staticmethod
    def _write_private_json(path: str, payload: dict[str, Any]) -> None:
        import tempfile

        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".bkp-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    async def _supervise(self, name: str) -> None:
        rt = self.runtimes[name]
        wake, stop = self._wakes[name], self._stops[name]
        backoff = BACKOFF_START
        while not self._stopped and not stop.is_set():
            await wake.wait()
            if self._stopped or stop.is_set():
                break
            wake.clear()
            sec = self._config().get(name, {})
            if not sec.get("enabled") or not is_configured(name, sec):
                rt.state, rt.error, rt.session, rt.tools = "off", None, None, []
                continue
            rt.state, rt.error = "starting", None
            try:
                await self._session_life(name, sec)
                backoff = BACKOFF_START  # clean restart-requested exit
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 — isolate per backend
                rt.state = "error"
                rt.error = _short_error(exc)
                logger.warning("backend %s: %s", name, rt.error)
            finally:
                rt.session = None
            if self._stopped or stop.is_set():
                break
            if wake.is_set():
                continue  # explicit restart requested — no backoff
            await self._sleep(backoff, wake, stop)
            if not wake.is_set() and not stop.is_set():
                wake.set()  # backoff elapsed → retry now
            backoff = min(backoff * 2, BACKOFF_MAX)
        rt.state = rt.state if rt.state == "error" else "off"
        rt.session = None

    async def _sleep(self, seconds: float, wake: asyncio.Event,
                     stop: asyncio.Event) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(wake.wait(), stop.wait(), return_exceptions=True),
                seconds)

    async def _prefetch_host_keys(self, hosts: list[dict[str, Any]]) -> None:
        """TOFU pre-population of known_hosts (docs/HOMELAB.md Part A).

        The asyncssh fork linux-mcp-server pins has no StrictHostKeyChecking
        'accept-new' support: an unknown host key is a hard failure. So before
        (re)starting the linux backend we run ssh-keyscan for every configured
        alias whose host key is not yet pinned, and append the results to
        /data/ssh/known_hosts (0600, audit-visible, admin-editable). First
        contact is trust-on-first-use; later changes to a pinned key make the
        connection fail loudly instead of silently re-trusting.
        """
        path = os.path.join(self.data_dir, "ssh", "known_hosts")
        try:
            with open(path, encoding="utf-8") as fh:
                existing = fh.read()
        except OSError:
            existing = ""
        keyscan = shutil.which("ssh-keyscan") if self.keyscan_enabled else None
        if not keyscan:
            return
        for ent in hosts:
            host = str(ent.get("host") or ent.get("alias") or "").strip()
            if not host:
                continue
            port = int(ent.get("port") or 22)
            token = f"[{host}]:{port}" if port != 22 else host
            if self._known_hosts_has(existing, token):
                continue
            try:
                proc = await asyncio.to_thread(
                    subprocess.run,
                    [keyscan, "-p", str(port), "-T", "5", host],
                    capture_output=True, text=True, timeout=20,
                )
            except (OSError, subprocess.TimeoutExpired):
                logger.warning("ssh-keyscan failed for %s (host stays unpinned)", host)
                continue
            lines = [ln for ln in proc.stdout.splitlines() if ln and not ln.startswith("#")]
            if not lines:
                logger.warning("ssh-keyscan returned no keys for %s:%s", host, port)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            existing += "\n".join(lines) + "\n"
            logger.info("pinned host key(s) for %s via ssh-keyscan (TOFU)", token)

    @staticmethod
    def _known_hosts_has(text: str, token: str) -> bool:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("@"):  # @cert-authority / @revoked marker
                parts = line.split()
                hosts_field = parts[1] if len(parts) > 1 else ""
            else:
                parts = line.split(None, 1)
                hosts_field = parts[0] if parts else ""
            if token in [p.strip() for p in hosts_field.split(",")]:
                return True
        return False

    async def _session_life(self, name: str, sec: dict[str, Any]) -> None:
        rt = self.runtimes[name]
        spec = self._build_spec(name, sec)
        if spec is None:
            raise RuntimeError(f"backend command not found: {self._cmds[name][0]}")
        if name == "linux":
            await self._prefetch_host_keys(sec.get("hosts") or [])
        rt.launch_count += 1
        async with stdio_client(spec) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), self.init_timeout)
                listed = await asyncio.wait_for(session.list_tools(), LIST_TIMEOUT)
                rt.tools = list(listed.tools)
                rt.session = session
                rt.state, rt.error = "ready", None
                logger.info("backend %s ready (%d tools)", name, len(rt.tools))
                wake = self._wakes[name]
                stop = self._stops[name]
                while not wake.is_set() and not stop.is_set():
                    await asyncio.sleep(PING_INTERVAL)
                    try:
                        await asyncio.wait_for(session.send_ping(), PING_TIMEOUT)
                    except Exception as exc:  # dead or wedged child
                        raise RuntimeError(
                            f"backend process exited or hung ({type(exc).__name__})") from exc


_SECRETISH = re.compile(r"(://[^/]*?)([^/@:]+)@")  # strip basic-auth creds in URLs


def _short_error(exc: BaseException) -> str:
    msg = str(exc) or type(exc).__name__
    msg = " ".join(msg.split())[:200]
    msg = _SECRETISH.sub(r"\1***@", msg)
    return f"{type(exc).__name__}: {msg}"
