"""TF9 address rules (docs/TOOL_FORGE.md 'Endpoints' — Address rules).

Checked at deploy, again at every connect after DNS resolution, and again
for any redirect. Every class that is ALWAYS refused (for every protocol):
loopback, link-local (incl. the 169.254.169.254 metadata address), the
forge's own docker networks (this forge-api container, the runner, the
docker-host gateway), multicast, broadcast and the unspecified address.

`https` keeps the TF1 rules: public only (no IP literals, no private/
reserved space after DNS). The other protocols (imap/smtp/ssh/smb) MAY
resolve to private/LAN addresses (RFC 1918, ULA) **only when the resolved
address belongs to the endpoint the owner approved** — a brokered op
always comes from an approved endpoint, so the endpoint match is enforced
by the caller passing the endpoint it authorised; a null endpoint means
"generic connect" and private space is then refused too. Port must always
equal the endpoint's port.

Tests inject ``resolver`` and ``deny_ips`` (and use ``allow_loopback`` —
the same RIKO_FORGE_ALLOW_FAKE=1 switch as the egress proxy) so in-process
fakes on 127.0.0.1 work; production never sets it.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import urllib.parse

_V4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


class AddressDenied(Exception):
    pass


# Real private space (LAN + CGNAT + ULA). RFC5737 documentation ranges are
# deliberately NOT here: they stand in for public addresses in the tests.
_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
    "fc00::/7"))


def _is_private_space(a) -> bool:
    return any(a in n for n in _PRIVATE_NETS)


def is_ip_literal(host: str) -> bool:
    h = host.strip().strip("[]")
    if _V4.match(h):
        try:
            ipaddress.IPv4Address(h)
            return True
        except ValueError:
            return False
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def always_refused(ip: str) -> str:
    """'' when the address is usable for SOME protocol, else the refusal
    class name (used verbatim in the capability sheet and error text)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "unparseable-address"
    v4 = isinstance(a, ipaddress.IPv4Address)
    if a.is_loopback:
        return "loopback"
    if a.is_link_local or (v4 and a in ipaddress.ip_network("169.254.0.0/16")):
        if v4 and str(a) == "169.254.169.254":
            return "link-local (metadata)"
        return "link-local"           # incl. 169.254.169.254 metadata
    if a.is_multicast:
        return "multicast"
    if a.is_unspecified:
        return "unspecified"
    if v4 and a == ipaddress.IPv4Address("255.255.255.255"):
        return "broadcast"
    return ""


def _default_gateway() -> str | None:
    """Docker-host gateway as this container sees it (default route)."""
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "00000000" \
                        and parts[3].startswith("00"):
                    g = int(parts[2], 16)
                    return socket.inet_ntoa(g.to_bytes(4, "little"))
    except OSError:
        pass
    return None


def detect_forge_ips() -> set[str]:
    """The forge's own addresses: this container's interfaces/IPs, the
    default (docker-host) gateway, and the resolved forge-api / runner
    service addresses. Exact-IP refusals — a LAN host that happens to sit
    on a shared docker network (greenmail, samba, ssh in the container
    check) stays reachable."""
    ips: set[str] = set()
    gw = _default_gateway()
    if gw:
        ips.add(gw)
    for host in (socket.gethostname(), socket.getfqdn()):
        try:
            for fam, _t, _p, _c, addr in socket.getaddrinfo(host, None):
                ips.add(str(addr[0]))
        except OSError:
            pass
    for var in ("RIKO_FORGE_EGRESS_URL", "RIKO_FORGE_RUNNER_URL"):
        u = urllib.parse.urlsplit(os.environ.get(var, ""))
        if u.hostname:
            try:
                for _f, _t, _p, _c, addr in socket.getaddrinfo(u.hostname,
                                                               u.port or 1):
                    ips.add(str(addr[0]))
            except OSError:
                pass
    return ips


class AddressRules:
    def __init__(self, *, resolver=socket.getaddrinfo,
                 allow_loopback: bool = False,
                 deny_ips: set[str] | None = None,
                 detect: bool = True):
        self.allow_loopback = allow_loopback
        self._resolver = resolver
        if deny_ips is None:
            deny_ips = detect_forge_ips() if detect else set()
        self.deny_ips = {str(ip).strip("[]").lower() for ip in deny_ips}

    # -- policy ------------------------------------------------------------
    def check(self, host: str, port: int, *, proto: str,
              endpoint: dict | None) -> str:
        """Resolve `host` and apply the rules. Returns the first usable
        resolved address (the caller pins the socket to it). Raises
        AddressDenied. `endpoint` is the owner-approved endpoint this
        connect belongs to (None = generic: private space refused)."""
        if proto not in ("https", "imap", "smtp", "ssh", "smb"):
            raise AddressDenied(f"unknown protocol {proto!r}")
        host = str(host).lower().strip("[]")
        try:
            port = int(port)
        except (TypeError, ValueError):
            raise AddressDenied("port must be an integer") from None
        if endpoint is not None and int(endpoint.get("port", port)) != port:
            raise AddressDenied(f"port {port} does not match the approved "
                                f"endpoint port {endpoint.get('port')}")
        if endpoint is not None and str(endpoint.get("host", "")).lower() \
                .strip("[]") != host:
            raise AddressDenied("connect target is not the approved endpoint")
        if is_ip_literal(host):
            if proto == "https":
                raise AddressDenied("https keeps the v1 rule: IP literals "
                                    "are refused")
            answers = [host]
        else:
            try:
                answers = [a[4][0] for a in self._resolver(host, port)]
            except Exception:
                raise AddressDenied(f"host {host!r} does not resolve") from None
            if not answers:
                raise AddressDenied(f"host {host!r} does not resolve")
        first_ok = ""
        for ip in answers:
            cls = always_refused(ip)
            if cls and not (cls == "loopback" and self.allow_loopback):
                raise AddressDenied(f"{host} resolves to {ip}: {cls} is "
                                    "always refused")
            if cls and self.allow_loopback:
                first_ok = first_ok or ip
                continue
            if ip.lower() in self.deny_ips:
                raise AddressDenied(f"{host} resolves to {ip}, which is a "
                                    "forge-internal address (api/runner/"
                                    "docker gateway)")
            a = ipaddress.ip_address(ip)
            # real private space only — the RFC5737 documentation ranges
            # (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24) are our test
            # stand-ins for PUBLIC addresses and must not count as private.
            private_like = _is_private_space(a) or a.is_reserved
            if private_like and proto == "https":
                raise AddressDenied(f"{host} resolves to {ip}: https is "
                                    "public-only")
            if private_like and endpoint is None:
                raise AddressDenied(f"{host} resolves to {ip}: private/LAN "
                                    "space needs an owner-approved endpoint")
            first_ok = first_ok or ip
        if not first_ok:
            raise AddressDenied(f"{host} has no usable address")
        return first_ok


# Human-readable refusal classes for the capability sheet (generated: the
# same constants the checker uses, so the sheet cannot drift).
REFUSED_CLASSES = (
    "loopback",
    "link-local (incl. 169.254.169.254 metadata)",
    "the forge's own docker networks (forge-api, forge-runner) and the "
    "docker-host gateway",
    "multicast",
    "broadcast",
    "unspecified (0.0.0.0 / ::)",
)
