"""POST /api/touch (docs/TOUCH.md) against the hub TestClient + FakeHubLLM.

The heart of this file is the *fast path* proof: for mode off, cooldown,
the 10-minute limit, busy and always-silent kinds the fake LLM must not
have received a single chat request. Then: the spoken round trip, the
history note shape, and the settings round-trip.
"""
import pytest
from fastapi.testclient import TestClient

from hub.server import create_app
from test_hub_brain import FakeHubLLM
from test_hub_api import VRM_BYTES, add_persona, make_client  # noqa: F401


@pytest.fixture
def fake_llm():
    server = FakeHubLLM()
    yield server
    server.stop()


@pytest.fixture
def client(tmp_path, fake_llm):
    return make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url,
                                               "model": "auto", "max_tokens": 1024})


def touch(client, kind, **kw):
    body = {"kind": kind, "source": "desktop"}
    body.update(kw)
    return client.post("/api/touch", json=body)


def touch_settings(client):
    return client.get("/api/settings").json()["touch"]


# ── contract errors ────────────────────────────────────────────────────────

def test_unknown_kind_400(client, fake_llm):
    r = touch(client, "boop")
    assert r.status_code == 400
    assert r.json() == {"detail": "unknown touch kind: boop"}
    assert fake_llm.chat_requests == []


def test_unknown_persona_404(client):
    r = touch(client, "pat", persona="nobody")
    assert r.status_code == 404
    assert r.json() == {"detail": "no persona 'nobody'"}


def test_bad_body_400(client):
    assert client.post("/api/touch", json=["not", "a", "dict"]).status_code == 400


# ── settings defaults + round-trip ─────────────────────────────────────────

def test_touch_settings_defaults_and_round_trip(client):
    st = client.get("/api/settings").json()
    # docs/TOUCH.md defaults: quiet -> 45 s / 4 per 10 min; R4 zone
    # feelings default to blank (= off); R5 zone lane -> 10 s / 20;
    # R7 zone names default to blank (= built-in name)
    assert st["touch"] == {"mode": "quiet", "cooldown_s": 45, "max_per_10min": 4,
                           "zone_cooldown_s": 10, "zone_max_per_10min": 20,
                           "zone_feelings": {"upper_chest": "", "lower_waist": ""},
                           "zone_names": {"upper_chest": "", "lower_waist": ""}}
    assert all(v == "default" for k, v in st["touch_source"].items()
               if k not in ("zone_feelings", "zone_names"))
    assert st["touch_source"]["zone_feelings"] == {"upper_chest": "default",
                                                   "lower_waist": "default"}
    assert st["touch_source"]["zone_names"] == {"upper_chest": "default",
                                                "lower_waist": "default"}
    assert st["defaults"]["touch"] == st["touch"]

    # chatty with NO saved numbers gets the chatty defaults (15 s / 12);
    # the zone lane defaults are the SAME in every mode (R5)
    r = client.put("/api/settings", json={"touch": {"mode": "chatty"}})
    assert r.json()["touch"] == {"mode": "chatty", "cooldown_s": 15,
                                 "max_per_10min": 12,
                                 "zone_cooldown_s": 10, "zone_max_per_10min": 20,
                                 "zone_feelings": {"upper_chest": "",
                                                   "lower_waist": ""},
                                 "zone_names": {"upper_chest": "",
                                                "lower_waist": ""}}
    assert r.json()["touch_source"]["mode"] == "saved"

    r = client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                    "cooldown_s": 2.5,
                                                    "max_per_10min": 2}})
    assert r.status_code == 200
    assert r.json()["touch"] == {"mode": "chatty", "cooldown_s": 2.5,
                                 "max_per_10min": 2,
                                 "zone_cooldown_s": 10, "zone_max_per_10min": 20,
                                 "zone_feelings": {"upper_chest": "",
                                                   "lower_waist": ""},
                                 "zone_names": {"upper_chest": "",
                                                "lower_waist": ""}}
    assert all(v == "saved" for k, v in r.json()["touch_source"].items()
               if k not in ("zone_feelings", "zone_names",
                            "zone_cooldown_s", "zone_max_per_10min"))
    # the zone lane keys were not sent, so they stay "default" (R5)
    assert r.json()["touch_source"]["zone_cooldown_s"] == "default"
    assert r.json()["touch_source"]["zone_max_per_10min"] == "default"
    # R7: a saved zone name reports per-zone, not per-key
    assert client.put("/api/settings",
                      json={"touch": {"zone_names": {"upper_chest": "chest"}}}
                      ).status_code == 200
    assert client.get("/api/settings").json()["touch_source"]["zone_names"] == \
        {"upper_chest": "saved", "lower_waist": "default"}
    # reset returns to defaults (R7: zone_names back to blanks)
    r = client.post("/api/settings/reset", json={"touch": True})
    assert r.json()["touch"] == {"mode": "quiet", "cooldown_s": 45,
                                 "max_per_10min": 4,
                                 "zone_cooldown_s": 10, "zone_max_per_10min": 20,
                                 "zone_feelings": {"upper_chest": "",
                                                   "lower_waist": ""},
                                 "zone_names": {"upper_chest": "",
                                                "lower_waist": ""}}
    assert r.json()["touch_source"]["zone_names"] == {"upper_chest": "default",
                                                      "lower_waist": "default"}


