"""Tool-forge hub-side tests (docs/TOOL_FORGE.md rounds TF2 + TF3b).

The fake forge (scripts/fake_forge.py) runs as a real subprocess; since
TF3b it is ALIGNED WITH THE REAL TF1 forge (forge/app/main.py) — wrapped
{proposals}/{tools}/{config:} answers, real proposal/build state machines,
flat pre-deploy secrets bodies — and the hub normalizes those shapes. Its
/mcp is a REAL streamable-HTTP MCP server (mcp SDK), so the hub connects
through the Bearer ${RIKO_FORGE_KEY} template for real. Ports come from an
ephemeral bind (never the owner's live ports). Secret values are built by
string concatenation so masking transports cannot corrupt them.
"""
import time
from pathlib import Path

import pytest
import requests as rq
from fastapi.testclient import TestClient

import hub.tool_gate as tool_gate
from hub.forge import PROMPT_LINE, ForgeClient, ForgePoller
from hub.server import create_app
from hub.tools import forge_tools
from hub.tools.registry import _find_tools_run
from test_hub_tools import ScriptedLLM, call_step

FAKE = str(Path(__file__).resolve().parent.parent / "scripts" / "fake_forge.py")
FKEY = "fake-" + "forge-test-key"
MAXLIVE = [f"max_tool_{i:02d}" for i in range(20)]

_APPS = []


