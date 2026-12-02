"""CB1 context-budget tests (docs/CONTEXT_BUDGET.md round CB1).

Pins the always-set (hub core + HA meta) tool-array chars, the
TypeScript-signature discovery meta-tool `find_tools` with its append-only
per-turn offer hook (the ONE sanctioned toolloop edit), the semantic gate
floor (0.60) with its calibration separation, and the executor-side
defaults for every advertised parameter CB1 dropped.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import hub.mcpmanager as mcpmanager
import hub.tool_gate as tool_gate
from hub.server import create_app
from test_hub_tool_gating import _APPS
from test_hub_tools import ScriptedLLM
from fastapi.testclient import TestClient

# The 21 raw Home Assistant tools the meta pack maps onto (same list the
# CB1 measurement script used for the 13-spec baseline).
RAW_HA = [
    "homeassistant__GetLiveContext", "intent__HassTurnOn", "intent__HassTurnOff",
    "light__HassLightSet", "climate__HassClimateSetTemperature",
    "intent__HassSetPosition", "intent__HassStopMoving",
    "intent__HassCancelAllTimers", "assist_satellite__HassBroadcast",
    "llm__GetDateTime", "system_health__get_system_info",
    "config__get_config_entries", "config__reload_config_entry",
    "config__search_integrations", "search__search",
    "homeassistant__search_actions", "homeassistant__call_action",
    "homeassistant__render_template", "history__get_history",
    "system_log__get_entries", "hassio__get_logs",
]


@pytest.fixture(autouse=True)
def _apps_teardown():
    yield
    while _APPS:
        try:
            _APPS.pop().state.mcp.shutdown()
        except Exception:
            pass


def _hub(tmp_path, steps=None, embedder=None):
    """A hub with the HA meta pack installed (21 raw tools, expose=meta
    default), Spotify configured, and a scripted LLM; no other MCP packs."""
    llm = ScriptedLLM(steps or [{"content": "ok"}])
    app = create_app(
        Path(tmp_path) / "hubdata",
        llm_defaults={"base_url": llm.base_url, "model": "auto"},
        tools_defaults={"searxng_url": "http://127.0.0.1:9"},
        spotify_defaults={"enabled": True, "client_id": "cid"},
        embedder=embedder)
    _APPS.append(app)
    client = TestClient(app)
    r = client.put("/api/settings", json={"mcp": {"servers": [
        {"name": "homeassistant", "transport": "http", "enabled": True,
         "url": "http://127.0.0.1:1/mcp"}]}})
    assert r.status_code == 200, r.text
    rt = mcpmanager._Runtime({"name": "homeassistant", "transport": "http",
                              "enabled": True, "url": "http://127.0.0.1:1/mcp"})
    rt.tools = [{"name": t,
                 "model_name": mcpmanager.model_tool_name("homeassistant", t),
                 "description": f"raw ha tool {t}",
                 "input_schema": {"type": "object", "properties": {}},
                 "risk": "read"} for t in RAW_HA]
    rt.state = "ready"
    app.state.mcp._servers["homeassistant"] = rt
    return client, llm


def _chat(client, llm, text, source="cb1-dev"):
    r = client.post("/api/chat", json={"text": text, "source": source})
    assert r.status_code == 200, r.text
    return r.json(), llm.chat_requests


class FakeEmb:
    """Deterministic toy embedder for the semantic-gate tests: every text
    maps to a one-hot bag over {music, animation, noise}; cosine is then 1.0
    for same-topic pairs and 0.0 across topics — the same separation the
    calibrated real bge pairs showed (relevant >= 0.62, irrelevant <= 0.59)."""

    MUSIC = {"music", "song", "jazz", "playlist", "album", "artist", "spotify",
             "tidal", "listen", "radio", "play", "singer", "audio", "track"}
    ANIM = {"animation", "dance", "avatar", "emote", "gesture", "pose",
            "animated", "moves", "spin", "wiggle", "character"}

    def _v(self, text):
        words = {w.strip(".,—-!?\"'()").lower()
                 for w in str(text).replace("—", " ").split()}
        if words & self.MUSIC:
            return [1.0, 0.0, 0.0]
        if words & self.ANIM:
            return [0.0, 1.0, 0.0]
        return [0.0, 0.0, 1.0]

    def embed(self, texts):
        return [self._v(t) for t in texts]

    def embed_one(self, text):
        return self._v(text)


# ── pinned budget ───────────────────────────────────────────────────────────

def test_always_set_specs_pinned_under_budget(tmp_path):
    """hub core + the always-on HA meta duo (the admin trio is CB1-gated)
    fit the budget: baseline 8560 chars for the always-set 13, pinned
    <= 5100 (measured 5011 here, find_tools included)."""
    client, _ = _hub(tmp_path)
    b = client.get("/api/prompt/breakdown").json()
    packs = b["tools"]["by_pack"]
    chars = (packs["hub:core"]["chars"]
             + packs["mcp:homeassistant:meta"]["chars"])
    assert chars <= 5100, f"always-set tool specs: {chars} chars"
    # core = the 8 originals + find_tools; meta base = state + control
    assert packs["hub:core"]["tools"] == 9
    assert packs["mcp:homeassistant:meta"]["tools"] == 2


def test_ha_admin_pack_gates_and_reopens(tmp_path):
    """CB1: ha_history/ha_logs/ha_admin leave the base array, rejoin turns
    about logs/history/admin, and stay findable meanwhile."""
    client, llm = _hub(tmp_path)
    _chat(client, llm, "hello")
    names = [t["function"]["name"] for t in llm.chat_requests[-1]["tools"]]
    assert {"ha_state", "ha_control"} <= set(names)
    assert not {"ha_history", "ha_logs", "ha_admin"} & set(names)
    # findable meanwhile: the discovery index carries the trio
    assert "ha_logs" in tool_gate.search_index()
    b = client.get("/api/prompt/breakdown",
                   params={"text": "what time is it"}).json()
    packs = {p["server"]: p for p in b["mcp_gating"]["packs"]}
    assert packs["hub:ha_admin"]["offered"] is False
    # a logs turn reopens the trio (appended at the end, prefix untouched)
    _chat(client, llm, "check the home assistant error logs")
    names2 = [t["function"]["name"] for t in llm.chat_requests[-1]["tools"]]
    assert {"ha_logs", "ha_admin"} <= set(names2)
    assert names2[:len(names)] == names


def test_turn_specs_keep_the_models_info(tmp_path):
    """Trimming kept everything the model needs to CALL the always-set
    tools: enum values, the timer time format, the weather caps. (The pose
    cookbook lives in the gated animation group — checked below.)"""
    client, llm = _hub(tmp_path)
    _chat(client, llm, "hello")
    by_name = {t["function"]["name"]: t["function"]
               for t in llm.chat_requests[-1]["tools"]}
    timer = json.dumps(by_name["timer"], ensure_ascii=False)
    assert "RFC 3339" in timer
    assert "chat.user_message" in timer      # cancel_on enum values kept
    ha_control = json.dumps(by_name["ha_control"], ensure_ascii=False)
    for verb in ("on", "off", "toggle", "broadcast", "set_light",
                 "set_temperature"):
        assert verb in ha_control
    weather = json.dumps(by_name["weather"], ensure_ascii=False)
    assert "hourly" in weather and "7" in weather


# ── find_tools: always offered, TS signatures, append-only hook ────────────

def test_find_tools_always_offered_last_in_core(tmp_path):
    client, llm = _hub(tmp_path)
    _chat(client, llm, "hello")
    names = [t["function"]["name"] for t in llm.chat_requests[-1]["tools"]]
    assert "find_tools" in names
    core = [n for n in names if n in tool_gate.HUB_CORE_TOOLS]
    assert core[-1] == "find_tools"       # deterministic core order kept
    assert names.index("ha_state") > names.index("find_tools")


def test_find_tools_signature_format():
    """Compact TypeScript-style signatures; the gated-group specs keep the
    measured pose cookbook for the real offer."""
    import hub.tools.animation_tools as animation_tools
    from hub.tools import spotify_tools
    params = dict(spotify_tools.SPECS and
                  [s for s in spotify_tools.SPECS if s[0] == "spotify_play"][0][2])
    desc = spotify_tools.DESCRIPTIONS["spotify_play"]
    sig = tool_gate.signature("spotify_play",
                              {"description": desc, "parameters": params})
    assert sig.startswith("spotify_play(")
    assert 'kind?: "track"|"album"|"playlist"|"artist"' in sig
    assert sig.endswith("— Play music on Spotify: query is a song, artist, "
                        "album or playlist name (or 'some <mood>'-style)") \
        or "— Play music on Spotify" in sig
    # the cookbook survives in the gated animation group's real description
    anim_desc = animation_tools.animation_meta()["create_animation"][0]
    assert "COOKBOOK" in anim_desc


def test_find_tools_appends_and_next_array_is_prefix_plus(tmp_path):
    """Contract: query 'play a song' returns the spotify_play signature, and
    the NEXT step's tools array = previous array + appended specs at the
    END (prefix byte-identical)."""
    client, llm = _hub(tmp_path)
    llm.steps = [
        {"tool_calls": [{"id": "c1", "name": "find_tools",
                         "arguments": json.dumps({"query": "play a song"})}]},
        {"content": "playing that for you right now!"},
    ]
    # gate text WITHOUT any music trigger word -> music gated out this turn
    _reply, reqs = _chat(client, llm, "strike a pose for me later")
    assert len(reqs) == 2
    first, second = reqs[0]["tools"], reqs[1]["tools"]
    names_first = [t["function"]["name"] for t in first]
    assert "spotify_play" not in names_first
    names_second = [t["function"]["name"] for t in second]
    assert second[:len(first)] == first          # prefix unchanged, byte-identical
    added = names_second[len(names_first):]
    music = set(tool_gate.HUB_TOOL_GROUPS["music"])
    assert added and added[0] == "spotify_play"
    # find_tools only advertises tools this turn can RUN (TIDAL is not
    # configured on this hub, so its tools are no longer offered as dead
    # schemas); the lower ranks may come from other packs' lexical matches
    assert len(added) <= 3
    assert not {"tidal_play", "tidal_search"} & set(added)
    assert set(added) & music
    tool_msg = next(m for m in reqs[1]["messages"] if m.get("role") == "tool")
    assert "spotify_play(" in tool_msg["content"]
    assert "_offer_tools" not in tool_msg["content"]
    # nothing further appended on later steps of the same turn beyond the
    # already-appended set (append-only, no repeats)
    assert len(names_second) == len(set(names_second))


def test_find_tools_never_leaks_client_tools(tmp_path):
    """find_tools searches gated-out hub groups + MCP packs only — another
    device's client tools are not candidates."""
    client, llm = _hub(tmp_path)
    r = client.post("/api/clients/d2/register",
                    json={"name": "d2", "kind": "desktop",
                          "tools": [{"name": "camera_snap", "risk": "read",
                                     "description": "snap a photo",
                                     "parameters": {"type": "object",
                                                    "properties": {}}}]})
    assert r.status_code == 200, r.text
    _chat(client, llm, "hello")            # refreshes the discovery index
    index = tool_gate.search_index()
    assert index                              # hub groups are indexed
    assert "camera_snap" not in index
    assert "spotify_play" in index and "create_animation" in index
    assert "camera_snap" not in tool_gate.rank_for_query(
        "take a picture with the camera", list(index))


