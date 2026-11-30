"""Dashboard proxy for Home Assistant — Round W1 tests (docs/ANDROID.md
"Round W1", docs/API.md "Dashboard (Android kiosk, docs/ANDROID.md)").

The hub proxies the HA REST API for the Android kiosk: HA base URL + token
come from RIKO_HA_URL / RIKO_HA_TOKEN (mcp_defaults in create_app); the
token never appears in a response. The fake HA (tests/fake_ha_dashboard.py)
is built from a REAL captured GET /api/states response
(tests/fixtures/ha_states_dashboard.json, anonymised) and mirrors HA's REST
semantics (GET /api/, GET /api/states, GET /api/states/<id>,
POST /api/services/<domain>/<service> returning the changed states, 401 on
a bad token).

Covers: every route + hub-key auth, the pinned-list allowlist (403), the
per-domain action whitelist and value ranges (400), the attribute
whitelist (no entity_picture HA URL, never the token), unknown pinned
entities → unavailable, the config limit/order/persistence, the 2 s / 30 s
caches, and every error mapping (503 unconfigured / 502 unreachable /
502 HA 5xx / 502 HA 401). The picture route serves only PINNED entities of
picture-publishing domains (403 unpinned, 404 other domains), follows only
a relative /api/ entity_picture (an absolute external URL is never
fetched, so no token leaves the HA host), and caps size and content type.
"""
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fake_ha_dashboard import FAKE_TOKEN, PNG, FakeHA
from hub import dashboard as dash
from hub.server import create_app

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ha_states_dashboard.json"
HA_ROWS = json.loads(FIXTURE.read_text(encoding="utf-8"))

ROUTES = [  # (method, path) — every dashboard route, for the auth sweep
    ("get", "/api/dashboard/ha/status"),
    ("get", "/api/dashboard/ha/entities"),
    ("get", "/api/dashboard/config"),
    ("put", "/api/dashboard/config"),
    ("get", "/api/dashboard/ha/states"),
    ("post", "/api/dashboard/ha/action"),
    ("get", "/api/dashboard/ha/picture/media_player.tv"),
]


@pytest.fixture(autouse=True)
def _no_env_ha(monkeypatch):
    """HA config reaches the app only through mcp_defaults here, and the
    300 ms action settle never sleeps in tests."""
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)
    monkeypatch.setattr(dash, "ACTION_SETTLE_S", 0.0)


@pytest.fixture
def fake():
    srv = FakeHA()
    yield srv
    srv.stop()


def make_client(tmp_path, fake=None, api_key=None, token=FAKE_TOKEN):
    md = {"ha_url": fake.url, "ha_token": token} if fake is not None else {}
    return TestClient(create_app(tmp_path / "hubdata", api_key=api_key,
                                 mcp_defaults=md))


def pin(client, ids):
    r = client.put("/api/dashboard/config", json={"ha_entities": ids})
    assert r.status_code == 200, r.text
    return r


