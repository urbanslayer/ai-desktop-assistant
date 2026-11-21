"""Config store for riko-ops (docs/HOMELAB.md Part A: "Data and the admin API").

- ``/data/config.json`` (mode 0600), atomic writes.
- Secrets are masked as ``{"set": bool}`` on read.
- PUT semantics: deep-merge; a secret field absent = unchanged, ``""`` = clear.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from typing import Any

BACKENDS = ("linux", "proxmox", "opnsense")

# Secret string fields per backend (masked on GET, absent=keep, ""=clear on PUT)
SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "linux": (),
    "proxmox": ("token_secret",),
    "opnsense": ("api_key", "api_secret"),
}

FIELDS: dict[str, set[str]] = {
    "linux": {"enabled", "hosts", "extra_allow", "deny", "allow_readonly_annotated"},
    "proxmox": {"enabled", "url", "token_id", "token_secret", "verify_tls",
                "extra_allow", "deny", "allow_readonly_annotated"},
    "opnsense": {"enabled", "url", "api_key", "api_secret", "verify_tls",
                 "extra_allow", "deny", "allow_readonly_annotated"},
}

def defaults() -> dict[str, Any]:
    return {
        "linux": {"enabled": False, "hosts": [], "extra_allow": [], "deny": [],
                  "allow_readonly_annotated": True},
        "proxmox": {"enabled": False, "url": "", "token_id": "", "token_secret": "",
                    "verify_tls": True, "extra_allow": [], "deny": [],
                    "allow_readonly_annotated": True},
        "opnsense": {"enabled": False, "url": "", "api_key": "", "api_secret": "",
                     "verify_tls": True, "extra_allow": [], "deny": [],
                     # vespo92 0.11.0/pinned commit annotate nothing usable: use
                     # the curated explicit allowlist instead.
                     "allow_readonly_annotated": False},
    }


ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SSH_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
IPV4_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")
IPV6_RE = re.compile(r"^[0-9A-Fa-f:]{2,45}$")
# "user@realm!tokenname" — the PVE API-token ID form proxmox-mcp-plus needs
TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+![A-Za-z0-9._-]{1,32}$")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class ConfigError(ValueError):
    """Validation failure; message is safe to return to the caller."""


def _is_host(value: str) -> bool:
    if IPV4_RE.match(value):
        return all(0 <= int(p) <= 255 for p in value.split("."))
    if ":" in value:
        return bool(IPV6_RE.match(value))
    return bool(HOSTNAME_RE.match(value))


def _is_url(value: str) -> bool:
    from urllib.parse import urlparse

    try:
        u = urlparse(value)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc)


def validate(cfg: dict[str, Any]) -> None:
    if not isinstance(cfg, dict):
        raise ConfigError("config must be an object")
    for name in cfg:
        if name not in BACKENDS:
            raise ConfigError(f"unknown backend section {name!r}")
    for name, sec in cfg.items():
        if not isinstance(sec, dict):
            raise ConfigError(f"{name}: section must be an object")
        for key in sec:
            if key not in FIELDS[name]:
                raise ConfigError(f"{name}: unknown field {key!r}")
        if "enabled" in sec and not isinstance(sec["enabled"], bool):
            raise ConfigError(f"{name}.enabled must be a boolean")
        if "verify_tls" in sec and not isinstance(sec["verify_tls"], bool):
            raise ConfigError(f"{name}.verify_tls must be a boolean")
        if "allow_readonly_annotated" in sec and not isinstance(sec["allow_readonly_annotated"], bool):
            raise ConfigError(f"{name}.allow_readonly_annotated must be a boolean")
        for lst in ("extra_allow", "deny"):
            if lst in sec:
                if not isinstance(sec[lst], list) or any(
                    (not isinstance(x, str)) or not TOOL_NAME_RE.match(x) for x in sec[lst]
                ):
                    raise ConfigError(f"{name}.{lst} must be a list of tool names")
        if name == "linux" and "hosts" in sec:
            hosts = sec["hosts"]
            if not isinstance(hosts, list):
                raise ConfigError("linux.hosts must be a list")
            seen: set[str] = set()
            for i, h in enumerate(hosts):
                where = f"linux.hosts[{i}]"
                if not isinstance(h, dict):
                    raise ConfigError(f"{where} must be an object")
                for key in h:
                    if key not in ("alias", "host", "user", "port"):
                        raise ConfigError(f"{where}: unknown field {key!r}")
                alias = h.get("alias", "")
                if not isinstance(alias, str) or not ALIAS_RE.match(alias):
                    raise ConfigError(
                        f"{where}.alias must match ^[a-z0-9][a-z0-9-]{{0,31}}$")
                if alias in seen:
                    raise ConfigError(f"{where}.alias {alias!r} duplicated")
                seen.add(alias)
                host = h.get("host", "")
                if not isinstance(host, str) or not host or not _is_host(host):
                    raise ConfigError(f"{where}.host must be a hostname or IP address")
                user = h.get("user", "")
                if not isinstance(user, str) or not SSH_USER_RE.match(user):
                    raise ConfigError(f"{where}.user must be a plain username")
                port = h.get("port", 22)
                if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                    raise ConfigError(f"{where}.port must be 1..65535")
        if name in ("proxmox", "opnsense"):
            if "url" in sec and (not isinstance(sec["url"], str) or
                                 (sec["url"] and not _is_url(sec["url"]))):
                raise ConfigError(f"{name}.url must be an http(s) URL or empty")
        if name == "proxmox" and "token_id" in sec:
            tid = sec["token_id"]
            if not isinstance(tid, str) or (tid and not TOKEN_ID_RE.match(tid)):
                raise ConfigError(
                    "proxmox.token_id must look like user@realm!tokenname or be empty")
        for field in SECRET_FIELDS[name]:
            if field in sec and not isinstance(sec[field], str):
                raise ConfigError(f"{name}.{field} must be a string")


def is_configured(name: str, sec: dict[str, Any]) -> bool:
    """A backend is *configured* when its required fields are set (HOMELAB.md)."""
    if name == "linux":
        return bool(sec.get("hosts"))
    if name == "proxmox":
        return bool(sec.get("url") and sec.get("token_id") and sec.get("token_secret"))
    if name == "opnsense":
        return bool(sec.get("url") and sec.get("api_key") and sec.get("api_secret"))
    return False


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge ``patch`` into a copy of ``base``: dicts recurse, everything else
    (including lists and ``""`` for secrets) replaces. Absent = unchanged."""
    out = json.loads(json.dumps(base))
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def mask(cfg: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(cfg))
    for name, secrets in SECRET_FIELDS.items():
        sec = out.get(name)
        if not isinstance(sec, dict):
            continue
        for field in secrets:
            sec[field] = {"set": bool(sec.get(field))}
    return out


class ConfigStore:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "config.json")

    def load(self) -> dict[str, Any]:
        cfg = defaults()
        try:
            with open(self.path, encoding="utf-8") as fh:
                on_disk = json.load(fh)
        except FileNotFoundError:
            return cfg
        except (json.JSONDecodeError, OSError):
            return cfg
        return deep_merge(cfg, on_disk)

    def save(self, cfg: dict[str, Any]) -> None:
        """Atomic write of the whole config, mode 0600."""
        os.makedirs(self.data_dir, exist_ok=True)
        payload = json.dumps(cfg, indent=2, sort_keys=True) + "\n"
        fd, tmp = tempfile.mkstemp(dir=self.data_dir, prefix=".config.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