def test_find_tools_executes_after_offer(tmp_path):
    """End-to-end: after find_tools opens create_animation, the model may
    call it in the SAME turn (no 'not offered this turn')."""
    client, llm = _hub(tmp_path)
    llm.steps = [
        {"tool_calls": [{"id": "c1", "name": "find_tools",
                         "arguments": json.dumps(
                             {"query": "make the avatar dance"})}]},
        {"tool_calls": [{"id": "c2", "name": "create_animation",
                         "arguments": json.dumps(
                             {"animation": {"name": "spin2",
                                            "duration_s": 1.0,
                                            "keyframes": []}})}]},
        {"content": "dancing like nobody is watching!"},
    ]
    _reply, reqs = _chat(client, llm, "strike a pose for me later")
    tool_msgs = [m for m in reqs[-1]["messages"] if m.get("role") == "tool"]
    anim_msg = next(m for m in tool_msgs if m.get("tool_call_id") == "c2")
    assert "not offered" not in str(anim_msg["content"])
    # the call really DISPATCHED (live bug 2026-12-02: the offer hook added
    # a schema-only shim, so the call failed as plain "unknown tool")
    assert "unknown tool" not in str(anim_msg["content"])
    log = client.get("/api/tools/log").json()["entries"]
    anim = [e for e in log if e["tool"] == "create_animation"]
    assert anim and "unknown tool" not in anim[0]["error"]