# ── auth: every dashboard route sits behind the hub key ─────────────────
def test_auth_required_on_every_dashboard_route(tmp_path, fake):
    client = make_client(tmp_path, fake, api_key="hubkey")
    bodies = {"put": {"ha_entities": []}, "post": {"entity_id": None,
                                                   "action": "toggle"}}
    for method, path in ROUTES:
        body = bodies.get(method, {})
        r = client.request(method.upper(), path, json=body)
        assert r.status_code == 401, f"{method.upper()} {path} -> {r.status_code}"
        r = client.request(method.upper(), path, json=body,
                           headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401, f"{method.upper()} {path} -> {r.status_code}"
    for method, path in ROUTES:
        r = client.request(method.upper(), path, json=bodies.get(method, {}),
                           headers={"Authorization": "Bearer hubkey"})
        assert r.status_code < 500, f"{method.upper()} {path} -> {r.status_code}"


# ── GET /api/dashboard/ha/status ────────────────────────────────────────
def test_status_unconfigured(tmp_path):
    client = make_client(tmp_path)
    r = client.get("/api/dashboard/ha/status")
    assert r.status_code == 200
    assert r.json() == {"configured": False, "reachable": False}


def test_status_reachable_and_cached_30s(tmp_path, fake, monkeypatch):
    client = make_client(tmp_path, fake)
    assert client.get("/api/dashboard/ha/status").json() == \
        {"configured": True, "reachable": True}
    assert client.get("/api/dashboard/ha/status").json()["reachable"] is True
    assert fake.hits["ping"] == 1                      # cached, not re-pinged
    monkeypatch.setattr(dash, "STATUS_TTL_S", 0.2)
    time.sleep(0.25)
    assert client.get("/api/dashboard/ha/status").json()["reachable"] is True
    assert fake.hits["ping"] == 2                      # window expired → re-ping


def test_status_unreachable_is_a_normal_state(tmp_path, fake):
    client = make_client(tmp_path, fake)
    fake.stop()
    r = client.get("/api/dashboard/ha/status")
    assert r.status_code == 200
    assert r.json() == {"configured": True, "reachable": False}


def test_status_counts_a_401_answer_as_reachable(tmp_path, fake):
    # reachable = HA ANSWERED GET /api/ within 3 s; a 401 still proves the
    # server is there (the token problem surfaces as 502 on the data routes).
    client = make_client(tmp_path, fake)
    fake.fail = "unauth"
    assert client.get("/api/dashboard/ha/status").json()["reachable"] is True


# ── GET /api/dashboard/ha/entities ──────────────────────────────────────
def test_entities_lists_allowed_domains_sorted_by_domain_then_name(tmp_path, fake):
    client = make_client(tmp_path, fake)
    r = client.get("/api/dashboard/ha/entities")
    assert r.status_code == 200
    rows = r.json()["entities"]
    # the exact sort order the spec asks for: domain, then name, then id
    assert [e["entity_id"] for e in rows] == sorted(
        (e["entity_id"] for e in HA_ROWS),
        key=lambda eid: (eid.split(".", 1)[0],
                         next(r2["attributes"]["friendly_name"] for r2 in HA_ROWS
                              if r2["entity_id"] == eid).lower(), eid))
    first = rows[0]
    assert set(first) == {"entity_id", "name", "domain", "state"}
    assert first["entity_id"] == "climate.bedroom"
    assert first["name"] == "Bedroom"                  # from attributes.friendly_name
    assert first["domain"] == "climate"
    assert first["state"] == "auto"


def test_entities_domain_filter_and_query(tmp_path, fake):
    client = make_client(tmp_path, fake)
    r = client.get("/api/dashboard/ha/entities", params={"domain": "switch"})
    assert [e["entity_id"] for e in r.json()["entities"]] == \
        ["switch.power_strip_1", "switch.power_strip_2"]
    r = client.get("/api/dashboard/ha/entities", params={"q": "lamp"})
    assert [e["entity_id"] for e in r.json()["entities"]] == \
        ["light.bedside_lamp", "light.living_room_lamp"]
    r = client.get("/api/dashboard/ha/entities", params={"domain": "automation"})
    assert r.json() == {"entities": []}                # never a listed domain


def test_entities_ha_errors(tmp_path, fake):
    client = make_client(tmp_path, fake)
    fake.fail = "http500"
    r = client.get("/api/dashboard/ha/entities")
    assert r.status_code == 502
    assert r.json()["error"] == "Home Assistant returned an error"


# ── GET/PUT /api/dashboard/config ───────────────────────────────────────
def test_config_roundtrip_keeps_order(tmp_path, fake):
    client = make_client(tmp_path, fake)
    assert client.get("/api/dashboard/config").json() == {"ha_entities": []}
    wanted = ["media_player.tv", "light.living_room_lamp", "switch.power_strip_1"]
    assert pin(client, wanted).json() == {"ha_entities": wanted}
    assert client.get("/api/dashboard/config").json() == {"ha_entities": wanted}
    # persisted: a fresh app over the same data dir sees the same list
    client2 = TestClient(create_app(tmp_path / "hubdata"))
    assert client2.get("/api/dashboard/config").json() == {"ha_entities": wanted}


def test_config_limit_48(tmp_path, fake):
    client = make_client(tmp_path, fake)
    assert pin(client, [f"switch.s{i}" for i in range(48)]).status_code == 200
    r = client.put("/api/dashboard/config",
                   json={"ha_entities": [f"switch.s{i}" for i in range(49)]})
    assert r.status_code == 400
    assert r.json()["error"] == "too many pinned entities (max 48)"


def test_config_validation_and_dedupe(tmp_path, fake):
    client = make_client(tmp_path, fake)
    for bad in ("nope", ["light"], ["Light.Lamp"], ["todo.chore"], [42],
                ["light.lamp", {"x": 1}]):
        r = client.put("/api/dashboard/config", json={"ha_entities": bad})
        assert r.status_code == 400, bad
    assert client.put("/api/dashboard/config", json={}).status_code == 400
    # duplicates collapse, first position wins
    r = pin(client, ["switch.power_strip_1", "light.bedside_lamp",
                     "switch.power_strip_1"])
    assert r.json() == {"ha_entities": ["switch.power_strip_1",
                                        "light.bedside_lamp"]}


# ── pinned tile labels (round TG1, docs/API.md "Dashboard") ───────────
def test_config_old_format_rows_still_read(tmp_path, fake):
    """A stored plain-string ha_entities list (the live pre-label shape)
    keeps working untouched: GET returns it byte-for-byte, the action
    allowlist and the tile feed read it, and a label PUT preserves it."""
    client = make_client(tmp_path, fake)
    assert pin(client, ["switch.tvplug"]).json() == {"ha_entities": ["switch.tvplug"]}
    client2 = TestClient(create_app(tmp_path / "hubdata"))   # same DB rows
    assert client2.get("/api/dashboard/config").json() == \
        {"ha_entities": ["switch.tvplug"]}
    # action allowlist still accepts the plain-string row (403 = hub-side
    # refusal; anything else got past the allowlist). An unpinned entity
    # still 403s next to it.
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "switch.tvplug", "action": "toggle"})
    assert r.status_code != 403, r.text
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "light.bedside_lamp", "action": "toggle"})
    assert r.status_code == 403
    # a mixed PUT preserves the plain string untouched
    r = client2.put("/api/dashboard/config", json={"ha_entities": [
        "switch.tvplug", {"entity_id": "light.bedside_lamp", "name": "Nook"}]})
    assert r.json() == {"ha_entities": ["switch.tvplug",
                                        {"entity_id": "light.bedside_lamp",
                                         "name": "Nook"}]}