def test_touch_settings_validation(client):
    assert client.put("/api/settings", json={"touch": {"mode": "loud"}}).status_code == 422
    assert client.put("/api/settings", json={"touch": {"cooldown_s": -1}}).status_code == 422
    assert client.put("/api/settings", json={"touch": {"max_per_10min": "6"}}).status_code == 422
    assert client.put("/api/settings", json={"touch": 7}).status_code == 422
    # R5: the zone lane pair validates exactly like the general pair
    assert client.put("/api/settings",
                      json={"touch": {"zone_cooldown_s": True}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_cooldown_s": -1}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_cooldown_s": 3601}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_cooldown_s": "10"}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_max_per_10min": True}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_max_per_10min": -1}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_max_per_10min": 101}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_max_per_10min": "20"}}).status_code == 422
    # a 422 leaves the stored touch settings untouched
    assert client.put("/api/settings",
                      json={"touch": {"zone_cooldown_s": 7}}).status_code == 200
    assert client.put("/api/settings",
                      json={"touch": {"zone_cooldown_s": 3601,
                                      "zone_max_per_10min": 3}}).status_code == 422
    st = client.get("/api/settings").json()["touch"]
    assert st["zone_cooldown_s"] == 7 and st["zone_max_per_10min"] == 20


# ── fast paths: NO LLM call is made ────────────────────────────────────────

def test_mode_off_is_fast_and_silent(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "off"}})
    for kind, kw in [("pat", {}), ("tickle", {}), ("release", {"held_ms": 9000})]:
        r = touch(client, kind, **kw).json()
        assert r == {"ok": True, "reacted": False, "spoke": False, "text": "",
                     "emotion": "neutral", "actions": [], "audio_url": None,
                     "audio_stream_url": None,
                     "reason": "off", "detail": "mode_off",
                     "state_version": r["state_version"]}
    assert fake_llm.chat_requests == []


def test_grab_and_action_never_speak_even_chatty(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    for kind in ("grab", "action", "sit", "stand"):
        r = touch(client, kind).json()
        assert r["spoke"] is False and r["detail"] == "silent_kind"
    # chatty: poke DOES speak (every kind but grab/action/sit/stand)
    fake_llm.reply = "[surprise] Eek!"
    r = touch(client, "poke").json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert len(fake_llm.chat_requests) == 1


def test_quiet_speaks_only_pat_tickle_and_long_release(client, fake_llm):
    client.put("/api/settings", json={"touch": {"cooldown_s": 0}})
    r = touch(client, "release", held_ms=1000).json()   # short release: quiet -> silent
    assert r["reason"] == "quiet" and r["detail"] == "silent_kind"
    r = touch(client, "stand").json()                   # sit/stand never speak
    assert r["reason"] == "quiet" and r["detail"] == "silent_kind"
    r = touch(client, "poke").json()                    # quiet: poke stays page-local
    assert r["reason"] == "quiet"
    r = touch(client, "release", held_ms=3000).json()   # > 3 s, strictly
    assert r["reason"] == "quiet"
    assert fake_llm.chat_requests == []
    fake_llm.reply = "[happy] Finally, hands off!"
    r = touch(client, "release", held_ms=3001).json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert len(fake_llm.chat_requests) == 1


def test_cooldown_fast_path(client, fake_llm):
    fake_llm.reply = "[happy] Hey hey!"
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60}})
    assert touch(client, "pat").json()["reason"] == "llm"
    n = len(fake_llm.chat_requests)
    r = touch(client, "pat").json()                     # 60 s cooldown, now
    assert r["reason"] == "cooldown" and r["reacted"] is False
    assert len(fake_llm.chat_requests) == n             # no second LLM call
    # silent kinds never reset or ride the cooldown: grab stays silent_kind
    assert touch(client, "grab").json()["reason"] == "silent_kind"


def test_rate_limit_window(client, fake_llm):
    fake_llm.reply = "[happy] Mrrp!"
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "max_per_10min": 2}})
    assert touch(client, "pat").json()["reason"] == "llm"
    assert touch(client, "pat").json()["reason"] == "llm"
    r = touch(client, "tickle").json()
    assert r["reason"] == "limit" and r["spoke"] is False
    n = len(fake_llm.chat_requests)
    touch(client, "pat")
    assert len(fake_llm.chat_requests) == n             # capped: no LLM
    # max 0 = never speak
    client.put("/api/settings", json={"touch": {"max_per_10min": 0}})
    assert touch(client, "pat").json()["reason"] == "limit"


def test_busy_fast_path(client, fake_llm):
    lock = client.app.state.persona_lock_for("riko")
    assert lock.acquire(blocking=False)
    try:
        r = touch(client, "pat").json()
        assert r["reason"] == "busy" and r["reacted"] is False
    finally:
        lock.release()
    assert fake_llm.chat_requests == []


