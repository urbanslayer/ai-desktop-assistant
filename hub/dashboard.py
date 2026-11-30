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
token, which is why entity_picture is re-published as a hub path — for
PINNED media players only, and only when HA's entity_picture is a relative
/api/ path (an absolute artwork URL is never fetched, so the token can
never leave the HA host).

The route handlers live in hub/server.py; they map the HaError subclasses
raised here to the plain documented error bodies.
"""
import logging
import re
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

# Pinned tile entries (`ha_entities` in the dashboard config) are either a
# plain entity_id string (the original shape — stored rows keep working
# untouched) or {"entity_id": "...", "name": "TV"} where `name` is an
# optional owner label: blank means Home Assistant's own friendly_name.
LABEL_MAX = 40
ENTITY_RE = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


def entry_id(entry) -> str:
    """entity_id of a pinned entry in either shape ('' when unusable)."""
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return str(entry.get("entity_id") or "")
    return ""


def entry_label(entry) -> str:
    """Optional tile label ('' = show HA's friendly_name). Trimmed and
    capped on read too, so rows saved by any older/other writer stay sane."""
    if isinstance(entry, dict):
        return str(entry.get("name") or "").strip()[:LABEL_MAX]
    return ""


def normalize_pinned(raw) -> list:
    """Validate one PUT `ha_entities` list and normalize it for storage.
    Shape-preserving: an entry PUT as a plain string stays a plain string
    (blank labels included), only an entry that carries a label is stored
    as {"entity_id", "name"} — so old rows and old clients round-trip
    unchanged. Dedupes by entity_id, first position wins; raises
    ValueError with the owner-facing message."""
    if not isinstance(raw, list):
        raise ValueError("ha_entities must be a list of entity ids")
    clean: list = []
    for ent in raw:
        eid = entry_id(ent)
        if not ENTITY_RE.fullmatch(eid):
            raise ValueError("ha_entities must be a list of entity ids")
        if eid.split(".", 1)[0] not in LISTABLE_DOMAINS:
            raise ValueError(f"entity domain not allowed on the dashboard: {eid}")
        label = str(ent.get("name") or "").strip() if isinstance(ent, dict) else ""
        if len(label) > LABEL_MAX:
            raise ValueError(f"tile label too long (max {LABEL_MAX} chars): {eid}")
        if any(entry_id(c) == eid for c in clean):
            continue                          # dedupe, first position wins
        clean.append({"entity_id": eid, "name": label} if label else eid)
    if len(clean) > MAX_PINNED:
        raise ValueError(f"too many pinned entities (max {MAX_PINNED})")
    return clean

# domains the dashboard may list/pin (docs/ANDROID.md Round W1)
LISTABLE_DOMAINS = frozenset((
    "light", "switch", "fan", "input_boolean", "scene", "script",
    "media_player", "cover", "climate", "sensor", "binary_sensor", "weather",
))

# domains whose whitelisted attrs publish a proxied picture path — the
# picture route serves ONLY pinned entities of these domains (an entity may
# carry an entity_picture on ANY domain: camera.* snapshots, person.*
# avatars — those must not reach the dashboard proxy)
PICTURE_DOMAINS = frozenset(("media_player",))

MAX_PICTURE_BYTES = 2 * 1024 * 1024   # hard cap on proxied artwork

# per-domain attribute whitelist for the tile feed (entity_picture is added
# for media players as a hub-proxied path, never HA's token-carrying URL,
# and only when HA's own entity_picture is a RELATIVE /api/ path)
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


class HaBadPicture(HaError):
    def __init__(self):
        # upstream artwork over MAX_PICTURE_BYTES, not image/*, or a redirect
        # (a redirect could leave the HA host — the proxy never follows them)
        super().__init__(502, "Home Assistant did not return an image")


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
    if picture_path and domain in PICTURE_DOMAINS and relative_picture(attrs):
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


def relative_picture(attrs: dict) -> str | None:
    """HA's entity_picture only when it is a RELATIVE /api/... path. An
    absolute http(s) URL can point at another host (external artwork);
    fetching that with the HA token could leak it, so it is never proxied
    and the tile simply carries no picture."""
    pic = (attrs or {}).get("entity_picture")
    if isinstance(pic, str) and pic.startswith("/api/"):
        return pic
    return None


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

    def fetch_picture(self, picture: str):
        """(bytes, content_type) for a RELATIVE HA picture path (an entity's
        entity_picture). Only /api/... paths are ever requested — an
        absolute URL to another host is never fetched with the HA token.
        The answer is capped at MAX_PICTURE_BYTES and must be image/*;
        oversized / non-image / redirecting answers raise HaBadPicture.
        Returns None when HA 404s the path."""
        self._require_configured()
        if not picture.startswith("/api/"):
            raise HaBadPicture()
        try:
            r = requests.get(self.base + picture, headers=self._headers(),
                             timeout=HA_TIMEOUT_S, stream=True,
                             allow_redirects=False)
        except requests.RequestException as exc:
            log.info("dashboard HA picture failed: %s",
                     exc.__class__.__name__)   # never str(url): the path
            raise HaUnreachable() from None   # carries HA's media token
        try:
            if r.status_code in (301, 302, 303, 307, 308):
                raise HaBadPicture()          # a redirect could leave the HA host
            if r.status_code == 401:
                raise HaUnauthorized()
            if r.status_code == 404:
                return None
            if not r.ok:
                log.info("dashboard HA picture -> HTTP %d", r.status_code)
                raise HaUpstream()
            ctype = str(r.headers.get("Content-Type") or "").split(";", 1)[0]
            ctype = ctype.strip().lower()
            if not ctype.startswith("image/"):
                log.info("dashboard HA picture -> content-type %.60r", ctype)
                raise HaBadPicture()
            chunks, total = [], 0
            for chunk in r.iter_content(64 * 1024):
                total += len(chunk)
                if total > MAX_PICTURE_BYTES:
                    log.info("dashboard HA picture -> over %d bytes",
                             MAX_PICTURE_BYTES)
                    raise HaBadPicture()
                chunks.append(chunk)
            return b"".join(chunks), ctype
        finally:
            r.close()