def test_config_label_roundtrip_shape_preserved(tmp_path, fake):
    client = make_client(tmp_path, fake)
    r = pin(client, ["media_player.tv",
                     {"entity_id": "light.bedside_lamp", "name": "Bedside"},
                     {"entity_id": "switch.power_strip_1", "name": "  "}])
    # blank labels collapse back to plain strings; only a real label keeps
    # the object shape, and every entry keeps the shape it was given
    assert r.json() == {"ha_entities": [
        "media_player.tv",
        {"entity_id": "light.bedside_lamp", "name": "Bedside"},
        "switch.power_strip_1"]}
    assert client.get("/api/dashboard/config").json() == r.json()
    client2 = TestClient(create_app(tmp_path / "hubdata"))
    assert client2.get("/api/dashboard/config").json() == r.json()


def test_config_label_trim_and_length_limit(tmp_path, fake):
    client = make_client(tmp_path, fake)
    r = pin(client, [{"entity_id": "light.bedside_lamp", "name": "  TV  "}])
    assert r.json() == {"ha_entities": [
        {"entity_id": "light.bedside_lamp", "name": "TV"}]}
    ok40 = "x" * 40
    assert pin(client, [{"entity_id": "light.bedside_lamp",
                         "name": ok40}]).status_code == 200
    r = client.put("/api/dashboard/config", json={"ha_entities": [
        {"entity_id": "light.bedside_lamp", "name": "x" * 41}]})
    assert r.status_code == 400
    assert r.json()["error"] == \
        "tile label too long (max 40 chars): light.bedside_lamp"


def test_config_dedupe_across_shapes(tmp_path, fake):
    client = make_client(tmp_path, fake)
    r = pin(client, ["switch.power_strip_1",
                     {"entity_id": "switch.power_strip_1", "name": "Strip"}])
    assert r.json() == {"ha_entities": ["switch.power_strip_1"]}


def test_states_uses_label_overrides_name(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["media_player.tv",
                 {"entity_id": "light.bedside_lamp", "name": "Reading corner"},
                 {"entity_id": "light.ghost", "name": "Ghosty"}])
    rows = client.get("/api/dashboard/ha/states").json()["entities"]
    by = {e["entity_id"]: e for e in rows}
    assert by["media_player.tv"]["name"] == "TV"          # HA friendly_name
    assert by["light.bedside_lamp"]["name"] == "Reading corner"
    # a labelled entity HA doesn't know still carries the label
    assert by["light.ghost"]["state"] == "unavailable"
    assert by["light.ghost"]["name"] == "Ghosty"


