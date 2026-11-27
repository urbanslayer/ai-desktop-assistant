"""Dashboard proxy for Home Assistant (docs/ANDROID.md Round W1, docs/API.md
"Dashboard (Android kiosk, docs/ANDROID.md)").

The Android kiosk never sees the HA token: every dashboard tile call goes
through the hub, which talks to the HA REST API with RIKO_HA_URL /
RIKO_HA_TOKEN (the HA base URL and a long-lived access token). This module
owns the outbound calls (GET /api/, GET /api/states, GET /api/states/<id>,
POST /api/services/<domain>/<service>), the small caches the kiosk polling
needs, the pinned-list action allowlist and the per-domain attribute
whitelist. The token NEVER appears in a response body, a log line or an
exception message — requests exceptions carry the URL only, and the token
travels in a header; the HA media-proxy URL carries its own short-lived
token, which is why entity_picture is re-published as a hub path.

The route handlers live in hub/server.py; they map the HaError subclasses
raised here to the plain documented error bodies.
"""
import logging
import threading
import time

import requests

log = logging.getLogger("riko.hub.dashboard")

# Caches (module attributes so tests can shrink the windows).
STATUS_TTL_S = 30.0        # GET /api/dashboard/ha/status reachability
STATES_TTL_S = 2.0         # one GET /api/states feeds entities + pinned states
HA_PING_TIMEOUT_S = 3.0    # spec: reachable = answered within 3 s
HA_TIMEOUT_S = 8.0         # every other HA call
ACTION_SETTLE_S = 0.3      # re-read delay after a service call

MAX_PINNED = 48

# domains the dashboard may list/pin (docs/ANDROID.md Round W1)
LISTABLE_DOMAINS = frozenset((
    "light", "switch", "fan", "input_boolean", "scene", "script",
    "media_player", "cover", "climate", "sensor", "binary_sensor", "weather",
))

# per-domain attribute whitelist for the tile feed (entity_picture is added
# for media players as a hub-proxied path, never HA's token-carrying URL)
ATTR_WHITELIST = {
    "light": ("brightness", "color_mode"),
    "media_player": ("media_title", "media_artist", "volume_level"),
    "cover": ("current_position",),
    "climate": ("current_temperature", "temperature", "hvac_action"),
    "sensor": ("unit_of_measurement", "device_class"),
    "binary_sensor": ("device_class",),
    "weather": ("temperature", "temperature_unit", "humidity"),
}

# allowed dashboard action -> (HA service, value handling) per domain
# (value handling: None = no value, "brightness"/"volume" = 0..100, "climate" = target ±5)
DOMAIN_ACTIONS = {
    "light": {"toggle": ("toggle", None), "turn_on": ("turn_on", None),
              "turn_off": ("turn_off", None), "brightness": ("turn_on", "brightness")},
    "switch": {"toggle": ("toggle", None), "turn_on": ("turn_on", None),
               "turn_off": ("turn_off", None)},
    "fan": {"toggle": ("toggle", None), "turn_on": ("turn_on", None),
            "turn_off": ("turn_off", None)},
    "input_boolean": {"toggle": ("toggle", None), "turn_on": ("turn_on", None),
                      "turn_off": ("turn_off", None)},
    "scene": {"turn_on": ("turn_on", None)},
    "script": {"turn_on": ("turn_on", None)},
    "media_player": {"media_play_pause": ("media_play_pause", None),
                     "media_next_track": ("media_next_track", None),
                     "media_previous_track": ("media_previous_track", None),
                     "volume_set": ("volume_set", "volume")},
    "cover": {"open_cover": ("open_cover", None), "close_cover": ("close_cover", None),
              "stop_cover": ("stop_cover", None)},
    "climate": {"set_temperature": ("set_temperature", "climate")},
}


# ── errors (status + the exact plain message the route returns) ─────────
class HaError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class HaNotConfigured(HaError):
    def __init__(self):
        super().__init__(503, "Home Assistant is not configured on the hub")


class HaUnreachable(HaError):
    def __init__(self):
        super().__init__(502, "Home Assistant is unreachable")


class HaUnauthorized(HaError):
    def __init__(self):
        super().__init__(502, "Home Assistant rejected the hub's token")


class HaUpstream(HaError):
    def __init__(self):
        # HA answered 4xx (not 401/404) or 5xx; no HA body is forwarded, so
        # nothing here can leak a URL or a token.
        super().__init__(502, "Home Assistant returned an error")


class HaNotFound(HaError):
    def __init__(self):
        super().__init__(404, "Home Assistant does not know this entity")


# ── value rules for whitelisted actions ─────────────────────────────────
def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def build_action(domain: str, action: str, value, current_target=None):
    """Validate a dashboard action against the domain whitelist.

    Returns (ha_service, extra_payload). Raises ValueError (route → 400)
    for a disallowed action, a missing/out-of-range value, or a climate
    target more than CLIMATE_SLIDE away from the current target.
    """
    spec = DOMAIN_ACTIONS.get(domain, {}).get(action)
    if spec is None:
        raise ValueError("action not allowed for this entity")
    service, kind = spec
    if kind is None:
        return service, {}
    num = _number(value)
    if num is None:
        raise ValueError("this action needs a numeric value")
    if kind == "brightness":
        if not 0 <= num <= 100:
            raise ValueError("value must be between 0 and 100")
        return service, {"brightness_pct": num}
    if kind == "volume":
        if not 0 <= num <= 100:
            raise ValueError("value must be between 0 and 100")
        return service, {"volume_level": round(num / 100.0, 3)}
    if kind == "climate":
        target = _number(current_target)
        if target is not None and abs(num - target) > CLIMATE_SLIDE:
            raise ValueError(f"value must be within {CLIMATE_SLIDE:g} of the "
                             "current target temperature")
        return service, {"temperature": num}
    return service, {}


