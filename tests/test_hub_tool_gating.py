"""MCP tool-pack gating tests (docs/API.md "Tool-pack gating").

Owner decision: "she should only get those tools when my message is about
them, but keep home assistant". The homelab packs (proxmox/opnsense/linux,
`gating: relevant` by default) are offered only on turns that are about
them; homeassistant and unknown/new servers stay on every turn.

The fake-runtime harness injects ready _Runtime objects straight into
app.state.mcp (no subprocesses), so the whole file runs in milliseconds.
Fake schemas are sized to the real packs (proxmox 31 / opnsense 40 /
homeassistant 21 tools) so the breakdown's token estimate is meaningful.
"""
import pytest
from fastapi.testclient import TestClient

from hub import ha_meta, mcpmanager, tool_gate
from hub.server import create_app
from test_hub_tools import ScriptedLLM

_APPS = []


@pytest.fixture(autouse=True)
def _mcp_app_teardown():
    yield
    while _APPS:
        try:
            _APPS.pop().state.mcp.shutdown()
        except Exception:
            pass


# ── fake MCP servers ──────────────────────────────────────────────────────
# Real pack sizes (measured live: 118 schemas ≈ 18.6k tokens overall).
PACKS = {
    "proxmox": 31,
    "opnsense": 40,
    "homeassistant": 21,
}
_BIG_SCHEMA = {  # ~700 chars of JSON — close to a real MCP input_schema
    "type": "object",
    "properties": {
        "target": {"type": "string",
                   "description": "the exact object the call acts on, by "
                                  "name or identifier as the backend lists it"},
        "mode": {"type": "string", "enum": ["fast", "safe", "detailed"],
                 "description": "how thorough the backend call should be"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                  "description": "maximum rows the backend should return"},
        "filter": {"type": "object", "properties": {
            "contains": {"type": "string"},
            "since": {"type": "string", "format": "date-time"},
            "state": {"type": "string",
                      "description": "only entities in this state"}},
            "additionalProperties": True},
    },
    "required": ["target"],
}


def fake_server_cfg(name, **extra):
    cfg = {"name": name, "transport": "http", "enabled": True,
           "url": "http://127.0.0.1:1/mcp"}
    cfg.update(extra)
    return cfg


def install_pack(app, name, n_tools):
    """A ready fake MCP server with `n_tools` tools on app.state.mcp."""
    cfg = fake_server_cfg(name)
    rt = mcpmanager._Runtime(cfg)
    tools = []
    for i in range(n_tools):
        tname = f"{name}_tool_{i}"
        tools.append({"name": tname,
                      "model_name": mcpmanager.model_tool_name(name, tname),
                      "description": f"does the {name} thing number {i} "
                                     f"against the live backend",
                      "input_schema": _BIG_SCHEMA, "risk": "read"})
    rt.tools = tools
    rt.state = "ready"
    app.state.mcp._servers[name] = rt


def make_hub(tmp_path, steps=None, servers=None, pack_sizes=None,
             tools_defaults=None):
    """A hub with a scripted LLM, tools on, MCP `servers` saved (validated)
    and ready fake runtimes installed for `pack_sizes` (default PACKS).
    `servers=None` saves one plain config per installed pack (auto)."""
    sizes = PACKS if pack_sizes is None else pack_sizes
    if servers is None:
        servers = [fake_server_cfg(name) for name in sizes]
    llm = ScriptedLLM(steps or [{"content": "ok"}])
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     tools_defaults=tools_defaults or {})
    _APPS.append(app)
    client = TestClient(app)
    if servers is not None:
        r = client.put("/api/settings", json={"mcp": {"servers": servers}})
        assert r.status_code == 200, r.text
    for name, n in sizes.items():
        install_pack(app, name, n)
    client._llm = llm
    return client


def offered_names(client):
    body = client._llm.chat_requests[-1]
    return {t["function"]["name"] for t in body.get("tools") or []}