# ── GET /api/dashboard/ha/states ────────────────────────────────────────
def test_states_pinned_order_and_attr_whitelist(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["media_player.tv", "light.living_room_lamp", "weather.home",
                 "climate.bedroom", "cover.bedroom_blind",
                 "sensor.next_scheduled_backup", "light.ghost"])
    r = client.get("/api/dashboard/ha/states")
    assert r.status_code == 200
    rows = r.json()["entities"]
    assert [e["entity_id"] for e in rows] == [
        "media_player.tv", "light.living_room_lamp", "weather.home",
        "climate.bedroom", "cover.bedroom_blind",
        "sensor.next_scheduled_backup", "light.ghost"]
    by = {e["entity_id"]: e for e in rows}
    # media player: the whitelist + artwork as a HUB path, never HA's
    # token-carrying proxy URL
    tv = by["media_player.tv"]
    assert tv["attrs"]["volume_level"] == 0.14
    assert tv["attrs"]["entity_picture"] == "/api/dashboard/ha/picture/media_player.tv"
    assert not {"source_list", "is_volume_muted", "app_id", "source",
                "supported_features"} & tv["attrs"].keys()
    # light: brightness/color_mode only
    assert by["light.living_room_lamp"]["attrs"] == \
        {"brightness": 255, "color_mode": "color_temp"}
    # weather / climate / cover / sensor whitelists
    assert by["weather.home"]["attrs"] == \
        {"temperature": 3.2, "temperature_unit": "°C", "humidity": 94}
    assert by["climate.bedroom"]["attrs"] == \
        {"current_temperature": 11.0, "temperature": None, "hvac_action": "off"}
    assert by["cover.bedroom_blind"]["attrs"] == {"current_position": 0}
    assert by["sensor.next_scheduled_backup"]["attrs"] == \
        {"device_class": "timestamp"}
    # HA doesn't know a pinned entity → unavailable tile, empty attrs
    assert by["light.ghost"] == {"entity_id": "light.ghost", "name": "light.ghost",
                                 "domain": "light", "state": "unavailable",
                                 "attrs": {}}
    assert by["media_player.tv"]["name"] == "TV"       # friendly_name, top level


def test_states_never_leaks_token_or_ha_media_url(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["media_player.tv", "media_player.bedroom_tv"])
    body = client.get("/api/dashboard/ha/states").text
    assert FAKE_TOKEN not in body
    assert "token=" not in body
    assert "media_player_proxy" not in body            # no HA URL at all


def test_states_cached_2s_and_shared_with_entities(tmp_path, fake, monkeypatch):
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    assert fake.hits["states"] == 0                    # PUT pinned → cache drop
    client.get("/api/dashboard/ha/states")
    client.get("/api/dashboard/ha/states")
    client.get("/api/dashboard/ha/entities")           # same cached snapshot
    assert fake.hits["states"] == 1
    monkeypatch.setattr(dash, "STATES_TTL_S", 0.2)
    time.sleep(0.25)
    client.get("/api/dashboard/ha/states")
    assert fake.hits["states"] == 2
    # re-pinning invalidates so the tiles react at once
    pin(client, ["switch.power_strip_1"])
    client.get("/api/dashboard/ha/states")
    assert fake.hits["states"] == 3


def test_states_empty_pin_list_is_empty(tmp_path, fake):
    client = make_client(tmp_path, fake)
    assert client.get("/api/dashboard/ha/states").json() == {"entities": []}


# ── POST /api/dashboard/ha/action ───────────────────────────────────────
def test_action_toggle_updates_state(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "light.living_room_lamp", "action": "toggle"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["state"]["state"] == "off"             # re-read after the call
    assert "brightness" not in body["state"]["attrs"]
    assert fake.find("light.living_room_lamp")["state"] == "off"
    # and the tile feed (cache was dropped) sees it too
    assert client.get("/api/dashboard/ha/states").json()["entities"][0]["state"] == "off"


def test_action_light_brightness_maps_to_pct(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "light.living_room_lamp",
                          "action": "brightness", "value": 40})
    assert r.status_code == 200
    assert r.json()["state"]["attrs"]["brightness"] == round(40 * 255 / 100)
    for bad in (101, -1, "x", None):
        r = client.post("/api/dashboard/ha/action",
                        json={"entity_id": "light.living_room_lamp",
                              "action": "brightness", "value": bad})
        assert r.status_code == 400, bad
    assert fake.hits["service"] == 1                   # 400s never reach HA


