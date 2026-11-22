"""Remote homelab hosts for run_command (docs/HOMELAB.md Part C).

`commands.hosts` entries are parsed and validated here — a bad entry is
skipped with one log line, never a desktop crash. The ssh argv is built
here too, as an argv list (no local shell): the remote user's shell
receives ONE string after `--`, and every ssh option is fixed except
`-p` / `-i -o IdentitiesOnly=yes` from the host entry. Option names were
checked against `ssh -G -o <Opt>=<val> 192.0.2.1` (OpenSSH 10.6).

The ssh target itself is rejected when it starts with `-` or contains
whitespace/control characters: ssh would read it as an option, not a
destination (option injection).

Key auth must work unattended (BatchMode=yes, and the child env drops
SSH_AUTH_SOCK): either the user's ~/.ssh/config + default keys or an
explicit `identity_file`.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# user@host or an ssh_config alias: printable, no whitespace, no leading
# '-'; '@' allowed once (user@host). Underscore/dots/percents allowed for
# config aliases and IPv-style addresses.
TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._%@+-]*$")

_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0"}

# Fixed ssh options (docs/HOMELAB.md Part C). All verified with
# `ssh -G -o <Opt>=<val> 192.0.2.1` on OpenSSH 10.6.
SSH_OPTIONS = [
    "-T",                                # no tty allocation
    "-o", "BatchMode=yes",               # never prompt (no passphrase/host asks)
    "-o", "ConnectTimeout=8",
    "-o", "ClearAllForwardings=yes",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
    "-o", "RequestTTY=no",
    "-o", "PermitLocalCommand=no",       # no local ProxyCommand/LocalCommand hooks
]


@dataclass(frozen=True)
class RemoteHost:
    alias: str
    ssh: str                 # user@host or an ssh_config alias
    port: int = 0            # 0 = ssh default (22 / the ssh_config value)
    identity_file: str = ""
    auto_read_only: bool = True

    def label(self) -> str:
        return f"@{self.alias}"


def as_bool(value, default=None):
    """YAML hands real bools, but a quoted 'on'/'off' must work too."""
    if isinstance(value, bool):
        return value
    s = str(value if value is not None else "").strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return default


def _bad_entry(raw, index) -> tuple[RemoteHost | None, str]:
    """One entry -> (host | None, reason). Never raises."""
    if not isinstance(raw, dict):
        return None, "entry is not a mapping"
    alias = str(raw.get("alias") or "").strip().lower()
    if not ALIAS_RE.match(alias):
        return None, f"bad alias {raw.get('alias')!r} " \
                     f"(^[a-z0-9][a-z0-9-]{{0,31}}$)"
    target = str(raw.get("ssh") or "").strip()
    if not target:
        return None, f"host '{alias}': missing ssh target"
    if target.startswith("-"):
        return None, f"host '{alias}': ssh target {target!r} starts with " \
                     f"'-' (ssh would read it as an option)"
    if not TARGET_RE.match(target):
        return None, f"host '{alias}': ssh target {target!r} must be " \
                     f"user@host or an ssh_config alias (no whitespace/" \
                     f"control characters)"
    port = 0
    praw = raw.get("port")
    if praw not in (None, ""):
        try:
            port = int(praw)
        except (TypeError, ValueError):
            return None, f"host '{alias}': port {praw!r} is not a number"
        if not 1 <= port <= 65535:
            return None, f"host '{alias}': port {port} out of range"
    ident = str(raw.get("identity_file") or "").strip()
    if ident:
        ident = os.path.expanduser(ident)
        if not ident.startswith("/") or any(
                c.isspace() or ord(c) < 32 for c in ident):
            return None, f"host '{alias}': identity_file {raw.get('identity_file')!r}" \
                         f" must be an absolute path without whitespace"
    ar = as_bool(raw.get("auto_read_only", True), default=None)
    if ar is None:
        return None, f"host '{alias}': auto_read_only must be true/false " \
                     f"(got {raw.get('auto_read_only')!r})"
    return RemoteHost(alias=alias, ssh=target, port=port,
                      identity_file=ident, auto_read_only=ar), ""


def parse_hosts(entries, printer=None) -> dict[str, RemoteHost]:
    """commands.hosts list -> {alias: RemoteHost}. Bad and duplicate
    entries are skipped with one log line each (never crash the app)."""
    out: dict[str, RemoteHost] = {}

    def _log(msg: str):
        (printer or print)(f"[cmd] host entry skipped: {msg}")

    if entries in (None, False):
        return out
    if not isinstance(entries, list):
        _log(f"commands.hosts must be a list, got "
             f"{type(entries).__name__}")
        return out
    for i, raw in enumerate(entries):
        host, why = _bad_entry(raw, i)
        if host is None:
            _log(f"#{i}: {why}")
            continue
        if host.alias in out:
            _log(f"#{i}: duplicate alias '{host.alias}'")
            continue
        out[host.alias] = host
    return out


def ssh_argv(host: RemoteHost, remote_string: str) -> list[str]:
    """Exact argv for one remote run: argv (no local shell), stdin is
    /dev/null at the subprocess call, the remote user's shell receives
    `remote_string` after `--` (which also guards a leading '-' there)."""
    argv = ["ssh", *SSH_OPTIONS]
    if host.port:
        argv += ["-p", str(host.port)]
    if host.identity_file:
        argv += ["-i", host.identity_file, "-o", "IdentitiesOnly=yes"]
    argv += [host.ssh, "--", remote_string]
    return argv


__all__ = ["ALIAS_RE", "RemoteHost", "SSH_OPTIONS", "as_bool", "parse_hosts",
           "ssh_argv"]