def pack_names(names, server):
    got = {n for n in names if n.startswith(f"mcp_{server}__")}
    if ha_meta.meta_supported(server):
        # HA1 meta mode: the ha_* tools ARE the Home Assistant pack
        got |= {n for n in names if n in ha_meta.META_TOOL_NAMES}
    return got


def chat(client, text):
    r = client.post("/api/chat", json={"text": text})
    assert r.status_code == 200, r.text
    return r


# ── units: defaults + settings validation ─────────────────────────────────
def test_default_gating_by_server():
    assert tool_gate.default_gating("proxmox") == "relevant"
    assert tool_gate.default_gating("opnsense") == "relevant"
    assert tool_gate.default_gating("linux") == "relevant"
    assert tool_gate.default_gating("homeassistant") == "always"
    assert tool_gate.default_gating("totally-new-server") == "always"
    # blank/invalid stored values mean the default; explicit values win
    assert tool_gate.effective_gating({"name": "proxmox"}) == "relevant"
    assert tool_gate.effective_gating({"name": "proxmox", "gating": ""}) \
        == "relevant"
    assert tool_gate.effective_gating({"name": "x", "gating": "always"}) \
        == "always"
    assert tool_gate.effective_gating({"name": "homeassistant",
                                       "gating": "relevant"}) == "relevant"


def test_validate_servers_gating_field():
    out = mcpmanager.validate_servers(
        [fake_server_cfg("proxmox", gating="always")], [])
    assert out[0]["gating"] == "always"
    out = mcpmanager.validate_servers([fake_server_cfg("proxmox")], [])
    assert "gating" not in out[0]            # absent = default, not stored
    out = mcpmanager.validate_servers([fake_server_cfg("proxmox", gating="")],
                                      [])
    assert "gating" not in out[0]            # blank = default again
    with pytest.raises(ValueError):
        mcpmanager.validate_servers([fake_server_cfg("proxmox",
                                                     gating="sometimes")], [])


def test_status_row_reports_effective_gating(tmp_path):
    client = make_hub(tmp_path, servers=[fake_server_cfg("proxmox"),
                                         fake_server_cfg("homeassistant")],
                      pack_sizes={"proxmox": 2, "homeassistant": 2})
    rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
    assert rows["proxmox"]["gating"] == "relevant"
    assert rows["homeassistant"]["gating"] == "always"
    client.put("/api/settings", json={"mcp": {"servers": [
        fake_server_cfg("proxmox", gating="always")]}})
    rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
    assert rows["proxmox"]["gating"] == "always"


# ── units: the gate itself ────────────────────────────────────────────────
def _entry(server, gating, names, **kw):
    tokens, phrases, strong = tool_gate.pack_vocab(
        server, kw.pop("tool_names", None), kw.pop("extra_vocab", None))
    return tool_gate.PackEntry(server=server, gating=gating, tokens=tokens,
                               phrases=phrases, names=tuple(names),
                               strong_tokens=strong)