# ── semantic gating ─────────────────────────────────────────────────────────

def test_semantic_floor_value_pinned():
    assert tool_gate.SEM_GATE_FLOOR == 0.60


def test_semantic_gate_opens_group_without_trigger_words(tmp_path):
    """'give me some jazz' carries no music trigger word; the embedding of
    the query against the music anchor opens hub:music for THIS turn only."""
    client, llm = _hub(tmp_path, embedder=FakeEmb())
    _reply, reqs = _chat(client, llm, "give me some jazz")
    names = [t["function"]["name"] for t in llm.chat_requests[-1]["tools"]]
    assert "spotify_play" in names or "tidal_play" in names
    # stickiness check WITHOUT history influence: gate_texts include recent
    # user messages by design, so a follow-up in the same conversation
    # legitimately re-opens the topic. The semantic offer recorded no hit:
    assert tool_gate._gate is not None
    pid = "riko"
    with tool_gate._gate._lock:
        book = tool_gate._gate._state.get(pid) or {}
        assert "hub:music" not in (book.get("hits") or {})


def test_semantic_gate_stays_closed_on_noise(tmp_path):
    client, llm = _hub(tmp_path, embedder=FakeEmb())
    _chat(client, llm, "what time is it right now")
    names = [t["function"]["name"] for t in llm.chat_requests[-1]["tools"]]
    for foreign in ("spotify_play", "tidal_play", "create_animation",
                    "read_aloud_list"):
        assert foreign not in names


