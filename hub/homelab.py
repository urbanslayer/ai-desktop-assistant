"""Homelab gateway client (docs/HOMELAB.md Part B).

The hub's only window onto the riko-ops service on eve (ops/ in this repo,
docs/HOMELAB.md Part A): a read-only admin API (status / masked config /
SSH public key / backend tests) plus one streamable-HTTP MCP endpoint per
backend at /mcp/<name>. Both env vars are required for the service to
count as *configured*: RIKO_OPS_URL (base URL, no trailing slash) and
RIKO_OPS_KEY (bearer token, constant-time compared server side).

Backends: linux, proxmox, opnsense. Only backends riko-ops's
/admin/status reports `configured && enabled` become env-default MCP
servers in the hub (same semantics as the built-in `homeassistant`
server): a saved server of the same name wins, the page can disable or
edit them, and reset restores. The header value stays the
`${RIKO_OPS_KEY}` template — the key lives in the hub environment, is
expanded at connect time only, and never enters the database, the API
responses or the logs.

Secrets (Proxmox token, OPNsense key/secret) live only in riko-ops's data
volume: the hub forwards config writes and returns whatever comes back —
masked by riko-ops, and defensively re-masked here so a stray plaintext
secret can never reach a client. Nothing here stores anything in the hub
DB, and route bodies are never logged.
"""
from __future__ import annotations

import re
import threading
import time

import requests

BACKENDS = ("linux", "proxmox", "opnsense")   # the only names riko-ops knows
ADMIN_TIMEOUT_S = 10.0     # contract: short timeout — a dead riko-ops must
TEST_TIMEOUT_S = 30.0      # not stall the page; the Test route gets longer
NOT_CONFIGURED_MSG = "homelab not configured (RIKO_OPS_URL/RIKO_OPS_KEY)"
UNREACHABLE_MSG = "riko-ops unreachable"
MAX_HOST_ALIASES = 32
PROMPT_MAX_CHARS = 600
# Boot-refresh cadence (containers restart together on eve: riko-ops is
# often NOT up when the hub starts). Retry the first refresh with backoff
# 15 s → 30 s → 60 s → … capped at 10 min until it succeeds, then refresh
# slowly forever so backends enabled/disabled elsewhere are picked up.
BOOT_BACKOFF_S = 15.0
BOOT_BACKOFF_CAP_S = 600.0
PERIODIC_REFRESH_S = 600.0

# anything secret-shaped in a config value gets re-masked on the way out
# (riko-ops already masks; this is the belt: token_id/extra_allow survive)
SECRET_KEY_RE = re.compile(r"(secret|password|passwd|token|api_?key|apikey"
                           r"|credential|authorization)s?$", re.IGNORECASE)

_BACKEND_DESCR = {
    "linux": "mcp_linux__* = read-only Linux host status",
    "proxmox": "mcp_proxmox__* = the Proxmox server (VMs, containers)",
    "opnsense": "mcp_opnsense__* = the firewall",
}


class OpsError(Exception):
    """A riko-ops failure the routes map to HTTP honestly.
    kind: 'not_configured' (503) | 'unreachable' (502) | 'rejected' (422).
    `status` is riko-ops's own HTTP status when it rejected the request."""

    def __init__(self, kind: str, message: str, status: int = 0):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status