def test_gate_relevance_decisions():
    gate = tool_gate.PackGate()
    px = _entry("proxmox", "relevant", ["mcp_proxmox__status"])
    op = _entry("opnsense", "relevant", ["mcp_opnsense__rules"])
    ha = _entry("homeassistant", "always", ["mcp_homeassistant__HassTurnOn"])
    new = _entry("notes", "always", ["mcp_notes__search"])

    r = gate.decide("p1", [px, op, ha, new], ["how are you today?"])
    assert r.offered == {"homeassistant": "gating: always",
                         "notes": "gating: always"}
    assert set(r.gated_out) == {"proxmox", "opnsense"}

    r = gate.decide("p1", [px, op, ha, new],
                    ["how is the proxmox backup going?"])
    assert "proxmox" in r.offered and "opnsense" not in r.offered

    # follow-up: sticky carries the pack even with zero keywords
    r = gate.decide("p1", [px, op, ha, new], ["and restart it"])
    assert "proxmox" in r.offered and "sticky" in r.offered["proxmox"]

    # a second pack needs its own trigger; opnsense still out
    r = gate.decide("p1", [px, op, ha, new], ["what's up?"])
    assert "proxmox" in r.offered and "opnsense" not in r.offered

    # host aliases (from the homelab inventory) count as relevance
    gate2 = tool_gate.PackGate()
    aliased = _entry("proxmox", "relevant", ["mcp_proxmox__status"],
                     extra_vocab=["eve"])
    r = gate2.decide("p2", [aliased], ["is eve still healthy?"])
    assert "proxmox" in r.offered

    # tool-name triggers: a message naming a pack's own tool is about it
    gate3 = tool_gate.PackGate()
    named = _entry("opnsense", "relevant", ["mcp_opnsense__list_rulesets"],
                   tool_names=["list_rulesets", "show_interfaces"])
    r = gate3.decide("p3", [named], ["open the rulesets page please"])
    assert "opnsense" in r.offered

    # never drops a pack even when the message is about it
    never = _entry("proxmox", "never", ["mcp_proxmox__status"])
    r = gate.decide("p1", [never], ["proxmox backup status"])
    assert r.gated_out == {"proxmox": "gating: never"}


def test_gate_sticky_window_turns_and_ttl():
    clock = {"t": 1000.0}
    gate = tool_gate.PackGate(time_fn=lambda: clock["t"])
    px = _entry("proxmox", "relevant", ["mcp_proxmox__status"])
    assert "proxmox" in gate.decide("p", [px], ["proxmox nodes ok?"]).offered
    for _ in range(4):   # the 4 sticky turns keep it
        assert "proxmox" in gate.decide("p", [px], ["thanks"]).offered
    assert "proxmox" not in gate.decide("p", [px], ["thanks"]).offered

    clock["t"] += 1.0
    assert "proxmox" in gate.decide("p", [px], ["proxmox backup?"]).offered
    clock["t"] += tool_gate.STICKY_TTL_S + 1  # TTL expires before the turns do
    assert "proxmox" not in gate.decide("p", [px], ["thanks"]).offered


def test_gate_embeds_each_turn_text_once_per_decide(monkeypatch):
    # CB-int perf fix: the query texts are embedded ONCE per decide() and
    # reused across anchors (anchor vectors stay cached on the gate).
    # N texts x M anchors must cost N + M embed calls on the first decide
    # and N on later ones — NOT the old N*M while the gate lock is held.
    class CountingEmb:
        def __init__(self):
            self.n = 0

        def embed_one(self, text):
            self.n += 1
            return [1.0, 0.0]      # flat vector: the strict-winner rule
                                   # opens nothing, but every embed counts
    emb = CountingEmb()
    monkeypatch.setattr(tool_gate, "_embed_holder", emb)
    gate = tool_gate.PackGate()
    entries = [tool_gate.PackEntry(server=f"pack{i}", gating="relevant",
                                   tokens=frozenset(), phrases=frozenset(),
                                   names=(f"mcp_pack{i}__tool",),
                                   anchor=f"anchor prose number {i}")
               for i in range(4)]
    texts = ["hello there", "how are you", "tell me something nice"]
    emb.n = 0
    gate.decide("p", entries, texts)
    assert emb.n == len(texts) + len(entries)   # N queries + M fresh anchors
    emb.n = 0
    gate.decide("p", entries, texts)
    assert emb.n == len(texts)                  # anchors cached; texts once more
    emb.n = 0
    gate.decide("p", entries, texts, record=False)
    assert emb.n == len(texts)


def test_gate_record_false_reads_without_consuming():
    gate = tool_gate.PackGate()
    px = _entry("proxmox", "relevant", ["mcp_proxmox__status"])
    gate.decide("p", [px], ["proxmox backup?"])
    # 4 real turns consume the window...
    for _ in range(4):
        gate.decide("p", [px], ["hmm"], record=False)   # reads only
        gate.decide("p", [px], ["hmm"], record=True)
    assert "proxmox" not in gate.decide("p", [px], ["hmm"], record=True).offered


