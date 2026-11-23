#!/usr/bin/env python3
"""Tiny stub of an OPNsense 25.7+ API for riko-ops end-to-end checks.

Shapes follow the recorded live responses. Like a real 25.7+ box with
snake_case ACLs, this stub ONLY answers snake_case paths — any path segment
containing an uppercase letter (the old camelCase spellings vespo92's client
used) gets a 403, mirroring the ACL that denies a correctly privileged user.
Everything is example values (192.0.2.0/24, example.com).

Run: python3 stub_opnsense.py   (env: STUB_PORT, STUB_KEY, STUB_SECRET, STUB_LOG)
"""
from __future__ import annotations

import base64
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("STUB_PORT", "8080"))
KEY = os.environ.get("STUB_KEY", "example-key")
SECRET = os.environ.get("STUB_SECRET", "example-secret")
LOG = os.environ.get("STUB_LOG", "/tmp/stub_requests.jsonl")

LEASE_ROWS = [
    {
        "hostname": "host-a.example.com", "ipaddr": "192.0.2.50",
        "macaddr": "02:aa:bb:00:00:01", "if": "igc1", "active_at": "1700000000",
        "expires": "1700003600", "state": "active", "duid": "",
    },
    {
        "hostname": "phone-b.example.com", "ipaddr": "192.0.2.51",
        "macaddr": "02:aa:bb:00:00:02", "if": "igc2", "active_at": "1700000100",
        "expires": "1700003700", "state": "active", "duid": "",
    },
]
VLAN_ROWS = [
    {"uuid": "550e8400-e29b-41d4-a716-446655440001", "if": "igc1", "tag": "10",
     "priority": "0", "descr": "STAFF"},
    {"uuid": "550e8400-e29b-41d4-a716-446655440002", "if": "igc1", "tag": "20",
     "priority": "0", "descr": "IOT"},
]
ARP_ROWS = [
    {
        "interface": "igc1", "ip": "192.0.2.50", "mac": "02:aa:bb:00:00:01",
        "hostname": "host-a.example.com", "expires": "in 540 seconds",
        "type": "dynamic", "state": "active",
    }
]
IF_NAMES = {"igc0": "WAN", "igc1": "LAN", "igc2": "OPT1"}
IF_STATS = {
    dev: {
        "status": "active", "media": "active",
        "packets received": "111", "packets transmitted": "222",
        "bytes received": "3333", "bytes transmitted": "4444",
        "input errors": "0", "output errors": "0",
    }
    for dev in IF_NAMES
}

# (method, path-under-/api) -> (status, json body).  Unlisted GET/POST -> 404.
ROUTES: dict[tuple[str, str], tuple[int, object]] = {
    ("GET", "/core/system/status"):
        (200, {"status": "ok", "version": "25.7.1", "product": "opnsense"}),
    # firmware privilege not granted in the live box -> 403
    ("GET", "/core/firmware/info"):
        (403, {"message": "authorization failed"}),
    # 25.7+ removed the old overview/list endpoint
    ("GET", "/interfaces/overview/list"): (404, {"message": "not found"}),
    ("GET", "/interfaces/overview/export"):
        (200, {"if": {"wanif": "igc0", "lanif": "igc1", "optif": ["igc2"]}}),
    # grid searches (POSTs that are pure reads)
    ("POST", "/interfaces/vlan_settings/search_item"):
        (200, {"current": 1, "rowCount": 100, "totalRows": 2, "rows": VLAN_ROWS}),
    ("POST", "/dhcpv4/leases/search_lease"):
        (200, {"current": 1, "rowCount": 1000, "totalRows": 2, "rows": LEASE_ROWS}),
    ("GET", "/interfaces/vlan_settings/get"):
        (200, {"vlan": {"vlan": {r["uuid"]: {k: r[k] for k in ("if", "tag", "descr")}
                            for r in VLAN_ROWS}}}),
    # diagnostics (interface names/statistics readable, config privilege not granted)
    ("GET", "/diagnostics/interface/get_interface_names"): (200, IF_NAMES),
    ("GET", "/diagnostics/interface/get_interface_statistics"): (200, IF_STATS),
    ("GET", "/diagnostics/interface/get_interface_config"):
        (403, {"message": "authorization failed"}),
    ("GET", "/diagnostics/interface/get_arp"): (200, ARP_ROWS),
    ("GET", "/diagnostics/interface/get_routes"):
        (200, {"rows": [{"destination": "default", "gateway": "192.0.2.1",
                         "flags": "UGS", "interface": "igc0"}]}),
    # privilege not granted (live 403 class)
    ("GET", "/unbound/settings/get"): (403, {"message": "authorization failed"}),
    ("GET", "/firewall/filter/get"): (403, {"message": "authorization failed"}),
    ("GET", "/firewall/filter_util/rule_stats"): (403, {"message": "authorization failed"}),
    ("POST", "/firewall/filter/search_rule"): (403, {"message": "authorization failed"}),
    ("GET", "/monit/status/get"): (403, {"message": "authorization failed"}),
    ("GET", "/monit/service/status"): (403, {"message": "authorization failed"}),
    ("GET", "/routing/settings/get"): (403, {"message": "authorization failed"}),
    # endpoints gone in 25.7+ or plugin not installed (live 404 class)
    ("GET", "/firewall/nat/get"): (404, {"message": "not found"}),
    ("GET", "/firewall/settings/get"): (404, {"message": "not found"}),
    ("GET", "/firewall/settings/advanced"): (404, {"message": "not found"}),
    ("GET", "/system/settings/get"): (404, {"message": "not found"}),
    ("GET", "/system/settings/general/get"): (404, {"message": "not found"}),
    ("GET", "/dhcpv4/leases"): (404, {"message": "not found"}),
    ("GET", "/haproxy/settings/search_backends"): (404, {"message": "not found"}),
    ("GET", "/acmeclient/settings/get"): (404, {"message": "not found"}),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # silence default stderr spam
        pass

    def _authed(self) -> bool:
        # accept any well-formed Basic header (the guard-test client sends
        # placeholder creds); presence-only like a credentialed smoke test
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            base64.b64decode(hdr[6:]).decode()
        except Exception:
            return False
        return True

    def _reply(self, status: int, body) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle(self, method: str) -> None:
        raw = self.path
        path = raw.split("?", 1)[0]
        if path.startswith("/api"):
            path = path[len("/api"):] or "/"
        # a camelCase ACTION word (lowercase->uppercase transition, e.g. getArp,
        # searchItem) is what the ACL misses; uppercase PARAM segments (LAN/OPT1)
        # are ordinary path params matched by the ACL's trailing wildcard
        camel = any(re.search(r"[a-z][A-Z]", seg) for seg in path.split("/"))
        status = 401
        body: object = {"message": "unauthorized"}
        if self._authed():
            if camel:
                # real 25.7+ ACL: matches the literal (snake_case) URL only
                status, body = 403, {"message": "ACL denied (camelCase path not matched)"}
            else:
                route = ROUTES.get((method, path))
                if route:
                    status, body = route
                elif method == "POST":
                    # every other POST (set*/apply*/...) must be blocked by the
                    # client's read-only guard BEFORE the network; if a request
                    # still arrives here it would have been a mutation.
                    status, body = 418, {"message": "unmocked mutation reached the wire"}
                else:
                    status, body = 404, {"message": "not found"}
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        with open(LOG, "a") as fh:
            fh.write(json.dumps({"method": method, "path": path, "status": status,
                                 "camel": camel}) + "\n")
        self._reply(status, body)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


if __name__ == "__main__":
    print(f"stub OPNsense (snake_case ACL) on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
