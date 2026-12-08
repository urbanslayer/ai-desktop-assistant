"""forge-api egress proxy: the sandbox's only way to the internet.

forge-runner has no route out (docker internal network). A tool call mints a
one-time proxy token bound to that tool's manifest host allowlist; the toolkit
POSTs each request to /egress/<token> and forge-api performs the real fetch.

Rules (docs/TOOL_FORGE.md): https only, port 443 unless the manifest host
declares otherwise, no IP literals, hosts that resolve to loopback/private/
link-local are refused, redirects are followed only to allowlisted hosts, and
the response body is capped at 1 MB. A refused request NEVER reaches the
target: every check runs before the socket is opened.

Tests inject ``resolver`` and set ``allow_loopback`` (mirrors
RIKO_FORGE_ALLOW_FAKE=1) so fakes on 127.0.0.1 can play the internet; that
flag never ships enabled in production.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import secrets as _secrets
import socket
import threading
import time
import urllib.parse

MAX_BODY = 64 * 1024
MAX_RESPONSE = 1_000_000
MAX_REDIRECTS = 3
FETCH_TIMEOUT = 12.0

_IPv4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_IPv6 = re.compile(r"^\[?[0-9a-f:]+\]?$", re.I)


class EgressDenied(Exception):
    pass


def _is_ip_literal(host: str) -> bool:
    h = host.lower().strip("[]")
    if _IPv4.match(h):
        return True
    if ":" in h and _IPv6.match(h):
        try:
            ipaddress.IPv6Address(h)
            return True
        except ValueError:
            return False
    return False


def _is_private_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True  # unparseable answer: refuse
    return (a.is_loopback or a.is_private or a.is_link_local or a.is_reserved
            or a.is_multicast or a.is_unspecified)


class EgressProxy:
    def __init__(self, *, allow_loopback: bool = False,
                 resolver=socket.getaddrinfo):
        self.allow_loopback = allow_loopback
        self._resolver = resolver
        self._lock = threading.Lock()
        self._tokens: dict[str, dict] = {}

    # -- per-call tokens ---------------------------------------------------
    def mint(self, tool: str, hosts: list[str], ttl_s: float = 3600.0,
             *, endpoints: dict | None = None, secrets: dict | None = None,
             redact=None, ssh_keys: dict | None = None,
             ops_limit: int = 20, deadline: float | None = None) -> str:
        """TF9: the same token gates /egress/<token> (https hosts) AND
        /broker/<token> (protocol endpoints bound below). extra fields are
        optional so TF1-era callers keep working."""
        token = _secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            for k in [k for k, v in self._tokens.items() if v["exp"] < now]:
                self._tokens.pop(k, None)
            self._tokens[token] = {"tool": tool,
                                   "hosts": {h.lower() for h in hosts},
                                   "exp": now + ttl_s,
                                   "endpoints": endpoints or {},
                                   "secrets": secrets or {},
                                   "redact": redact,
                                   "ssh_keys": ssh_keys,
                                   "ops_limit": int(ops_limit),
                                   "ops_used": 0,
                                   "deadline": deadline or (now + ttl_s)}
        return token

    def revoke(self, token: str):
        with self._lock:
            self._tokens.pop(token, None)

    def lookup(self, token: str) -> dict | None:
        with self._lock:
            ent = self._tokens.get(token)
            if ent and ent["exp"] >= time.time():
                return ent
        return None

    # -- policy ------------------------------------------------------------
    def check_target(self, allowed_hosts: set[str], url: str) -> tuple[str, str, int, str]:
        """Return (host, scheme, port, path) or raise EgressDenied."""
        try:
            u = urllib.parse.urlsplit(url)
            port = u.port
        except ValueError:
            raise EgressDenied("malformed url") from None
        if u.scheme not in ("https", "http"):
            raise EgressDenied("only http(s) urls are allowed")
        host = (u.hostname or "").lower()
        if not host:
            raise EgressDenied("missing host")
        if u.scheme == "http" and not self.allow_loopback:
            raise EgressDenied("plain http refused (https only)")
        if _is_ip_literal(host):
            if not self.allow_loopback:
                raise EgressDenied("IP literals are refused")
        allow_key = host if port is None else f"{host}:{port}"
        if allow_key not in allowed_hosts and host not in allowed_hosts:
            raise EgressDenied(f"host {allow_key!r} is not on the tool allowlist")
        if port is None:
            port = 443 if u.scheme == "https" else 80
        if port != 443 and f"{host}:{port}" not in allowed_hosts:
            raise EgressDenied(f"port {port} requires the host to declare it")
        if not _is_ip_literal(host):
            try:
                answers = self._resolver(host, port)
            except Exception:
                raise EgressDenied(f"host {host!r} does not resolve") from None
            for fam, _t, _p, _c, addr in answers:
                ip = addr[0]
                if _is_private_ip(ip) and not self.allow_loopback:
                    raise EgressDenied(f"host {host!r} resolves to a private address")
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        return host, u.scheme, port, path

    # -- fetch -------------------------------------------------------------
    def handle(self, token: str | None, body: dict) -> dict:
        """body: {method,url,headers,body} -> {status,headers,text,truncated}
        or {error}. Never raises for policy errors."""
        ent = self.lookup(token or "")
        if ent is None:
            return {"error": "invalid or expired egress token"}
        method = str(body.get("method") or "GET").upper()
        if method not in ("GET", "POST"):
            return {"error": f"method {method} not allowed"}
        url = str(body.get("url") or "")
        payload = body.get("body")
        payload_bytes = payload.encode() if isinstance(payload, str) else \
            (json.dumps(payload).encode() if payload is not None else None)
        if payload_bytes is not None and len(payload_bytes) > MAX_BODY:
            return {"error": "request body too large"}
        headers = {str(k): str(v) for k, v in (body.get("headers") or {}).items()
                   if str(k).lower() not in ("host", "connection", "authorization")}
        seen: set = set()
        for _hop in range(MAX_REDIRECTS + 1):
            try:
                host, scheme, port, path = self.check_target(ent["hosts"], url)
            except EgressDenied as exc:
                return {"error": f"egress refused: {exc}"}
            key = (scheme, host, port, path)
            if key in seen:
                return {"error": "egress refused: redirect loop"}
            seen.add(key)
            try:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(host, port,
                                                       timeout=FETCH_TIMEOUT)
                else:
                    conn = http.client.HTTPConnection(host, port,
                                                      timeout=FETCH_TIMEOUT)
                hdrs = dict(headers)
                hdrs["host"] = host if port in (80, 443) else f"{host}:{port}"
                if payload_bytes is not None:
                    hdrs.setdefault("content-length", str(len(payload_bytes)))
                conn.request(method, path, body=payload_bytes, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read(MAX_RESPONSE + 1)
                conn.close()
            except Exception as exc:
                return {"error": f"egress fetch failed: {type(exc).__name__}"}
            status = resp.status
            if status in (301, 302, 303, 307, 308):
                loc = resp.getheader("location") or ""
                if not loc:
                    return {"error": "egress refused: redirect without location"}
                url = urllib.parse.urljoin(url, loc)
                if status == 303 or (status in (301, 302) and method == "POST"):
                    method, payload_bytes = "GET", None
                continue
            truncated = len(raw) > MAX_RESPONSE
            text = raw[:MAX_RESPONSE].decode("utf-8", errors="replace")
            return {"status": status,
                    "headers": {k.lower(): v for k, v in resp.getheaders()},
                    "text": text, "truncated": truncated}
        return {"error": "egress refused: too many redirects"}