# ── end-to-end: a chat turn offers what the gate decided ─────────────────
def test_light_question_drops_homelab_packs_keeps_ha(tmp_path):
    client = make_hub(tmp_path)
    chat(client, "how are you today?")
    names = offered_names(client)
    assert pack_names(names, "homeassistant")          # always
    assert not pack_names(names, "proxmox")
    assert not pack_names(names, "opnsense")
    assert "weather" in names                          # hub tools always on


def test_proxmox_question_brings_the_pack_in(tmp_path):
    client = make_hub(tmp_path)
    chat(client, "is the proxmox backup job done?")
    names = offered_names(client)
    assert len(pack_names(names, "proxmox")) == PACKS["proxmox"]
    assert not pack_names(names, "opnsense")           # only the matched pack
    # HA1: expose=meta (the homeassistant default) — the compact meta
    # pack stands in for the 21 raw schemas, still always-on. The fake
    # pack has generic tool names, so admin/history/logs (which need the
    # real backend tools) drop out; the always-on core duo stays.
    assert pack_names(names, "homeassistant") == {"ha_state", "ha_control"}


def test_followup_stickiness_across_turns(tmp_path):
    client = make_hub(tmp_path)
    chat(client, "check the proxmox node status")
    assert pack_names(offered_names(client), "proxmox")
    # the 3-message relevance window keeps the pack alive for 2 more
    # turns by itself; the sticky window carries it to turn 7 (turns 2-7).
    for _ in range(6):
        chat(client, "and the other one?")
        assert pack_names(offered_names(client), "proxmox")
    chat(client, "thanks!")                             # turn 8: window over
    assert not pack_names(offered_names(client), "proxmox")


def test_gated_tool_call_is_unknown_tool_not_crash(tmp_path):
    steps = [{"content": None,
              "tool_calls": [{"id": "c1",
                              "name": "mcp_proxmox__proxmox_tool_0",
                              "arguments": "{}"}]},
             {"content": "I could not reach it."}]
    client = make_hub(tmp_path, steps=steps)
    r = client.post("/api/chat", json={"text": "how are you?"})
    assert r.status_code == 200
    assert "unknown tool" in client._llm.chat_requests[-1]["messages"][-1]["content"]
    assert "not offered" in client._llm.chat_requests[-1]["messages"][-1]["content"]
    assert r.json()["reply"] == "I could not reach it."


def test_breakdown_reports_gating(tmp_path):
    client = make_hub(tmp_path)
    b = client.get("/api/prompt/breakdown").json()
    packs = {p["server"]: p for p in b["mcp_gating"]["packs"]}
    assert packs["proxmox"]["offered"] is False
    assert packs["opnsense"]["offered"] is False
    assert packs["homeassistant"]["offered"] is True
    base_tools = b["tools"]["count"]

    b2 = client.get("/api/prompt/breakdown",
                    params={"text": "is the proxmox node down?"}).json()
    packs2 = {p["server"]: p for p in b2["mcp_gating"]["packs"]}
    assert packs2["proxmox"]["offered"] is True
    assert packs2["proxmox"]["reason"].startswith("keyword:")
    assert packs2["opnsense"]["offered"] is False
    assert b2["tools"]["count"] == base_tools + PACKS["proxmox"]


