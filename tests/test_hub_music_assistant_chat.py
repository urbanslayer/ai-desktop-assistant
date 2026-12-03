"""Round MA1 through a real chat turn (docs/MUSIC_ASSISTANT.md): a Show
that registers only a Music Assistant player (no tidal_play_local, as from
round MA2 on) still gets tidal_play offered and its music_default hint (round MA6a: the
Music Assistant line, TIDAL by default) in the VOLATILE block; the desktop
never does. Fake LLM + the
contract-built fake HA (tests/fake_ha_music_assistant.py)."""
import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import FAKE_TOKEN, FakeHAMusicAssistant
from hub.server import create_app
from test_hub_brain import FakeHubLLM


@pytest.fixture
def fake_llm():
    server = FakeHubLLM()
    yield server
    server.stop()


@pytest.fixture
def ha():
    srv = FakeHAMusicAssistant()
    yield srv
    srv.stop()


def _volatile(req):
    return "\n\n".join(m["content"] for m in req["messages"][1:-1]
                       if m.get("role") == "system")


def test_show_with_only_an_ma_player_gets_tidal_and_its_hint(
        tmp_path, fake_llm, ha, monkeypatch):
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)
    app = create_app(
        tmp_path / "hubma",
        llm_defaults={"base_url": fake_llm.base_url, "model": "auto",
                      "max_tokens": 1024},
        tools_defaults={"enabled": True},
        tidal_defaults={"client_id": "CID", "client_secret": "SECRET"},
        mcp_defaults={"ha_url": ha.url, "ha_token": FAKE_TOKEN})
    c = TestClient(app)
    r = c.post("/api/clients/show1/register", json={
        "name": "Echo Show", "kind": "android", "tools": [],
        "prefs": {"music_default": "tidal"},
        "music_player": {"kind": "sendspin", "name": "Riko Show"}})
    assert r.status_code == 200, r.text
    assert app.state.music_assistant.available() is True   # prime cache
    fake_llm.chat_requests.clear()
    r = c.post("/api/chat", json={"persona": "riko",
                                  "text": "play some music",
                                  "source": "android"})
    assert r.status_code == 200, r.text
    req = fake_llm.chat_requests[-1]
    names = [t["function"]["name"] for t in req.get("tools") or []]
    assert "tidal_play" in names
    assert "plays music through Music Assistant (TIDAL by default)" in _volatile(req)
    assert "plays music through Music Assistant (TIDAL by default)" not in \
        req["messages"][0]["content"]
    fake_llm.chat_requests.clear()
    r = c.post("/api/chat", json={"persona": "riko",
                                  "text": "play some music",
                                  "source": "desktop"})
    assert r.status_code == 200, r.text
    assert "plays music through Music Assistant (TIDAL by default)" not in \
        _volatile(fake_llm.chat_requests[-1])