def test_action_media_volume_maps_to_level(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["media_player.tv"])
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "media_player.tv",
                          "action": "volume_set", "value": 75})
    assert r.status_code == 200
    assert fake.find("media_player.tv")["attributes"]["volume_level"] == 0.75
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "media_player.tv",
                          "action": "volume_set", "value": 150})
    assert r.status_code == 400
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "media_player.tv", "action": "turn_on"})
    assert r.status_code == 400                        # power is not whitelisted
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "media_player.tv", "action": "media_play_pause"})
    assert r.json()["state"]["state"] == "paused"


def test_action_climate_within_five_of_current_target(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["climate.bedroom"])
    # fixture target is null → no reference point, first set is allowed
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "climate.bedroom",
                          "action": "set_temperature", "value": 20})
    assert r.status_code == 200
    assert fake.find("climate.bedroom")["attributes"]["temperature"] == 20
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "climate.bedroom",
                          "action": "set_temperature", "value": 26})
    assert r.status_code == 400                        # 20 + 6 is too far
    assert "within 5" in r.json()["error"]
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "climate.bedroom",
                          "action": "set_temperature", "value": 25})
    assert r.status_code == 200                        # exactly +5 is allowed
    assert fake.hits["service"] == 2                   # the 400 never reached HA


def test_action_allowlist_unpinned_is_403(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "switch.power_strip_1", "action": "toggle"})
    assert r.status_code == 403
    assert r.json()["error"] == "Entity is not pinned to the dashboard"
    assert fake.hits["service"] == 0                   # allowlist checked first


def test_action_per_domain_whitelist(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["sensor.backup_manager_state", "scene.movie_night",
                 "cover.bedroom_blind"])
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "sensor.backup_manager_state",
                          "action": "toggle"})
    assert r.status_code == 400
    assert r.json()["error"] == "action not allowed for this entity"
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "scene.movie_night", "action": "toggle"})
    assert r.status_code == 400                        # scenes only turn_on
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "scene.movie_night", "action": "turn_on"})
    assert r.status_code == 200
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "cover.bedroom_blind", "action": "open_cover"})
    assert r.json()["state"]["state"] == "open"
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "cover.bedroom_blind", "action": "close_cover"})
    assert r.json()["state"]["attrs"]["current_position"] == 0


def test_action_bad_bodies(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    r = client.post("/api/dashboard/ha/action", content=b"nope",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert client.post("/api/dashboard/ha/action", json=["list"]).status_code == 400
    assert client.post("/api/dashboard/ha/action",
                       json={"action": "toggle"}).status_code == 400
    assert client.post("/api/dashboard/ha/action",
                       json={"entity_id": "Light.Lamp", "action": "toggle"}
                       ).status_code == 400
    assert client.post("/api/dashboard/ha/action",
                       json={"entity_id": "light.living_room_lamp",
                             "action": 5}).status_code == 400


def test_action_ha_4xx_maps_to_502(tmp_path, fake):
    # the fixture's light.bedside_lamp is `unavailable`; HA refuses services
    # on unavailable entities with a 400 — the client sees our plain 502.
    client = make_client(tmp_path, fake)
    pin(client, ["light.bedside_lamp"])
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "light.bedside_lamp", "action": "toggle"})
    assert r.status_code == 502
    assert r.json()["error"] == "Home Assistant returned an error"


# ── HA-side error mapping on every HA-touching route ───────────────────
def test_unconfigured_is_503_everywhere(tmp_path):
    client = make_client(tmp_path)
    pin(client, ["light.living_room_lamp", "media_player.tv"])   # pure-hub
    assert client.get("/api/dashboard/ha/entities").status_code == 503
    assert client.get("/api/dashboard/ha/states").status_code == 503
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "light.living_room_lamp", "action": "toggle"})
    assert r.status_code == 503
    assert client.get("/api/dashboard/ha/picture/media_player.tv").status_code == 503
    for route in ("/api/dashboard/ha/entities", "/api/dashboard/ha/states",
                  "/api/dashboard/ha/picture/media_player.tv"):
        assert client.get(route).json()["error"] == \
            "Home Assistant is not configured on the hub"