CLIMATE_SLIDE = 5


# ── tile shaping ────────────────────────────────────────────────────────
def entity_name(row: dict) -> str:
    attrs = row.get("attributes") or {}
    return str(attrs.get("friendly_name") or row.get("entity_id") or "")


def entity_item(row: dict, picture_path: str | None = None) -> dict:
    """Shape one HA state object into a dashboard tile item."""
    eid = str(row.get("entity_id") or "")
    domain = eid.split(".", 1)[0]
    attrs = row.get("attributes") or {}
    out_attrs = {}
    for key in ATTR_WHITELIST.get(domain, ()):
        if key in attrs:
            out_attrs[key] = attrs[key]
    if domain == "media_player" and attrs.get("entity_picture") and picture_path:
        out_attrs["entity_picture"] = picture_path
    return {"entity_id": eid, "name": entity_name(row), "domain": domain,
            "state": str(row.get("state", "unknown")), "attrs": out_attrs}


def unavailable_item(entity_id: str) -> dict:
    domain = entity_id.split(".", 1)[0]
    return {"entity_id": entity_id, "name": entity_id, "domain": domain,
            "state": "unavailable", "attrs": {}}


def picture_path(entity_id: str) -> str:
    """The hub-proxied artwork path (HA's own URL carries a token)."""
    return f"/api/dashboard/ha/picture/{entity_id}"


# ── the outbound client ─────────────────────────────────────────────────
class HaDashboard:
    """Blocking HA REST client with the dashboard's caches. All methods are
    thread-safe; the hub runs them in FastAPI's threadpool."""

    def __init__(self, ha_url: str = "", ha_token: str = ""):
        self.base = str(ha_url or "").strip().rstrip("/")
        self.token = str(ha_token or "").strip()
        self._lock = threading.Lock()
        self._status = None    # (monotonic, reachable)
        self._states = None    # (monotonic, [raw state objects])

    @property
    def configured(self) -> bool:
        return bool(self.base and self.token)

    def _require_configured(self):
        if not self.configured:
            raise HaNotConfigured()

    def invalidate_states(self) -> None:
        with self._lock:
            self._states = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    def _request(self, method: str, path: str, json_body=None,
                 timeout: float = HA_TIMEOUT_S, ok404: bool = False):
        """One HA call → Response. Never raises for HA-side failures with a
        message that could contain the token (requests exceptions carry the
        URL only; the token is a header, and the URL holds none)."""
        self._require_configured()
        try:
            r = requests.request(method, self.base + path, json=json_body,
                                 headers=self._headers(), timeout=timeout)
        except requests.RequestException as exc:
            log.info("dashboard HA %s %s failed: %s", method, path,
                     exc.__class__.__name__)   # class name only, never str(url+auth)
            raise HaUnreachable() from None
        if r.status_code == 401:
            raise HaUnauthorized()
        if r.status_code == 404:
            if ok404:
                return None
            raise HaNotFound()
        if not r.ok:
            log.info("dashboard HA %s %s -> HTTP %d", method, path, r.status_code)
            raise HaUpstream()
        return r

    # GET /api/ — any HTTP answer within the budget counts as reachable
    # (a 401 still proves the server is there; routes report that via 502s).
    def ping(self) -> bool:
        if not self.configured:
            return False
        try:
            requests.get(self.base + "/api/", headers=self._headers(),
                         timeout=HA_PING_TIMEOUT_S)
            return True
        except requests.RequestException:
            return False

    def status(self) -> dict:
        if not self.configured:
            return {"configured": False, "reachable": False}
        now = time.monotonic()
        with self._lock:
            if self._status and now - self._status[0] < STATUS_TTL_S:
                return {"configured": True, "reachable": self._status[1]}
        reachable = self.ping()
        with self._lock:
            self._status = (time.monotonic(), reachable)
        return {"configured": True, "reachable": reachable}

    def states(self) -> list:
        """All entity state objects (cached STATES_TTL_S; a PUT of the pin
        list invalidates so the tiles react at once)."""
        self._require_configured()
        now = time.monotonic()
        with self._lock:
            if self._states and now - self._states[0] < STATES_TTL_S:
                return self._states[1]
        r = self._request("GET", "/api/states")
        try:
            rows = r.json()
        except ValueError:
            raise HaUpstream() from None
        if not isinstance(rows, list):
            raise HaUpstream()
        with self._lock:
            self._states = (time.monotonic(), rows)
        return rows

    def state(self, entity_id: str):
        """One entity's state object, or None when HA doesn't know it.
        (Raises HaNotConfigured/HaUnauthorized/HaUnreachable otherwise.)"""
        r = self._request("GET", f"/api/states/{entity_id}", ok404=True)
        return None if r is None else r.json()

    def call_service(self, domain: str, service: str, payload: dict) -> None:
        self._request("POST", f"/api/services/{domain}/{service}", json_body=payload)

    def picture(self, entity_id: str):
        """(bytes, content_type) of the media artwork, or None if unknown."""
        r = self._request("GET", f"/api/media_player_proxy/{entity_id}", ok404=True)
        if r is None:
            return None
        return r.content, r.headers.get("Content-Type", "application/octet-stream")