def test_prewarm_payload_equals_next_ungated_turn(tmp_path):
    client = make_hub(tmp_path)
    # cold conversation: the warm's tools array == the next plain turn's
    b = client.get("/api/prompt/breakdown").json()
    base = b["tools"]["count"]
    warm = client.app.state.prewarm("riko", reason="test")
    assert warm["status"] == "warmed"
    assert warm["tools_offered"] == base
    chat(client, "tell me a joke")
    assert offered_names(client) == {
        t["function"]["name"] for t in
        client._llm.chat_requests[0].get("tools") or []}  # warm == plain turn
    assert len(pack_names(offered_names(client), "proxmox")) == 0

    # after a proxmox turn the sticky window moves BOTH the warm and the
    # next real turn to the same extended set (prewarm never drifts)
    chat(client, "how is the proxmox storage doing?")
    px_turn = offered_names(client)
    client._llm.chat_requests.clear()
    client.app.state.prewarm_state["last_started"].clear()   # skip debounce
    warm = client.app.state.prewarm("riko", reason="test2")
    assert warm["status"] == "warmed"
    assert warm["tools_offered"] == len(px_turn)
    chat(client, "and the backups?")
    assert offered_names(client) == {
        t["function"]["name"] for t in
        client._llm.chat_requests[-2].get("tools") or []}


def test_token_savings_on_a_plain_turn(tmp_path):
    # "turn on the lamp" costs the HA pack only; a proxmox question also
    # pays for proxmox's 31 schemas — the breakdown makes that visible.
    client = make_hub(tmp_path)
    lamp = client.get("/api/prompt/breakdown",
                      params={"text": "turn on the lamp"}).json()
    px = client.get("/api/prompt/breakdown",
                    params={"text": "how is the proxmox cluster?"}).json()
    assert lamp["tools"]["by_pack"].get("mcp:proxmox") is None
    # meta pack only (fake pack names: state/control survive)
    assert lamp["tools"]["by_pack"]["mcp:homeassistant:meta"]["tools"] == 2
    assert lamp["tools"]["by_pack"].get("mcp:homeassistant") is None
    assert px["tools"]["by_pack"]["mcp:proxmox"]["tools"] == 31
    saved = px["tools"]["est_tokens"] - lamp["tools"]["est_tokens"]
    assert saved > 3000          # real packs measured ~11k of 18.6k tokens


def test_unknown_server_defaults_to_always(tmp_path):
    client = make_hub(tmp_path, pack_sizes={"proxmox": 3, "notes": 3})
    chat(client, "what is the weather?")
    assert len(pack_names(offered_names(client), "notes")) == 3
    assert not pack_names(offered_names(client), "proxmox")


def test_explicit_gating_overrides_default(tmp_path):
    client = make_hub(tmp_path, servers=[fake_server_cfg("proxmox",
                                                         gating="always")],
                      pack_sizes={"proxmox": 3})
    chat(client, "how are you?")
    assert len(pack_names(offered_names(client), "proxmox")) == 3
    # and the other direction: homeassistant can be gated too
    client.put("/api/settings", json={"mcp": {"servers": [
        fake_server_cfg("proxmox", gating="always"),
        fake_server_cfg("homeassistant", gating="relevant")]}})
    # the settings PUT tore the fake runtimes down — re-install them
    install_pack(client.app, "proxmox", 3)
    install_pack(client.app, "homeassistant", 3)
    chat(client, "how are you?")
    assert not pack_names(offered_names(client), "homeassistant")


# ── LAT2: harvested tool-name tokens (live incident) ───────────────────────
#
# "I was actually asking what the time was." opened the proxmox pack with
# reason keyword:time — harvested from the tool name get_node_time — then
# stuckiness kept 78 tools alive for 4 more turns. Harvested tokens now:
# never generic words, current-turn offer only, no stickiness.

def test_generic_tool_tokens_do_not_open_packs():
    gate = tool_gate.PackGate()
    px = _entry("proxmox", "relevant",
                ["mcp_proxmox__get_node_time", "mcp_proxmox__list_targets"],
                tool_names=["get_node_time", "list_targets", "get_status",
                            "update_value", "check_state", "create_backup"])
    for text in ("what time is it", "I was actually asking what the time was.",
                 "what's the weather like?", "check the date"):
        r = gate.decide("p", [px], [text], record=False)
        assert "proxmox" not in r.offered, (text, r.offered)