def test_unreachable_is_502(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    fake.stop()
    r = client.get("/api/dashboard/ha/states")
    assert r.status_code == 502
    assert r.json()["error"] == "Home Assistant is unreachable"
    r = client.post("/api/dashboard/ha/action",
                    json={"entity_id": "light.living_room_lamp", "action": "toggle"})
    assert r.status_code == 502
    assert r.json()["error"] == "Home Assistant is unreachable"


def test_ha_401_is_502_and_never_mentions_the_token(tmp_path, fake):
    client = make_client(tmp_path, fake, token="stale-token")
    pin(client, ["light.living_room_lamp", "media_player.tv"])
    for r in (client.get("/api/dashboard/ha/entities"),
              client.get("/api/dashboard/ha/states"),
              client.get("/api/dashboard/ha/picture/media_player.tv"),
              client.post("/api/dashboard/ha/action",
                          json={"entity_id": "light.living_room_lamp",
                                "action": "toggle"})):
        assert r.status_code == 502, r.text
        assert r.json()["error"] == "Home Assistant rejected the hub's token"
        assert FAKE_TOKEN not in r.text
        assert "stale-token" not in r.text


# ── GET /api/dashboard/ha/picture/{entity_id} ───────────────────────────
def test_picture_serves_only_pinned_picture_domains(tmp_path, fake):
    # any hub-key holder could previously pull ANY entity's entity_picture
    # through here (camera.* snapshots, person.* avatars); the route now
    # mirrors the action route's allowlist.
    client = make_client(tmp_path, fake)
    pin(client, ["light.living_room_lamp"])
    r = client.get("/api/dashboard/ha/picture/media_player.tv")   # unpinned
    assert r.status_code == 403
    assert r.json()["error"] == "Entity is not pinned to the dashboard"
    r = client.get("/api/dashboard/ha/picture/light.living_room_lamp")
    assert r.status_code == 404         # pinned, but lights publish no picture
    assert fake.hits["picture"] == 0 and fake.hits["state_one"] == 0
    assert client.get("/api/dashboard/ha/picture/nope").status_code == 400


def test_picture_proxies_relative_artwork_with_auth(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["media_player.tv", "media_player.ghost"])
    r = client.get("/api/dashboard/ha/picture/media_player.tv")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG")
    assert FAKE_TOKEN not in r.text
    # the fake only answers the HA token — it saw the Authorization header
    assert any(p.startswith("/api/media_player_proxy/media_player.tv")
               and auth == f"Bearer {FAKE_TOKEN}"
               for _m, p, auth in fake.requests)
    # a pinned media player HA doesn't know → 404, no picture fetch
    assert client.get(
        "/api/dashboard/ha/picture/media_player.ghost").status_code == 404
    assert fake.hits["picture"] == 1


def test_picture_absolute_external_url_is_never_fetched(tmp_path, fake):
    # HA artwork can be an absolute URL to ANOTHER host; fetching that with
    # the HA token would leak it (SSRF), so the tile omits the picture and
    # the picture route 404s without any outbound request.
    external = FakeHA()                       # a different host (port)
    try:
        client = make_client(tmp_path, fake)
        fake.find("media_player.bedroom_tv")["attributes"][
            "entity_picture"] = external.url + "/cover.png"
        pin(client, ["media_player.tv", "media_player.bedroom_tv"])
        rows = {e["entity_id"]: e for e in
                client.get("/api/dashboard/ha/states").json()["entities"]}
        assert rows["media_player.tv"]["attrs"]["entity_picture"] == \
            "/api/dashboard/ha/picture/media_player.tv"
        assert "entity_picture" not in rows["media_player.bedroom_tv"]["attrs"]
        assert client.get("/api/dashboard/ha/picture/media_player.bedroom_tv"
                          ).status_code == 404
        assert external.requests == []        # no request, token or not
        assert fake.hits["picture"] == 0
    finally:
        external.stop()


def test_picture_rejects_oversized_or_non_image(tmp_path, fake):
    client = make_client(tmp_path, fake)
    pin(client, ["media_player.tv"])
    fake.picture_bytes = PNG + b"x" * dash.MAX_PICTURE_BYTES      # over cap
    r = client.get("/api/dashboard/ha/picture/media_player.tv")
    assert r.status_code == 502
    assert r.json()["error"] == "Home Assistant did not return an image"
    fake.picture_bytes, fake.picture_ctype = PNG, "text/plain"    # not image/*
    assert client.get(
        "/api/dashboard/ha/picture/media_player.tv").status_code == 502
