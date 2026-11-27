"""Fake Home Assistant REST server for the dashboard proxy tests
(tests/test_hub_dashboard.py).

Built from tests/fixtures/ha_states_dashboard.json — a REAL captured
`GET /api/states` response (entity ids/names anonymised). Mirrors the HA
REST semantics the hub relies on:

  GET  /api/                     → {"message": "API running."} (any Bearer token answers)
  GET  /api/states               → all state objects
  GET  /api/states/<entity_id>   → one state object, 404 when unknown
  POST /api/services/<d>/<s>     → applies the mutation, returns the changed states
  GET  /api/media_player_proxy/<entity_id> → small PNG (the artwork HA puts behind
                                   the token-carrying entity_picture URL)

`fail` injects failure modes: "down" (connection refused — the listener is
closed), "http500" (500 on every API call), "unauth" (401 on every API call
regardless of the token). `hits` counts calls per bucket so the hub's
caching is testable.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ha_states_dashboard.json"
FAKE_TOKEN = "faketokendeadbeef"   # never real; tests assert it never leaks
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082")


class FakeHA:
    def __init__(self, token: str = FAKE_TOKEN):
        self.token = token
        self.states = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.fail = ""           # "", "down", "http500", "unauth"
        self.hits = {"ping": 0, "states": 0, "state_one": 0, "service": 0,
                     "picture": 0, "other": 0}
        # every request seen, BEFORE the auth check: (method, path, auth-header)
        # — lets a test prove nothing (with or without a token) reached a host
        self.requests: list[tuple] = []
        self.picture_bytes = PNG           # what the picture route answers with
        self.picture_ctype = "image/png"
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.fake = self
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self._alive = True

    @property
    def url(self) -> str:
        host, port = self.srv.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
        self._alive = False

    def find(self, entity_id):
        return next((r for r in self.states if r["entity_id"] == entity_id), None)


class _Handler(BaseHTTPRequestHandler):
    @property
    def fake(self) -> "FakeHA":
        return self.server.fake

    def log_message(self, *a):            # keep pytest output clean
        pass

    # ── plumbing ──────────────────────────────────────────────────────
    def _reply(self, code, payload, ctype="application/json"):
        body = payload if isinstance(payload, (bytes, bytearray)) else \
            json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self) -> bool:
        if self.fake.fail == "unauth":
            return False
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {self.fake.token}"

    def _bucket(self, path):
        if path == "/api/":
            return "ping"
        if path == "/api/states":
            return "states"
        if path.startswith("/api/states/"):
            return "state_one"
        if path.startswith("/api/services/"):
            return "service"
        if path.startswith("/api/media_player_proxy/"):
            return "picture"
        return "other"

    # ── verbs ─────────────────────────────────────────────────────────
    def do_GET(self):
        self.fake.requests.append(
            ("GET", self.path, self.headers.get("Authorization", "")))
        if self.fake.fail == "http500":
            return self._reply(500, {"message": "Internal Server Error"})
        if not self._authorised():
            return self._reply(401, {"message": "Invalid access token"})
        path = self.path.split("?")[0]
        self.fake.hits[self._bucket(path)] = self.fake.hits.get(self._bucket(path), 0) + 1
        if path == "/api/":
            return self._reply(200, {"message": "API running."})
        if path == "/api/states":
            return self._reply(200, self.fake.states)
        if path.startswith("/api/states/"):
            row = self.fake.find(path[len("/api/states/"):])
            if row is None:
                return self._reply(404, {"message": "Entity not found."})
            return self._reply(200, row)
        if path.startswith("/api/media_player_proxy/"):
            if self.fake.find(path[len("/api/media_player_proxy/"):]) is None:
                return self._reply(404, {"message": "Entity not found."})
            return self._reply(200, self.fake.picture_bytes,
                               self.fake.picture_ctype)
        return self._reply(404, {"message": "Not found."})

    def do_POST(self):
        self.fake.requests.append(
            ("POST", self.path, self.headers.get("Authorization", "")))
        if self.fake.fail == "http500":
            return self._reply(500, {"message": "Internal Server Error"})
        if not self._authorised():
            return self._reply(401, {"message": "Invalid access token"})
        path = self.path.split("?")[0]
        if not path.startswith("/api/services/"):
            return self._reply(404, {"message": "Not found."})
        self.fake.hits["service"] += 1
        parts = path[len("/api/services/"):].split("/")
        if len(parts) != 2 or not all(parts):
            return self._reply(400, {"message": "Bad service name"})
        domain, service = parts
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self._reply(400, {"message": "Invalid JSON body"})
        if not isinstance(payload, dict) or "entity_id" not in payload:
            return self._reply(400, {"message": "No entity_id specified"})
        row = self.fake.find(payload["entity_id"])
        if row is None:
            return self._reply(400, {"message": "Entity not found."})
        if row["state"] == "unavailable":
            return self._reply(400, {"message": f"Entity {row['entity_id']} is unavailable"})
        _apply(row, domain, service, payload)
        return self._reply(200, [row])


def _apply(row, domain, service, payload):
    """Mutate the state object the way HA's core services would."""
    a = row["attributes"]
    state = row["state"]
    if domain in ("scene", "script") and service == "turn_on":
        row["state"] = "2026-11-27T18:00:00+00:00"   # HA: when last run
    elif service in ("turn_on", "turn_off", "toggle"):
        if service == "turn_on":
            row["state"] = "on"
        elif service == "turn_off":
            row["state"] = "off"
        else:
            row["state"] = "off" if state == "on" else "on"
        if domain == "light":
            if row["state"] == "off":
                a.pop("brightness", None)
                a.pop("color_mode", None)
            else:
                a.setdefault("brightness", 255)
                a.setdefault("color_mode", "brightness")
                if "brightness_pct" in payload:
                    a["brightness"] = round(payload["brightness_pct"] * 255 / 100)
    elif service == "media_play_pause":
        row["state"] = "paused" if state in ("playing", "on") else "playing"
    elif service == "volume_set":
        a["volume_level"] = payload.get("volume_level")
    elif service in ("media_next_track", "media_previous_track"):
        a["media_position"] = 0
    elif service == "open_cover":
        row["state"] = "open"
        a["current_position"] = 100
        a["is_closed"] = False
    elif service == "close_cover":
        row["state"] = "closed"
        a["current_position"] = 0
        a["is_closed"] = True
    elif service == "stop_cover":
        row["state"] = "stopped"
    elif service == "set_temperature":
        a["temperature"] = payload.get("temperature")
    elif service == "turn_on" and domain in ("scene", "script"):
        row["state"] = "2026-11-27T18:00:00+00:00"