def test_harvested_toolname_hit_offers_once_without_stickiness():
    gate = tool_gate.PackGate()
    op = _entry("opnsense", "relevant", ["mcp_opnsense__list_rulesets"],
                tool_names=["list_rulesets"])
    r = gate.decide("p", [op], ["open the rulesets page please"], record=True)
    assert "opnsense" in r.offered
    assert r.offered["opnsense"].startswith("toolname:")
    # the NEXT turn (inside the old 4-turn sticky window) gets nothing:
    # harvested hits never record stickiness
    r2 = gate.decide("p", [op], ["and now?"], record=True)
    assert "opnsense" not in r2.offered


def test_light_questions_never_pull_homelab_packs(tmp_path):
    # the LAT2 regression list: none of these is about the homelab
    light = ["what time is it", "what's the weather like?", "what's that",
             "turn on the lamp", "set a timer", "play some music",
             "I was actually asking what the time was."]
    for i, text in enumerate(light):
        client = make_hub(tmp_path / f"light{i}")   # fresh gate per case
        chat(client, text)
        names = offered_names(client)
        assert not pack_names(names, "proxmox"), text
        assert not pack_names(names, "opnsense"), text
        assert pack_names(names, "homeassistant"), text  # owner: always on


def test_homelab_questions_still_come_in(tmp_path):
    cases = {"restart the plex vm": "proxmox",
             "is the proxmox backup done": "proxmox",
             "check the firewall rules": "opnsense"}
    for i, (text, pack) in enumerate(sorted(cases.items())):
        client = make_hub(tmp_path / f"lab{i}")
        chat(client, text)
        assert pack_names(offered_names(client), pack), text
    # CB1 extension: the HA admin trio's vocab (docs/CONTEXT_BUDGET.md) —
    # explicit admin phrases open it, light phrases never touch it. (The
    # real trio e2e lives in tests/test_hub_tool_budget.py; this harness's
    # fake HA pack has generic tool names, so the trio is never built here.)
    admin = tool_gate._HA_ADMIN_TRIGGERS
    phrases = {p for p in admin if " " in p}
    # CB-int review: everyday words off the old vocab ('history', 'error',
    # 'when did', 'last time') must never open the trio in casual chat.
    for text in ("what time is it", "what's the weather like?",
                 "turn on the lamp", "set a timer", "play some music",
                 "when did we last talk", "what's the history of tea",
                 "I got an error in my game", "last time you said"):
        assert not tool_gate.match_pack([text], admin - phrases, phrases), text
    for text in ("check the home assistant error logs",
                 "check the home assistant logs",
                 "show the entity history for the lounge lamp"):
        assert tool_gate.match_pack([text], admin - phrases, phrases), text


# ── LAT2: hub built-in groups (music/reading/animation/web) ────────────────

WEB_TOOLS = {"searxng_url": "http://127.0.0.1:9"}


def test_light_turn_gets_core_hub_tools_only(tmp_path):
    client = make_hub(tmp_path, tools_defaults=WEB_TOOLS)
    chat(client, "what time is it")
    names = offered_names(client)
    assert set(tool_gate.HUB_CORE_TOOLS) <= names     # clock/weather/memory/timers
    for group in tool_gate.HUB_TOOL_GROUPS.values():
        for name in group:
            assert name not in names, (name, "gated group leaked")


def test_research_rides_the_web_group(tmp_path):
    # CB-int: research(task) is NOT always-on — it sits in the gated web
    # group (docs/CONTEXT_BUDGET.md CB2 follow-up) and stays findable via
    # find_tools meanwhile.
    assert "research" in tool_gate.HUB_TOOL_GROUPS["web"]
    assert tool_gate.hub_group_for("research") == "web"
    client = make_hub(tmp_path, tools_defaults=WEB_TOOLS)
    chat(client, "what time is it")
    assert "research" not in offered_names(client)
    # discoverable while gated out: the find_tools index carries the spec
    assert "research" in tool_gate.search_index()
    client._llm.chat_requests.clear()
    chat(client, "research the best NAS drives")
    names = offered_names(client)
    assert "research" in names
    assert {"web_search", "fetch_page"} <= names   # the whole web group opens