def test_regression_phrases_stay_lexically_correct(tmp_path):
    """The CB0 phrase table stays the primary router; embedding never makes
    these wrong."""
    client, _llm = _hub(tmp_path)
    b = client.get("/api/prompt/breakdown",
                   params={"text": "what time is it"}).json()
    packs = {p["server"]: p for p in b["mcp_gating"]["packs"]}
    assert packs["hub:music"]["offered"] is False
    assert packs["hub:web"]["offered"] is False
    b2 = client.get("/api/prompt/breakdown",
                    params={"text": "play some music"}).json()
    packs2 = {p["server"]: p for p in b2["mcp_gating"]["packs"]}
    assert packs2["hub:music"]["offered"] is True
    assert packs2["hub:music"]["reason"].startswith("keyword:")


# ── dropped advertised params: executors keep working with defaults ────────

class FakeStore:
    def __init__(self, n=8):
        self.facts = [{"id": i + 1, "text": f"colour{i}: blue",
                       "scope": "user", "pinned": False}
                      for i in range(n)]

    def search_facts(self, query, scopes=None, limit=5):
        return [f for f in self.facts if query in f["text"]][:limit]

    def touch_facts(self, ids):
        pass


def _recall_spec():
    from hub.tools.memory_tools import build_memory_specs
    events = SimpleNamespace(publish=lambda *a, **k: None)
    specs = {s.name: s for s in
             build_memory_specs(FakeStore(), events, "p1", [])}
    return specs["recall"]


def test_recall_default_limit_without_param():
    out = json.loads(_recall_spec().run({"query": "colour"}))
    assert out["count"] == 5          # hardcoded default; param not sent


def test_recall_still_honours_limit_if_sent():
    """A model that still sends a dropped param is not punished — the
    executor reads it from the raw args dict."""
    out = json.loads(_recall_spec().run({"query": "colour", "limit": 2}))
    assert out["count"] == 2


def test_web_search_default_results_without_param(monkeypatch):
    import hub.tools.registry as reg
    import hub.tools.web as web

    seen = {}

    def fake_get(url, params=None, timeout=None, headers=None):
        seen["params"] = params or {}
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"results": [
                {"title": f"t{i}", "url": f"http://example.com/{i}",
                 "content": "c"} for i in range(9)]})

    monkeypatch.setattr(web.requests, "get", fake_get)
    specs = {s.name: s for s in
             reg.build_hub_specs({"searxng_url": "http://example.com"})}
    out = specs["web_search"].run({"query": "x"})
    assert len(out) == 5                    # hardcoded default
    assert "max_results" not in specs["web_search"].parameters["properties"]


def test_dropped_params_not_advertised():
    """The schemas the model sees no longer carry the rarely-used params."""
    import hub.ha_meta as _ha
    import hub.tools.memory_tools as mem
    import hub.tools.registry as reg
    import hub.tools.spotify_tools as sp

    assert "max_results" not in reg.WEB_SEARCH_BUDGET_SCHEMA["properties"]
    assert "limit" not in mem.RECALL_SCHEMA["properties"]
    for name, schema, dropped in (
            ("ha_history", _ha._HISTORY_SCHEMA, ("end_time", "period")),
            ("ha_logs", _ha._LOGS_SCHEMA, ("logger", "contains", "limit")),
            ("ha_admin", _ha._ADMIN_SCHEMA, ("domain", "status"))):
        for p in dropped:
            assert p not in schema["properties"], (name, p)
    hub = SimpleNamespace(configured=lambda: True)
    specs = {s.name: s for s in sp.build_spotify_specs(hub, {})}
    assert "query" not in specs["spotify_playlists"].parameters["properties"]