def mask_secrets(obj: object) -> object:
    """Deep re-mask: any secret-shaped key holding a real string becomes
    {set: true|false} (the shape riko-ops itself returns). Dicts already in
    that shape pass through untouched."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and SECRET_KEY_RE.search(k):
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


class OpsGateway:
    """One configured-or-not riko-ops. Blocking calls run on FastAPI
    threadpool threads; `refresh` also runs from a daemon thread at hub
    start so an unreachable riko-ops never delays startup or chat."""

    def __init__(self, url: str = "", key: str = "", events=None):
        self.url = str(url or "").strip().rstrip("/")
        self.key = str(key or "").strip()
        self.events = events
        self._lock = threading.Lock()
        self._active: list[str] = []    # env-default servers currently wanted
        self.host_aliases: list[str] = []   # linux host NAMES only (prompt)
        self.last_restarted: list[str] = []  # names from the last PUT response

    @property
    def configured(self) -> bool:
        return bool(self.url and self.key)

    # ── admin API ───────────────────────────────────────────────────────
    def _call(self, method: str, path: str, body: dict | None = None,
              timeout: float = ADMIN_TIMEOUT_S):
        if not self.configured:
            raise OpsError("not_configured", NOT_CONFIGURED_MSG)
        try:
            r = requests.request(method, self.url + path, json=body,
                                 headers={"Authorization": f"Bearer {self.key}"},
                                 timeout=timeout)
        except requests.RequestException:
            # never the URL/params: bodies and addresses stay unlogged here
            raise OpsError("unreachable", UNREACHABLE_MSG)
        if r.status_code >= 400:
            detail = ""
            try:
                payload = r.json()
                detail = str(payload.get("error") or payload.get("detail")
                             or "")[:200]
            except Exception:
                pass
            raise OpsError("rejected", f"riko-ops rejected the request (HTTP "
                                       f"{r.status_code}"
                                       f"{': ' + detail if detail else ''})"[:300],
                           status=r.status_code)
        try:
            return r.json()
        except Exception:
            raise OpsError("rejected", "riko-ops answered with something that "
                                       "is not JSON")

    def admin_status(self) -> dict:
        return self._call("GET", "/admin/status")

    def admin_get_config(self):
        return mask_secrets(self._call("GET", "/admin/config"))

    def admin_put_config(self, config: dict):
        out = self._call("PUT", "/admin/config", config)
        # real riko-ops answers a PUT with {"config": <masked>, "restarted":
        # [names]}; unwrap so the route's "config" is the masked config
        # itself (a plain masked config has no "config" key). `restarted`
        # is kept: those backends' tool lists changed server-side, so the
        # hub must reconnect them even when the wanted-server set did not
        # change (e.g. only a deny/extra_allow edit).
        self.last_restarted = []
        if isinstance(out, dict):
            r = out.get("restarted")
            if isinstance(r, list):
                self.last_restarted = [str(n) for n in r]
            if isinstance(out.get("config"), dict):
                out = out["config"]
        return mask_secrets(out)

    def ssh_key(self) -> dict:
        return self._call("GET", "/admin/ssh-key")

    def test(self, name: str, body: dict | None = None) -> dict:
        return self._call("POST", f"/admin/test/{name}", body, TEST_TIMEOUT_S)

    # ── env-default MCP servers ─────────────────────────────────────────
    def active(self) -> list[str]:
        with self._lock:
            return list(self._active)

    def servers(self) -> list[dict]:
        """MCP server configs for the currently active backends. No
        default_permission: the standard MCP rule then makes readOnlyHint
        tools 'always' and everything else 'ask'. The ${RIKO_OPS_KEY}
        placeholder is expanded at connect time only (mcpmanager)."""
        return [{"name": n, "transport": "http", "enabled": True,
                 "url": f"{self.url}/mcp/{n}",
                 "headers": {"Authorization": "Bearer ${RIKO_OPS_KEY}"}}
                for n in self.active()]

    def refresh(self, sync) -> dict:
        """Re-read /admin/status (+ the masked config for the host aliases)
        and, when the wanted list changed, apply sync() with the merged
        server list. Best-effort: any failure keeps the previous list and
        never raises (startup and reconnect paths call it blind)."""
        if not self.configured:
            return {}
        try:
            status = self.admin_status()
        except OpsError as e:
            if self.events is not None:
                try:
                    self.events.publish("homelab_error", error=e.message)
                except Exception:
                    pass
            return {}
        backends = status.get("backends") or {}
        wanted = [n for n in BACKENDS
                  if isinstance(backends.get(n), dict)
                  and backends[n].get("configured") and backends[n].get("enabled")]
        with self._lock:
            changed = wanted != self._active
            self._active = wanted
        try:
            cfg = self.admin_get_config()
            hosts = ((cfg.get("linux") if isinstance(cfg, dict) else {})
                     or {}).get("hosts") or []
            self.host_aliases = [str(h.get("alias")) for h in hosts
                                 if isinstance(h, dict) and h.get("alias")][:MAX_HOST_ALIASES]
        except OpsError:
            pass
        if changed:
            try:
                sync()
            except Exception:
                pass
        return status

    def boot_refresh(self, sync, stop=None, *, sleep=None,
                     backoff_s=BOOT_BACKOFF_S,
                     backoff_cap_s=BOOT_BACKOFF_CAP_S,
                     periodic_s=PERIODIC_REFRESH_S) -> bool:
        """Body of the hub-start daemon thread (run until `stop` is set).

        riko-ops and the hub restart together on eve, so a single boot
        refresh loses the servers until the Homelab tab is touched.
        Instead: retry refresh until the FIRST success with exponential
        backoff (15 s, 30 s, 60 s, … capped at `backoff_cap_s`), then keep
        refreshing every `periodic_s` so backends enabled/disabled
        elsewhere are picked up too. `stop` is a threading.Event: the loop
        sleeps through stop.wait(), so setting it exits the thread cleanly
        (tests stop it explicitly; nothing here ever blocks startup/chat).
        Returns True when the first refresh succeeded, False if stopped.
        `sleep` overrides the waiting function (tests); sync failures are
        already swallowed inside refresh().
        """
        def stopped() -> bool:
            return bool(stop and stop.is_set())

        def wait(seconds: float) -> bool:      # True = stopped while waiting
            if stopped():
                return True
            if sleep is not None:
                sleep(seconds)
            elif stop is not None:
                stop.wait(seconds)
            else:
                time.sleep(seconds)
            return stopped()

        delay = max(0.001, float(backoff_s))
        succeeded = False
        while not stopped():
            if self.refresh(sync):
                succeeded = True
                break
            if wait(delay):
                return False
            delay = min(delay * 2, float(backoff_cap_s))
        while not stopped():
            if wait(periodic_s):
                return True
            self.refresh(sync)
        return succeeded

    # ── prompt block ────────────────────────────────────────────────────
    def prompt_block(self, offered_names: list[str]) -> str:
        """One short prompt block while a homelab MCP server is ready (its
        tools are on offer). Host aliases are NAMES only — never addresses.
        Capped at PROMPT_MAX_CHARS."""
        ready = [n for n in BACKENDS
                 if any(str(t).startswith(f"mcp_{n}__") for t in offered_names)]
        if not ready:
            return ""
        block = ("Home lab (read-only): "
                 + ", ".join(_BACKEND_DESCR[n] for n in ready) + ".")
        if "linux" in ready and self.host_aliases:
            block += " Host aliases: " + ", ".join(self.host_aliases) + "."
        block += (" Speak results plainly ('eve is at 92 percent memory'); "
                  "never tables, raw JSON or IP addresses aloud. For actions "
                  "on a host use run_command with host, which asks the owner.")
        return block[:PROMPT_MAX_CHARS]