def test_hub_groups_come_in_when_the_message_is_about_them(tmp_path):
    cases = {"what am i reading right now?": "reading_list",
             "invent a dance for me please": "create_animation",
             "look up the latest news about godot": "fetch_page"}
    for i, (text, tool) in enumerate(sorted(cases.items())):
        client = make_hub(tmp_path / f"grp{i}", tools_defaults=WEB_TOOLS)
        chat(client, text)
        assert tool in offered_names(client), text


def test_music_group_reported_even_when_its_tools_are_unconfigured(tmp_path):
    client = make_hub(tmp_path)     # no spotify/tidal creds -> tools absent
    packs = _packs(client, "play some jazz on spotify")
    assert packs["hub:music"]["offered"] is True
    assert packs["hub:music"]["reason"].startswith("keyword:")
    packs2 = _packs(client, "what time is it")
    assert packs2["hub:music"]["offered"] is False
    by_pack = client.get("/api/prompt/breakdown",
                         params={"text": "what time is it"}).json()["tools"]["by_pack"]
    assert "hub:core" in by_pack and "hub:music" not in by_pack


def _packs(client, text):
    b = client.get("/api/prompt/breakdown", params={"text": text}).json()
    return {p["server"]: p for p in b["mcp_gating"]["packs"]}


# ── LAT2: tool array order = cache-sharing prefix ──────────────────────────

def _tool_names(req):
    return [t["function"]["name"] for t in req.get("tools") or []]


def test_tools_array_leads_with_the_always_set(tmp_path):
    client = make_hub(tmp_path, tools_defaults=WEB_TOOLS)
    chat(client, "what time is it")
    base = _tool_names(client._llm.chat_requests[-1])
    assert base[:len(tool_gate.HUB_CORE_TOOLS)] == list(tool_gate.HUB_CORE_TOOLS)
    client._llm.chat_requests.clear()
    chat(client, "look up the news")          # web group arrives mid-session
    full = _tool_names(client._llm.chat_requests[-1])
    assert full[:len(base)] == base           # cached prefix still shared
    assert {"web_search", "fetch_page"} <= set(full) - set(base)


def test_prewarm_tools_are_a_leading_slice_of_the_next_turn(tmp_path):
    client = make_hub(tmp_path, tools_defaults=WEB_TOOLS)
    warm = client.app.state.prewarm("riko", reason="test")
    assert warm["status"] == "warmed"
    warm_tools = _tool_names(client._llm.chat_requests[-1])
    assert warm_tools[:len(tool_gate.HUB_CORE_TOOLS)] == list(
        tool_gate.HUB_CORE_TOOLS)
    chat(client, "what time is it")           # ungated turn == prewarm shape
    assert _tool_names(client._llm.chat_requests[-1]) == warm_tools
    client._llm.chat_requests.clear()
    chat(client, "look up the news")          # gated turn extends, not reshuffles
    assert _tool_names(client._llm.chat_requests[-1])[:len(warm_tools)] == warm_tools


# ── LAT2: breakdown reports the real turn ──────────────────────────────────

def test_breakdown_reports_window_recall_and_groups(tmp_path):
    client = make_hub(tmp_path)
    for i in range(20):
        chat(client, f"small talk number {i}")
    b = client.get("/api/prompt/breakdown").json()
    # M2 window (memory.recent_messages, default 16), not the raw store fetch
    # HA1: history.count IS the window now; the raw fetch lives in
    # raw_store_slice
    assert b["window"]["count"] <= 16 < b["history"]["raw_store_slice"]["count"]
    b2 = client.get("/api/prompt/breakdown",
                    params={"text": "how is the cat doing?"}).json()
    assert b2["recall"]["included"] is True
    assert "hub:music" in {p["server"] for p in b2["mcp_gating"]["packs"]}
    assert "hub:core" in b2["tools"]["by_pack"]