def test_llm_failure_is_silent(client, fake_llm):
    fake_llm.fail = True
    r = touch(client, "pat").json()
    assert r["spoke"] is False and r["reason"] == "llm_error"


# ── the real spoken round trip ─────────────────────────────────────────────

def test_spoken_round_trip_history_and_prompt(client, fake_llm):
    fake_llm.reply = "[happy] Senpai! Careful with the hair!"
    r = touch(client, "pat").json()
    assert r["ok"] and r["reacted"] and r["spoke"] and r["reason"] == "llm"
    assert r["text"] == "Senpai! Careful with the hair!"
    assert r["emotion"] == "happy" and r["actions"] == []
    assert r["audio_url"] is None          # tts off by default (no base_url)

    # the model got the touch as the LAST user turn, no tools
    req = fake_llm.chat_requests[-1]
    assert "tools" not in req or not req.get("tools")
    msgs = req["messages"]
    assert msgs[-1]["role"] == "user"
    assert "patted your head" in msgs[-1]["content"]
    assert "ONE short" in msgs[0]["content"]

    # history: grey system note + assistant reaction, NO fake user message
    hist = client.get("/api/history?persona=riko").json()["messages"]
    notes = [m for m in hist if m["role"] == "system"]
    assert len(notes) == 1
    assert notes[0]["content"] == "owner touched: patted her head (quiet)"
    assert notes[0]["source"] == "touch"
    assert notes[0]["meta"]["touch"]["kind"] == "pat"
    replies = [m for m in hist if m["role"] == "assistant" and m["source"] == "touch"]
    assert len(replies) == 1
    assert replies[0]["content"] == "Senpai! Careful with the hair!"
    assert replies[0]["emotion"] == "happy"
    assert replies[0]["meta"]["touch"]["kind"] == "pat"
    assert not [m for m in hist if m["role"] == "user"]


def test_silent_touch_still_lands_in_history(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "off"}})
    touch(client, "tickle")
    hist = client.get("/api/history?persona=riko").json()["messages"]
    assert [m["role"] for m in hist] == ["system", "assistant"]
    assert hist[0]["content"] == "owner touched: tickled her (off)"
    assert hist[1]["meta"]["touch"]["silent"] is True
    assert hist[1]["meta"]["touch"]["reason"] == "mode_off"
    assert hist[0]["meta"]["touch"]["note"] is True
    assert fake_llm.chat_requests == []


def test_hub_event_rides_the_reaction_prompt(client, fake_llm):
    """R2 hub chunk: the page zone's hub_event payload reaches the Hub LLM —
    appended to the reaction prompt (the last user turn) and recorded in the
    stored note's meta. An absent payload keeps the pre-R2 prompt shape."""
    from hub.touch import reaction_prompt
    # pure seam first: the event string is in the prompt when set, absent
    # when not — and the no-event prompt is byte-identical to pre-R2.
    p = reaction_prompt("poke", None, "upper_chest", "Chest_Patted")
    assert "Chest_Patted" in p and "hub event" in p
    assert reaction_prompt("poke", None, "upper_chest") == \
        reaction_prompt("poke", None, "upper_chest", None)

    fake_llm.reply = "[happy] Mrrrow!"
    client.put("/api/settings", json={"touch": {"mode": "chatty"}})  # poke speaks only in chatty
    r = touch(client, "poke", part="upper_chest",
              hub_event="Chest_Patted").json()
    assert r["ok"] and r["spoke"] and r["reason"] == "llm"

    msgs = fake_llm.chat_requests[-1]["messages"]
    assert msgs[-1]["role"] == "user"
    assert "Chest_Patted" in msgs[-1]["content"]
    assert "hub event" in msgs[-1]["content"]

    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert note["meta"]["touch"]["hub_event"] == "Chest_Patted"

    # absent payload: the prompt carries no hub-event clause (pre-R2 shape)
    fake_llm.chat_requests.clear()
    client.put("/api/settings",
               json={"touch": {"mode": "chatty", "cooldown_s": 0}})
    touch(client, "pat")
    msgs2 = fake_llm.chat_requests[-1]["messages"]
    assert "hub event" not in msgs2[-1]["content"]


def test_touch_uses_named_persona_not_active(client, fake_llm):
    add_persona(client, "Asuka")
    fake_llm.reply = "Hmph!"
    r = touch(client, "pat", persona="asuka")
    # reaction stored on asuka, chat stays on riko
    hist = client.get("/api/history?persona=asuka").json()["messages"]
    assert any(m["role"] == "system" for m in hist)
    assert not client.get("/api/history?persona=riko").json()["messages"]


# ── auth (same bearer rule as every other route) ──────────────────────────

def test_touch_requires_key(tmp_path):
    client = make_client(tmp_path, api_key="secret", default_auth=False)
    assert client.post("/api/touch", json={"kind": "pat"}).status_code == 401