def _kill_apps():
    while _APPS:
        try:
            app = _APPS.pop()
            stop = getattr(app.state, "forge_stop", None)
            if stop is not None:
                stop.set()
            app.state.mcp.shutdown()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _apps_teardown():
    yield
    _kill_apps()


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def forge(monkeypatch):
    """Fake forge subprocess + matching hub defaults + the env key the
    ${RIKO_FORGE_KEY} header template expands from."""
    import subprocess
    port = free_port()
    proc = subprocess.Popen(["uv", "run", "python", FAKE, "--http", str(port),
                             "--key", FKEY],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if rq.get(base + "/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.15)
    else:
        proc.terminate()
        raise AssertionError("fake forge did not come up")
    monkeypatch.setenv("RIKO_FORGE_KEY", FKEY)
    h = {"Authorization": "Bear" + f"er {FKEY}"}

    def state(**body):
        return rq.post(base + "/__test/state", json=body, headers=h,
                       timeout=5).json()

    def stats():
        return rq.get(base + "/__test/stats", headers=h, timeout=5).json()

    state(reset=True)
    yield {"base": base, "defaults": {"forge_url": base, "forge_key": FKEY},
           "state": state, "stats": stats}
    proc.terminate()
    proc.wait(timeout=5)


def hub(tmp_path, forge_defaults=None, steps=None):
    llm = ScriptedLLM(steps or [{"content": "ok"}])
    app = create_app(
        Path(tmp_path) / "hubdata",
        llm_defaults={"base_url": llm.base_url, "model": "auto"},
        tools_defaults={"searxng_url": "http://127.0.0.1:9"},
        mcp_defaults=dict(forge_defaults or {}),
        forge_poller_defaults={"interval_s": 0.2})
    _APPS.append(app)
    client = TestClient(app)
    client._llm = llm
    return client, llm


def wait_mcp(client, want="ready", timeout=20):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
        last = rows.get("forge")
        if last and last["state"] == want:
            return last
        time.sleep(0.2)
    raise AssertionError(f"forge server never '{want}': {last}")


def names_of(req):
    return [t["function"]["name"] for t in req["tools"]]


# ── not configured ─────────────────────────────────────────────────────────

def test_routes_503_when_not_configured(tmp_path):
    client, _ = hub(tmp_path)
    r = client.get("/api/forge/tools")
    assert r.status_code == 503
    assert r.json()["error"] == \
        "forge not configured (RIKO_FORGE_URL/RIKO_FORGE_KEY)"
    assert client.post("/api/forge/proposals/x/approve", json={}).status_code == 503
    st = client.get("/api/forge/status").json()   # the page reads this one
    assert st["configured"] is False


def test_status_route_configured(tmp_path, forge):
    forge["state"](live=["weather_report"])
    client, _ = hub(tmp_path, forge["defaults"])
    st = client.get("/api/forge/status").json()
    assert st["configured"] is True and st["reachable"] is True
    assert st["status"]["live_tools"] == 1
    assert "tools_version" in st["status"] and "caps" in st["status"]
    assert client.get("/api/forge/tools").json()[0]["name"] == "weather_report"


# ── proxy rules ────────────────────────────────────────────────────────────

def test_bad_ids_never_reach_the_forge(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    forge["state"](posts_reset=True)
    seen_before = len(forge["stats"]()["seen"])
    for path in ("/api/forge/proposals/%2E%2E%2Fx",          # ../x encoded
                 "/api/forge/proposals/b%3Ad",               # absolute-ish
                 "/api/forge/builds/http%3A%2F%2Fe.x",       # a URL id
                 "/api/forge/tools/%2E%2E%2F.."):
        r = client.get(path)
        assert r.status_code == 400, path
        assert r.json()["error"] == "invalid id"
    # the fake's own request log must never have seen those ids
    seen = forge["stats"]()["seen"][seen_before:]
    assert not any(".." in p or "http:" in p or "b:d" in p for p in seen)


def test_proxy_failure_modes(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    for mode in ("redirect", "text", "big"):
        forge["state"](fail=mode)
        r = client.get("/api/forge/status")
        assert r.status_code == 200 and r.json()["reachable"] is False
        r = client.get("/api/forge/tools")
        assert r.status_code == 502, mode
        assert r.json()["error"] == "forge unreachable"
    forge["state"](fail="")
    assert client.get("/api/forge/tools").status_code == 200


def test_forge_4xx_pass_through(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    r = client.get("/api/forge/proposals/p9999")
    assert r.status_code == 404


def test_config_write_only_and_never_in_hub_db(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    secret = "sk-hub" + "-testsecret-99"
    r = client.put("/api/forge/config",
                   json={"openai": {"model": "m2", "key": secret}})
    assert r.status_code == 200
    assert r.json()["config"]["openai"]["key"] == {"set": True}
    assert r.json()["config"]["openai"]["model"] == "m2"
    assert secret not in r.text
    got = client.get("/api/forge/config").json()
    assert got["openai"]["key"] == {"set": True}
    assert secret not in client.get("/api/forge/config").text
    # blank secret = unchanged (write-only fields never round-trip)
    client.put("/api/forge/config", json={"openai": {"key": ""}})
    assert client.get("/api/forge/config").json()["openai"]["key"] \
        == {"set": True}
    # null clears
    client.put("/api/forge/config", json={"openai": {"key": None}})
    assert client.get("/api/forge/config").json()["openai"]["key"] \
        == {"set": False}
    client.put("/api/forge/config", json={"openai": {"key": secret}})
    # the hub stores NOTHING of it in its DB (only the permission map lives
    # in settings; a forge secret must never be there)
    data = Path(client.app.state.data_dir if hasattr(client.app.state, "data_dir")
                else tmp_path / "hubdata")
    blobs = b"".join(p.read_bytes() for p in data.rglob("*") if p.is_file()
                     and p.suffix in (".db", ".sqlite", ".json", ".yaml"))
    assert secret.encode() not in blobs


# ── context guardrails ─────────────────────────────────────────────────────

def test_pack_never_always_set_0_vs_20(tmp_path, forge):
    """The always-set of a 'hello' turn is IDENTICAL with 0 and with 20
    max-size forge tools (docs/TOOL_FORGE.md guardrail #1), and the pack
    enters the array only on a manifest-keyword hit — appended at the END."""
    forge["state"](live=[], reset=True)
    a, _ = hub(tmp_path / "a", forge["defaults"])
    forge["state"](live=MAXLIVE)
    b, llmb = hub(tmp_path / "b", forge["defaults"])
    wait_mcp(b)
    ba = a.get("/api/prompt/breakdown").json()
    bb = b.get("/api/prompt/breakdown").json()
    ga = {k: v for k, v in ba["tool_groups"].items() if "forge" not in k}
    gb = {k: v for k, v in bb["tool_groups"].items() if "forge" not in k}
    assert ga == gb                                   # byte-identical groups
    assert not any("forge" in k for k in bb["tool_groups"])
    assert ba["stable_prefix"]["chars"] == bb["stable_prefix"]["chars"]
    # a "hello" turn: the forge pack is a REPORTED pack, never offered
    hb = b.get("/api/prompt/breakdown", params={"text": "hello there"}).json()
    fpack = [p for p in hb["mcp_gating"]["packs"] if "forge" in str(p)]
    assert fpack and fpack[0]["offered"] is False
    # keyword hit (manifest keywords): the pack joins at the END, prefix kept
    forge["state"](live=["weather_report", "actuator_push"], version_bump=True)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        rows = {r["name"]: r for r in b.get("/api/mcp/status").json()}
        if rows.get("forge", {}).get("tools") == 2:
            break
        time.sleep(0.2)
    else:
        raise AssertionError("forge pack never picked up the two live tools")
    b.post("/api/chat", json={"text": "hello there", "source": "tf2"})
    base_names = names_of(llmb.chat_requests[-1])
    assert "mcp_forge__max_tool_00" not in base_names
    r = b.post("/api/chat", json={"text": "what's the weather forecast?",
                                  "source": "tf2"})
    assert r.status_code == 200, r.text
    names = names_of(llmb.chat_requests[-1])
    assert names[:len(base_names)] == base_names      # stable prefix untouched
    assert "mcp_forge__weather_report" in names
    assert names[-1] == "mcp_forge__weather_report"   # appended at the END


def test_stable_line_delta_and_bound(tmp_path, forge):
    plain, _ = hub(tmp_path / "plain")
    conf, _ = hub(tmp_path / "conf", forge["defaults"])
    p = plain.get("/api/prompt/breakdown").json()
    c = conf.get("/api/prompt/breakdown").json()
    assert len(PROMPT_LINE) <= 120
    # the ONE line, at most, plus its join separator — nothing else grows
    assert c["stable_prefix"]["chars"] - p["stable_prefix"]["chars"] \
        == len(PROMPT_LINE) + 2
    # upper bound: the pinned always-set spec budget (5100 in
    # test_hub_tool_budget) is UNCHANGED — the forge line lives in the
    # system prompt, and the forge pack is never in the array
    ct = sum(v["chars"] for v in c["tool_groups"].values())
    pt = sum(v["chars"] for v in p["tool_groups"].values())
    assert ct == pt <= 5100


def test_broken_schema_not_offered_reason_on_page(tmp_path, forge):
    forge["state"](live=["broken_tool"])
    client, llm = hub(tmp_path, forge["defaults"])
    wait_mcp(client)
    deadline = time.monotonic() + 10
    rows = []
    while time.monotonic() < deadline:
        rows = client.get("/api/forge/tools").json()
        if rows and rows[0].get("schema_violation"):
            break
        time.sleep(0.2)
    assert rows and "description" in rows[0]["schema_violation"]
    client.post("/api/chat", json={"text": "the broken thing",
                                   "source": "tf2"})
    assert "mcp_forge__broken_tool" not in names_of(llm.chat_requests[-1])


# ── find_tools hook + propose_tool ─────────────────────────────────────────

class TopicEmb:
    """Two-topic toy embedder: same topic -> cosine 1.0, other -> 0.0."""
    W = {"weather", "forecast", "rain", "tomorrow", "weather_report"}

    def embed_one(self, text):
        words = {w.strip(".,—-!?'()").lower()
                 for w in str(text).replace("—", " ").split()}
        return [1.0, 0.0] if words & self.W else [0.0, 1.0]

    def embed(self, texts):
        return [self.embed_one(t) for t in texts]


def test_find_tools_no_match_offers_propose_tool(monkeypatch):
    meta = {"mcp_forge__weather_report": {
        "description": "Weather for a place the owner mentioned.",
        "parameters": {"type": "object", "properties": {}}}}
    monkeypatch.setattr(tool_gate, "_pack_index", dict(meta))
    res = _find_tools_run({"query": "qqqzzz nothing"},
                          {"gated_out": ["mcp_forge__weather_report"],
                           "forge_propose": True})
    assert res["found"] is False
    assert res["hint"] == ("No tool does that. If the owner needs it often, "
                           "you may call propose_tool.")
    assert res["_offer_tools"][-1] == "propose_tool"
    # and WITHOUT the flag (timer/non-person turns, or no forge): the old
    # CB1 behaviour is untouched — no hint, no propose offer
    res2 = _find_tools_run({"query": "qqqzzz nothing"},
                           {"gated_out": ["mcp_forge__weather_report"]})
    assert "hint" not in res2 and "propose_tool" not in (
        res2.get("_offer_tools") or [])


def test_propose_strong_match_zero_posts(forge, monkeypatch):
    monkeypatch.setattr(tool_gate, "_embed_holder", TopicEmb())
    fc = ForgeClient(forge["base"], FKEY)
    meta = {"mcp_forge__weather_report": {
        "description": "Weather forecast for rain tomorrow.",
        "parameters": {"type": "object", "properties": {}}}}
    spec = forge_tools.build_propose_spec(fc, "riko", meta)
    out = spec.run({"need": "the weather forecast for rain tomorrow"},
                   {"offerable_specs": {}})
    assert out["proposed"] is False
    assert out["use_instead"] and "mcp_forge__weather_report" in out["use_instead"][0]
    assert forge["stats"]()["proposal_posts"] == 0   # ZERO POSTS
    spec.run({"need": "rename the moon to qqqzzz"}, {"offerable_specs": {}})
    assert forge["stats"]()["proposal_posts"] == 1
    last = forge["stats"]()["last_post"]
    assert last["persona"] == "riko"
    # the real validate_proposal field name (TF3b): existing_tool_names
    assert "mcp_forge__weather_report" in last["existing_tool_names"]


def test_propose_unreachable_and_429(forge):
    dead = ForgeClient("http://127.0.0.1:9", "k" + "ey")
    spec = forge_tools.build_propose_spec(dead, "riko", {"a": {}})
    t0 = time.monotonic()
    out = spec.run({"need": "qqqzzz"}, {})
    assert out["proposed"] is False and "unreachable" in out["message"]
    assert time.monotonic() - t0 < 5                  # never waits on builds
    forge["state"](fail="429")
    live = ForgeClient(forge["base"], FKEY)
    spec2 = forge_tools.build_propose_spec(live, "riko", {"a": {}})
    out2 = spec2.run({"need": "rename the moon"}, {})
    # the REAL forge's 429 wording ("at most N open proposals right now")
    # passes through untouched — no hub-side invention
    assert out2["proposed"] is False and "open proposals" in out2["message"]
    forge["state"](fail="")


def test_propose_e2e_person_turn(tmp_path, forge):
    steps = [call_step("find_tools", {"query": "qqqzzz"}),
             call_step("propose_tool",
                       {"need": "check the fish pond oxygen level",
                        "examples": ["how is the pond?"], "pid": "x"}),
             {"content": "I asked the owner about a pond tool."}]
    client, llm = hub(tmp_path, forge["defaults"], steps=steps)
    forge["state"](posts_reset=True)
    r = client.post("/api/chat", json={"text": "check the pond oxygen",
                                       "source": "tf2-dev"})
    assert r.status_code == 200, r.text
    # find_tools result carried the hint for the model
    tool_msgs = [m["content"] for m in llm.chat_requests[1]["messages"]
                 if m["role"] == "tool"]
    assert any("propose_tool" in m for m in tool_msgs)
    # propose_tool was appended at the END of the second request only
    names2 = names_of(llm.chat_requests[1])
    assert names2[-1] == "propose_tool"
    assert "propose_tool" not in names_of(llm.chat_requests[0])
    st = forge["stats"]()
    assert st["proposal_posts"] == 1
    assert st["last_post"]["need"] == "check the fish pond oxygen level"
    assert st["last_post"]["examples"] == ["how is the pond?"]
    assert "find_tools" in st["last_post"]["existing_tool_names"]
    tool_res = [m["content"] for m in llm.chat_requests[2]["messages"]
                if m["role"] == "tool"]
    assert any("Proposal sent. Forge is checking whether it can be built; "
               "the owner will see options on the hub page's Forge tab."
               in m for m in tool_res)


def test_propose_not_offered_on_timer_turns(tmp_path, forge):
    from datetime import UTC, datetime, timedelta
    steps = [call_step("timer", {"prompt": "check the pond oxygen",
                                 "time": "+10m", "label": "pond"}),
             {"content": "set."},
             call_step("find_tools", {"query": "qqqzzz"}),
             {"content": "nothing fits, and I must not propose here."}]
    client, llm = hub(tmp_path, forge["defaults"], steps=steps)
    r = client.post("/api/chat", json={"text": "timer in ten minutes",
                                       "source": "tf2-dev"})
    assert r.status_code == 200, r.text
    client.app.state.timer_scheduler.stop()   # only MY tick fires it
    sched = client.app.state.timer_scheduler
    sched.clock = lambda: datetime.now(UTC) + timedelta(minutes=11)
    sched.tick()
    assert len(llm.chat_requests) >= 4                # the turn really fired
    fired_msgs = [m["content"] for m in llm.chat_requests[3]["messages"]
                  if m["role"] == "tool"]
    assert fired_msgs                                 # find_tools ran
    assert not any("propose_tool" in m for m in fired_msgs)
    assert "propose_tool" not in names_of(llm.chat_requests[3])
    assert forge["stats"]()["proposal_posts"] == 0


# ── permissions ────────────────────────────────────────────────────────────

def test_forge_tools_default_ask_and_owner_override(tmp_path, forge):
    forge["state"](live=["weather_report", "actuator_push"])
    client, _ = hub(tmp_path, forge["defaults"])
    wait_mcp(client)
    rows = {t["name"]: t for t in client.get("/api/tools").json()["tools"]
            if t["name"].startswith("mcp_forge__")}
    ro = rows["mcp_forge__weather_report"]
    assert ro["risk"] == "read"                 # readOnlyHint=True on the wire
    assert ro["permission"] == "ask"            # owner decision 3 overrides it
    assert rows["mcp_forge__actuator_push"]["permission"] == "ask"
    r = client.put("/api/forge/tools/weather_report/permission",
                   json={"permission": "always"})
    assert r.json() == {"ok": True, "name": "mcp_forge__weather_report",
                        "permission": "always"}
    rows = {t["name"]: t for t in client.get("/api/tools").json()["tools"]
            if t["name"].startswith("mcp_forge__")}
    assert rows["mcp_forge__weather_report"]["permission"] == "always"
    assert client.get("/api/forge/tools").json() is not None
    row = [x for x in client.get("/api/forge/tools").json()
           if x["name"] == "weather_report"][0]
    assert row["permission"] == "always"
    assert client.put("/api/forge/tools/weather_report/permission",
                      json={"permission": "nope"}).status_code == 422
    # a chat message can never approve or deploy: no such tool exists
    assert not any(t["name"].endswith(("approve", "deploy"))
                   for t in client.get("/api/tools").json()["tools"])


# ── poller: version, reconnect, events ─────────────────────────────────────

def test_poll_events_publishes_forge_update(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    app = client.app
    forge["state"](proposals={"p0001": {"id": "p0001", "state": "open"}})
    app.state.forge_poller.poll_once()            # seeds the baseline
    evs = [e for e in client.get("/api/events?after=0").json()["events"]
           if e["type"] == "forge_update"]
    assert evs == []                              # first poll: no events
    forge["state"](proposals={"p0001": {"id": "p0001",
                                        "state": "approved"}})
    out = app.state.forge_poller.poll_once()
    assert [e["state"] for e in out["events"]] == ["approved"]
    evs = [e for e in client.get("/api/events?after=0").json()["events"]
           if e["type"] == "forge_update"]
    assert len(evs) == 1 and evs[0]["proposal_id"] == "p0001"
    # unchanged state -> no repeated event
    assert app.state.forge_poller.poll_once()["events"] == []
    assert len([e for e in client.get("/api/events?after=0").json()["events"]
                if e["type"] == "forge_update"]) == 1


def test_poller_reconnect_only_on_version_change(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    p = client.app.state.forge_poller
    assert p.poll_once()["reconnected"] is False  # first poll seeds
    v = rq.get(forge["base"] + "/status", headers={
        "Authorization": "Bear" + f"er {FKEY}"}, timeout=5).json()
    assert p.poll_once()["reconnected"] is False  # same version: no touch
    forge["state"](version_bump=True)
    assert p.poll_once()["reconnected"] is True   # tools_version changed
    assert p.forge._tools_version == v["tools_version"] + 1


def test_deploy_and_retire_routes_resync(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    # full owner chain over the hub routes only (no chat tool for this):
    pid = rq.post(forge["base"] + "/proposals",
                  json={"need": "x", "persona": "riko",
                        "existing_tool_names": []},
                  headers={"Authorization": "Bear" + f"er {FKEY}"},
                  timeout=5).json()["id"]   # real id shape: p000001
    ap = client.post(f"/api/forge/proposals/{pid}/approve",
                     json={"option": "a"})   # TF10: approve PICKS an option
    assert ap.status_code == 200
    bid = ap.json()["build_id"]
    assert client.get(f"/api/forge/builds/{bid}/files").json()["tool_py"]
    r = client.post(f"/api/forge/builds/{bid}/deploy")
    assert r.status_code == 200, r.text
    # the deploy bumped tools_version: the poller (wake()'d by the route)
    # reconnects and the live tool shows up
    wait_mcp(client)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
        if rows.get("forge", {}).get("tools") == 1:
            break
        time.sleep(0.2)
    else:
        raise AssertionError("forge pack never picked up the deployed tool")
    assert client.get("/api/forge/tools").json()[0]["name"] == "weather_report"
    assert client.delete("/api/forge/tools/weather_report").json()["ok"]
    assert client.post("/api/forge/builds/zz/cancel").status_code in (
        404, 409, 502)


# ── units: result caps + revalidation helpers ──────────────────────────────


def test_filter_specs_caps_results_and_drops_violators():
    from hub.tools.registry import ToolSpec

    def make(name, desc):
        return ToolSpec(
            name=f"mcp_forge__{name}", display=name, description=desc,
            parameters={"type": "object", "properties": {}}, source="mcp",
            risk="read", run=lambda args: {"text": "y" * 5000},
            label=lambda args: name, server="forge")
    fc = ForgeClient("http://127.0.0.1:9", "k" + "1")
    fc.note_manifests([
        {"name": "ok_tool", "description": "d", "max_output_chars": 1500,
         "keywords": ["pond"], "input_schema": {}},
        {"name": "bigcap", "description": "d", "max_output_chars": 99999,
         "keywords": [], "input_schema": {}},
        {"name": "bad", "description": "d" * 200, "max_output_chars": 500,
         "keywords": [], "input_schema": {}}])
    assert fc.keywords_snapshot() == ["pond"]
    out = fc.filter_specs([make("ok_tool", "fine"), make("bigcap", "fine"),
                           make("bad", "d" * 200)])
    got = {s.display: s for s in out}
    assert set(got) == {"ok_tool", "bigcap"}
    assert "description" in fc.violations["mcp_forge__bad"]
    # min(manifest 1500, 2000) and min(99999, 2000)
    t1 = got["ok_tool"].run({})["text"]
    t2 = got["bigcap"].run({})["text"]
    assert t1.startswith("y" * 1500) and "capped at 1500 chars" in t1
    assert t2.startswith("y" * 2000) and "capped at 2000 chars" in t2


# ── TF3b: owner sets tool secrets over the hub routes ─────────────────────

API_KEY_VAL = "kitten-" + "secret-value"     # concat: maskers can't eat it


def _propose_approve(client, forge, tool="api_pinger"):
    """Direct forge POST (approve/deploy have no chat tool by design), then
    approve-over-the-HUB-route by picking option 'a' (the fake's scripted
    assessment always answers a forge_tool option a). Returns (pid, bid)."""
    h = {"Authorization": "Bear" + f"er {FKEY}"}
    pid = rq.post(forge["base"] + "/proposals",
                  json={"need": "ping my api", "persona": "riko",
                        "existing_tool_names": []}, headers=h,
                  timeout=5).json()["id"]
    forge["state"](build_tool=tool)
    ap = client.post(f"/api/forge/proposals/{pid}/approve",
                     json={"option": "a"})
    assert ap.status_code == 200, ap.text
    return pid, ap.json()["build_id"]


def test_build_secrets_deploy_gate_and_masking(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    pid, bid = _propose_approve(client, forge)
    # the real forge gates deploy on declared-but-unset secrets: the hub
    # passes the 409 through WITH the missing names (page shows them)
    r = client.post(f"/api/forge/builds/{bid}/deploy")
    assert r.status_code == 409, r.text
    assert r.json()["missing"] == ["API_KEY"]
    assert "secrets" in r.json()["error"].lower()
    # owner sets the secret over the hub route (page body shape)
    r = client.put(f"/api/forge/builds/{bid}/secrets",
                   json={"secrets": {"API_KEY": API_KEY_VAL}})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "secrets": {"API_KEY": {"set": True}}}
    assert API_KEY_VAL not in r.text          # plaintext NEVER comes back
    assert f"/builds/{bid}/secrets" in forge["stats"]()["seen"]
    # deploy now passes the gate
    r = client.post(f"/api/forge/builds/{bid}/deploy")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "api_pinger"
    # and the live row exposes only {NAME: {set: true}}
    r = client.get("/api/forge/tools")
    assert r.status_code == 200
    row = [x for x in r.json() if x["name"] == "api_pinger"][0]
    assert row["secrets"] == {"API_KEY": {"set": True}}
    assert API_KEY_VAL not in r.text


def test_build_secrets_validation(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    _, bid = _propose_approve(client, forge)
    assert client.put("/api/forge/builds/bad id/secrets",
                      json={"secrets": {}}).status_code == 400  # hub id gate
    assert client.put(f"/api/forge/builds/{bid}/secrets",
                      json={"nope": {}}).status_code == 422
    assert client.put(f"/api/forge/builds/{bid}/secrets",
                      json={"secrets": {"API_KEY": 7}}).status_code == 422
    assert client.put(f"/api/forge/builds/{bid}/secrets",
                      json={"secrets": {"NOT_DECLARED": "v"}}
                      ).status_code == 400      # the real forge's 400
    assert client.put(f"/api/forge/builds/zz/secrets",
                      json={"secrets": {"API_KEY": "v"}}
                      ).status_code == 404


def test_tool_secrets_passthrough_never_stored(tmp_path, forge):
    forge["state"](live=["api_pinger"])
    client, _ = hub(tmp_path, forge["defaults"])
    r = client.put("/api/forge/tools/api_pinger",
                   json={"secrets": {"API_KEY": API_KEY_VAL}})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert API_KEY_VAL not in r.text
    rows = client.get("/api/forge/tools").json()
    assert [x for x in rows if x["name"] == "api_pinger"][0]["secrets"] == {
        "API_KEY": {"set": True}}
    # null clears, blank leaves unchanged (the real forge's rules)
    assert client.put("/api/forge/tools/api_pinger",
                      json={"secrets": {"API_KEY": ""}}).status_code == 200
    rows = client.get("/api/forge/tools").json()
    assert [x for x in rows if x["name"] == "api_pinger"][0]["secrets"] == {
        "API_KEY": {"set": True}}
    assert client.put("/api/forge/tools/api_pinger",
                      json={"secrets": {"API_KEY": None}}).status_code == 200
    rows = client.get("/api/forge/tools").json()
    assert [x for x in rows if x["name"] == "api_pinger"][0]["secrets"] == {
        "API_KEY": {"set": False}}
    assert client.put("/api/forge/tools/api_pinger",
                      json={"secrets": {"NOPE": "v"}}).status_code == 400
    assert client.put("/api/forge/tools/api_pinger",
                      json={"secrets": "plaintext"}).status_code == 422


def test_proposals_normalized_to_flat_page_rows(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    h = {"Authorization": "Bear" + f"er {FKEY}"}
    rq.post(forge["base"] + "/proposals",
            json={"need": "measure pond oxygen", "persona": "riko",
                  "examples": ["how is the pond?"],
                  "existing_tool_names": ["get_time"]}, headers=h, timeout=5)
    rows = client.get("/api/forge/proposals").json()
    assert isinstance(rows, list) and rows
    p = rows[0]
    # the real forge nests the text under body; the hub flattens it so the
    # page keeps reading p.need / p.examples / p.tools
    assert p["need"] == "measure pond oxygen"
    assert p["examples"] == ["how is the pond?"]
    assert p["tools"] == ["get_time"]
    # TF9/T state machine: the fake auto-assesses, so the row lands in
    # `assessed` WITH the assessment (options ride the row for the page)
    assert p["state"] == "assessed"
    a = p.get("assessment") or {}
    assert [o["id"] for o in a.get("options") or []] == ["a", "b", "c"]
    one = client.get(f"/api/forge/proposals/{p['id']}").json()
    assert one["need"] == "measure pond oxygen"


# ── TF10: feasibility check (assess), options, handoff, settings ──────────

def _fh():
    return {"Authorization": "Bear" + f"er {FKEY}"}


def _post_proposal(forge, need="watch my mailbox", persona="riko") -> str:
    return rq.post(forge["base"] + "/proposals",
                   json={"need": need, "persona": persona,
                         "existing_tool_names": []},
                   headers=_fh(), timeout=5).json()["id"]


def test_assess_and_approve_option_gates(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    pid = _post_proposal(forge)
    # TF9: approve PICKS an option; unknown option = the forge's own 400
    assert client.post(f"/api/forge/proposals/{pid}/approve",
                       json={"option": "zz"}).status_code == 400
    # a proposal without option is refused by the forge too
    assert client.post(f"/api/forge/proposals/{pid}/approve",
                       json={}).status_code == 400
    # hub-side shape gate (never leaves the hub)
    assert client.post(f"/api/forge/proposals/{pid}/approve",
                       json={"option": "bad option!"}).status_code == 422
    # re-assessing an assessed proposal is the forge's 409, passed through
    assert client.post(f"/api/forge/proposals/{pid}/assess").status_code == 409
    # hub_builtin option: HAND OFF (no build, no cost) — TF9 owner decision 8
    ap = client.post(f"/api/forge/proposals/{pid}/approve",
                     json={"option": "b"})
    assert ap.status_code == 200 and ap.json()["state"] == "handoff"
    assert client.get(f"/api/forge/proposals/{pid}").json()["state"] \
        == "handoff"
    # a handed-off proposal is neither approvable nor assessable anymore
    assert client.post(f"/api/forge/proposals/{pid}/approve",
                       json={"option": "a"}).status_code == 409


def test_assess_failed_retry_and_cap(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    forge["state"](assess_result="fail")
    pid = _post_proposal(forge, persona="")   # no persona: never notes
    assert client.get(f"/api/forge/proposals/{pid}").json()["state"] \
        == "assess_failed"
    st = rq.get(forge["base"] + "/status", headers=_fh(), timeout=5).json()
    assert st["caps"]["assessments_per_day"] == 10   # TF9 default
    assert st["assessments_today"] == 1              # the auto-assess counted
    # TF11 (matches the REAL forge): POST /assess only checks the state,
    # queues the worker and answers 202 {state:<pre>, assess:"queued"};
    # the hub flattens that to 200 + the forge body. The per-day cap is
    # spent in the WORKER — an over-cap retry lands back on assess_failed
    # with "daily assessment cap" as the row error.
    forge["state"](assessments_today=10)
    r = client.post(f"/api/forge/proposals/{pid}/assess")
    assert r.status_code == 200 and r.json()["assess"] == "queued"
    assert r.json()["state"] == "assess_failed"      # the PRE-retry state
    row = client.get(f"/api/forge/proposals/{pid}").json()
    assert row["state"] == "assess_failed"
    assert "daily assessment cap" in str(row.get("error"))
    forge["state"](assessments_today=0, assess_result="")
    r = client.post(f"/api/forge/proposals/{pid}/assess")
    assert r.status_code == 200 and r.json()["assess"] == "queued"
    assert client.get(f"/api/forge/proposals/{pid}").json()["state"] \
        == "assessed"
    # and it is approvable now
    ap = client.post(f"/api/forge/proposals/{pid}/approve",
                     json={"option": "a"})
    assert ap.status_code == 200 and ap.json()["build_id"]


def test_status_badge_counts_assessed(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    _post_proposal(forge)                   # assessed = awaiting approval
    forge["state"](assess_result="fail")
    _post_proposal(forge, persona="")       # assess_failed = awaiting retry
    st = client.get("/api/forge/status").json()
    assert st["proposals_awaiting"] == 2


def _bus_forge_events(client, after):
    """forge_update events on the hub bus after cursor `after`. The hub's
    background poller (0.2 s in tests; hub routes also poller.wake()) may
    drain poll_once() before the test calls it — the bus is the race-free
    record."""
    body = client.get(f"/api/events?after={after}&wait=0").json()
    fe = [e for e in body.get("events", []) if e["type"] == "forge_update"]
    return fe, body.get("last", after)


def _bus_wait(client, after, want, timeout=10):
    import time as _t
    deadline = _t.monotonic() + timeout
    cur = after
    seen = []
    while _t.monotonic() < deadline:
        fe, cur = _bus_forge_events(client, cur)
        seen += [(e.get("build_id") or e.get("proposal_id"), e["state"])
                 for e in fe]
        if tuple(want) in seen:
            return seen, cur
        _t.sleep(0.1)
    return seen, cur


def test_poller_events_assess_handoff_failed(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    p = client.app.state.forge_poller
    p.poll_once()                                    # seeds the baseline
    _, cur = _bus_forge_events(client, 0)
    forge["state"](assess_result="")
    pid2 = _post_proposal(forge)                     # auto-assessed
    forge["state"](assess_result="fail")
    pid3 = _post_proposal(forge, persona="")         # assess_failed
    seen, cur = _bus_wait(client, cur, (pid2, "assessed"))
    assert (pid2, "assessed") in seen
    assert (pid3, "assess_failed") in seen
    # hub_builtin approval -> handoff event (approve route wakes the poller)
    assert client.post(f"/api/forge/proposals/{pid2}/approve",
                       json={"option": "c"}).status_code == 200
    seen, cur = _bus_wait(client, cur, (pid2, "handoff"))
    assert (pid2, "handoff") in seen
    # a failed build fails the proposal too — BOTH cards show the reason
    forge["state"](assess_result="", build_tool="weather_report")
    pid4 = _post_proposal(forge)
    bid = client.post(f"/api/forge/proposals/{pid4}/approve",
                      json={"option": "a"}).json()["build_id"]
    forge["state"](build={bid: {"state": "failed", "error":
                                "planner exploded"}})
    seen, cur = _bus_wait(client, cur, (pid4, "failed"))
    assert (bid, "failed") in seen
    prow = client.get(f"/api/forge/proposals/{pid4}").json()
    assert prow["state"] == "failed"
    assert "planner exploded" in str(prow.get("error"))
    rows = {r["id"]: r for r in client.get("/api/forge/proposals").json()}
    assert "planner exploded" in str(rows[pid4].get("error"))


def test_assessment_note_next_person_turn_only(tmp_path, forge):
    import json as _json
    from datetime import UTC, datetime, timedelta
    steps = [
        call_step("timer", {"prompt": "check the mail", "time": "+10m",
                            "label": "mail"}),
        {"content": "timer set."},                # person turn 1 (no note yet)
        {"content": "timer turn."},               # fired timer turn
        {"content": "options explained."},        # person turn 2 — THE note
        {"content": "and now?"},                  # person turn 3 — consumed
    ]
    client, llm = hub(tmp_path, forge["defaults"], steps=steps)
    poller = client.app.state.forge_poller
    poller.poll_once()
    r = client.post("/api/chat", json={"text": "remind me in ten minutes",
                                       "source": "tf2-dev"})
    assert r.status_code == 200, r.text
    # the proposal she proposed reaches `assessed` -> exactly one note queued
    pid = _post_proposal(forge)
    poller.poll_once()
    # the timer fires FIRST: a timer turn neither shows nor consumes it
    client.app.state.timer_scheduler.stop()
    sched = client.app.state.timer_scheduler
    sched.clock = lambda: datetime.now(UTC) + timedelta(minutes=11)
    sched.tick()
    fired = [m for m in llm.chat_requests[2]["messages"]
             if m["role"] == "system"]
    assert not any("Forge checked your proposal" in str(m.get("content"))
                   for m in fired)
    # next person-originated turn: the note rides the VOLATILE system
    # message (the LAST one), and only once
    r = client.post("/api/chat", json={"text": "anything new?",
                                       "source": "tf2-dev"})
    assert r.status_code == 200, r.text
    req = llm.chat_requests[3]
    sysm = [m for m in req["messages"] if m["role"] == "system"]
    note = ("Forge checked your proposal 'Build a mail watcher tool': An "
            "IMAP watcher fits with changes: the bridge must be reachable "
            "on the LAN. Options are on the Forge tab.")
    assert len(note) <= 300
    assert any(note in str(m["content"]) for m in sysm)
    assert sysm.index([m for m in sysm if note in str(m["content"])][0]) \
        == len(sysm) - 1               # volatile tail, recall stays last
    # PROMPT CACHE: the always-set/stable prefix (messages[0]) and the
    # tools array are BYTE-IDENTICAL to the note-less person turn before
    assert req["messages"][0]["content"] \
        == llm.chat_requests[0]["messages"][0]["content"]
    assert _json.dumps(req["tools"], sort_keys=True) \
        == _json.dumps(llm.chat_requests[0]["tools"], sort_keys=True)
    # consumed once: the next person turn has no note anywhere
    client.post("/api/chat", json={"text": "and now?", "source": "tf2-dev"})
    req2 = llm.chat_requests[4]
    assert not any("Forge checked your proposal" in str(m.get("content"))
                   for m in req2["messages"] if m["role"] == "system")


def test_note_builder_caps_and_once_per_proposal(tmp_path, forge):
    from hub.forge import ASSESS_NOTE_MAX, assessment_note
    row = {"persona": "riko", "need": "n",
           "assessment": {"summary": "s" * 400,
                          "options": [{"id": "a", "title": "t" * 120}]}}
    note = assessment_note("riko", row)
    assert note and len(note) <= ASSESS_NOTE_MAX
    assert assessment_note("", row) == ""           # no persona, no note
    fc = ForgeClient("http://127.0.0.1:9", "k")
    assert fc.queue_assessment_note("riko", "p1", note) is True
    assert fc.queue_assessment_note("riko", "p1", note) is False  # once only
    assert fc.take_assessment_note("riko") == note
    assert fc.take_assessment_note("riko") == ""     # consumed once


def test_settings_endpoints_hostkeys_deploy_gate(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    pid = _post_proposal(forge)
    forge["state"](build_tool="mail_watcher")
    ap = client.post(f"/api/forge/proposals/{pid}/approve",
                     json={"option": "a"})
    assert ap.status_code == 200, ap.text
    bid = ap.json()["build_id"]
    b = client.get(f"/api/forge/builds/{bid}").json()
    assert b["manifest"]["settings"] == ["MAIL_HOST"]      # manifest v2
    files = client.get(f"/api/forge/builds/{bid}/files").json()
    assert files["endpoints"][0]["proto"] == "imap"        # TF9 files answer
    # deploy gates on the declared settings AND the secrets (TF9)
    r = client.post(f"/api/forge/builds/{bid}/deploy")
    assert r.status_code == 409, r.text
    # TF11: the hub forwards BOTH forge lists — secrets under `missing`,
    # settings under `missing_set` (the message names both, so the page
    # shows both hints)
    assert sorted(r.json()["missing"]) == ["MAIL_PASS", "MAIL_USER"]
    assert sorted(r.json()["missing_set"]) == ["MAIL_HOST"]
    assert "secrets" in r.json()["error"] and "settings" in r.json()["error"]
    # hub route: page wrapper -> FLAT forge body; visible values
    assert client.put(f"/api/forge/builds/{bid}/settings",
                      json={"nope": {}}).status_code == 422
    assert client.put(f"/api/forge/builds/{bid}/settings",
                      json={"settings": {"MAIL_HOST": 7}}).status_code == 422
    assert client.put(f"/api/forge/builds/{bid}/settings",
                      json={"settings": {"BAD NAME": "x"}}).status_code == 422
    r = client.put(f"/api/forge/builds/{bid}/settings",
                   json={"settings": {"NOPE": "x"}})
    assert r.status_code == 400                            # the forge's 400
    r = client.put(f"/api/forge/builds/{bid}/settings",
                   json={"settings": {"MAIL_HOST": "mail.example"}})
    assert r.status_code == 200 and "mail.example" in r.text  # VISIBLE
    for s in ("MAIL_USER", "MAIL_PASS"):
        assert client.put(f"/api/forge/builds/{bid}/secrets",
                          json={"secrets": {s: "v"}}).status_code == 200
    assert client.post(f"/api/forge/builds/{bid}/deploy").status_code == 200
    rows = {x["name"]: x for x in client.get("/api/forge/tools").json()}
    assert rows["mail_watcher"]["settings"] == {"MAIL_HOST": "mail.example"}
    assert rows["mail_watcher"]["manifest"]["endpoints"][0]["id"] == "bridge"
    # live rows: settings stay visible and editable over PUT /tools/{name}
    r = client.put("/api/forge/tools/mail_watcher",
                   json={"settings": {"MAIL_HOST": "smtp.example"}})
    assert r.status_code == 200, r.text
    rows = {x["name"]: x for x in client.get("/api/forge/tools").json()}
    assert rows["mail_watcher"]["settings"]["MAIL_HOST"] == "smtp.example"
    assert client.put("/api/forge/tools/mail_watcher",
                      json={"settings": {"MAIL_HOST": 7}}).status_code == 422
    assert client.put("/api/forge/tools/mail_watcher",
                      json={"settings": {"NOPE": "v"}}).status_code == 400
    # null clears a setting (same rule as secrets)
    assert client.put("/api/forge/tools/mail_watcher",
                      json={"settings": {"MAIL_HOST": None}}).status_code == 200
    rows = {x["name"]: x for x in client.get("/api/forge/tools").json()}
    assert rows["mail_watcher"]["settings"]["MAIL_HOST"] is None


def test_ssh_endpoint_host_keys_on_the_card(tmp_path, forge):
    client, _ = hub(tmp_path, forge["defaults"])
    pid = _post_proposal(forge, need="back up the NAS")
    forge["state"](build_tool="ssh_backup")
    bid = client.post(f"/api/forge/proposals/{pid}/approve",
                      json={"option": "a"}).json()["build_id"]
    files = client.get(f"/api/forge/builds/{bid}/files").json()
    # TF9: the review card shows the pinned ssh host key fingerprint
    assert files["endpoints"][0]["proto"] == "ssh"
    assert files["endpoints"][0]["access"] == "write"
    assert files["ssh_host_keys"]["nas"].startswith("SHA256:")
