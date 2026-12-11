"""R3 hub chunk: per-zone verbatim touch replies (docs/TOUCH.md "R3 hub
notes").

Covers the pure gate(force_speak) seam, the zone_replies settings
validation/merge, the verbatim path (stored as-is, NO LLM call), the
`speak` flag for zone parts, and the cooldown shared with LLM touch
reactions.
"""
import pytest

from hub.touch import ZONE_REPLY_MAX, gate
from test_hub_brain import FakeHubLLM
from test_hub_api import make_client  # noqa: F401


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


def set_zone(client, zone, text):
    return client.put("/api/settings",
                      json={"touch": {"zone_replies": {zone: text}}})


# ── gate() force_speak (pure seam) ─────────────────────────────────────────

def gate_kwargs(**over) -> dict:
    base = dict(cooldown_s=45.0, last_spoken_iso=None, now_epoch=1000.0,
                spoken_in_window=0, max_per_10min=4, busy=False)
    base.update(over)
    return base


def test_gate_force_speak_opens_quiet_poke():
    # quiet mode: poke is page-local without force, spoken with it
    assert gate("quiet", "poke", None, **gate_kwargs()) == "silent_kind"
    assert gate("quiet", "poke", None, force_speak=True,
                **gate_kwargs()) == "llm"
    # kinds that already speak are unaffected by the flag
    assert gate("quiet", "pat", None, force_speak=True,
                **gate_kwargs()) == "llm"
    # and the flag never speaks in mode off (checked below) nor changes
    # the no-force behaviour of any kind
    assert gate("quiet", "grab", None, **gate_kwargs()) == "silent_kind"


def test_gate_force_speak_still_loses_to_mode_cooldown_limit_busy():
    recent = "1970-01-01T00:16:40Z"      # == now_epoch 1000.0
    # mode off wins even with force, and before everything else
    assert gate("off", "pat", None, force_speak=True,
                **gate_kwargs()) == "mode_off"
    assert gate("off", "poke", None, force_speak=True,
                **gate_kwargs(last_spoken_iso=recent, busy=True)) == "mode_off"
    # cooldown wins over the forced speech
    assert gate("quiet", "poke", None, force_speak=True,
                **gate_kwargs(last_spoken_iso=recent)) == "cooldown"
    # limit wins
    assert gate("quiet", "poke", None, force_speak=True,
                **gate_kwargs(spoken_in_window=4, max_per_10min=4)) == "limit"
    # busy wins
    assert gate("quiet", "poke", None, force_speak=True,
                **gate_kwargs(busy=True)) == "busy"


# ── zone_replies settings ──────────────────────────────────────────────────

def test_zone_replies_defaults(client):
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_replies"] == {"upper_chest": "", "lower_waist": ""}
    assert st["touch_source"]["zone_replies"] == {"upper_chest": "default",
                                                  "lower_waist": "default"}


def test_zone_replies_validation(client):
    assert client.put("/api/settings",
                      json={"touch": {"zone_replies": "hi"}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_replies": {"head": "hi"}}}
                      ).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_replies": {"upper_chest": 7}}}
                      ).status_code == 422
    # over the cap is a 422, never a silent truncation
    assert client.put("/api/settings",
                      json={"touch": {"zone_replies":
                                      {"upper_chest": "x" * (ZONE_REPLY_MAX + 1)}}}
                      ).status_code == 422
    # exactly the cap is fine
    assert client.put("/api/settings",
                      json={"touch": {"zone_replies":
                                      {"upper_chest": "y" * ZONE_REPLY_MAX}}}
                      ).status_code == 200
    # the failed PUTs saved nothing
    st = client.get("/api/settings").json()["touch"]["zone_replies"]
    assert st["upper_chest"] == "y" * ZONE_REPLY_MAX
    assert st["lower_waist"] == ""


def test_zone_replies_merge_clear_and_clean(client):
    assert set_zone(client, "upper_chest", "  Hee hee!  ").status_code == 200
    assert set_zone(client, "lower_waist", "Mrrp~").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_replies"] == {"upper_chest": "Hee hee!",
                                           "lower_waist": "Mrrp~"}
    assert st["touch_source"]["zone_replies"] == {"upper_chest": "saved",
                                                  "lower_waist": "saved"}
    # partial update must not wipe the other zone
    assert set_zone(client, "upper_chest", "Oh!").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_replies"] == {"upper_chest": "Oh!",
                                           "lower_waist": "Mrrp~"}
    # "" clears that zone only
    assert set_zone(client, "upper_chest", "").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_replies"] == {"upper_chest": "",
                                           "lower_waist": "Mrrp~"}
    # control characters are stripped and the value trimmed on save
    assert set_zone(client, "lower_waist", "\x00 Hi\x1f there\t").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_replies"]["lower_waist"] == "Hi there"


# ── the verbatim path ──────────────────────────────────────────────────────

def test_zone_reply_speaks_verbatim_without_llm(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    assert set_zone(client, "upper_chest", "Hee hee, that tickles!").status_code == 200
    r = touch(client, "pat", part="upper_chest").json()
    assert r["ok"] and r["spoke"] is True and r["reacted"] is True
    assert r["text"] == "Hee hee, that tickles!"
    assert r["reason"] == "zone_reply" and r["detail"] == "zone_reply"
    assert r["emotion"] == "neutral" and r["actions"] == []
    assert r["audio_url"] is None          # tts off by default (no base_url)
    assert fake_llm.chat_requests == []    # NO LLM call

    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert note["source"] == "touch"
    assert note["meta"]["touch"]["reason"] == "zone_reply"
    assert note["meta"]["touch"]["note"] is True
    row = next(m for m in hist if m["role"] == "assistant")
    assert row["source"] == "touch"
    assert row["content"] == "Hee hee, that tickles!"   # stored AS-IS
    assert row["meta"]["touch"]["zone_reply"] is True
    assert row["meta"]["touch"]["note_id"] == note["id"]
    assert row["meta"]["touch"]["part"] == "upper_chest"
    assert not [m for m in hist if m["role"] == "user"]


def test_zone_reply_counts_toward_cooldown(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 60}})
    assert set_zone(client, "upper_chest", "Mrrp!").status_code == 200
    store = client.app.state.store
    assert touch(client, "tickle", part="upper_chest").json()["spoke"] is True
    # the zone-reply row counts as a SPOKEN touch reaction
    assert len(store.spoken_touch_times("riko")) == 1
    r = touch(client, "tickle", part="upper_chest").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    assert fake_llm.chat_requests == []


def test_zone_reply_beats_quiet_silence_for_poke(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    # quiet mode: poke never speaks WITHOUT a zone reply ...
    assert touch(client, "poke", part="upper_chest").json()["reason"] == "quiet"
    # ... but WITH one it speaks verbatim (the force_speak path)
    assert set_zone(client, "upper_chest", "Eep!").status_code == 200
    r = touch(client, "poke", part="upper_chest").json()
    assert r["spoke"] is True and r["detail"] == "zone_reply"
    assert fake_llm.chat_requests == []


def test_mode_off_wins_over_zone_reply(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "off"}})
    assert set_zone(client, "upper_chest", "Mrrp!").status_code == 200
    r = touch(client, "pat", part="upper_chest").json()
    assert r["reason"] == "off" and r["detail"] == "mode_off"
    assert r["spoke"] is False
    assert fake_llm.chat_requests == []


def test_cooldown_shared_with_llm_reactions(client, fake_llm):
    # a recent LLM pat reaction suppresses the zone reply for cooldown_s
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60}})
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"     # head pat, LLM
    assert set_zone(client, "upper_chest", "Mrrp!").status_code == 200
    r = touch(client, "pat", part="upper_chest").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    assert len(fake_llm.chat_requests) == 1                   # no second call


def test_unspokenable_zone_reply_stored_but_silent(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    # a stage-direction-only reply cleans to empty speech: stored as-is,
    # never spoken, no EMPTY_REPLY placeholder, and NOT counted by the
    # rate window (meta.touch.silent)
    assert set_zone(client, "upper_chest", "(giggles)").status_code == 200
    store = client.app.state.store
    r = touch(client, "pat", part="upper_chest").json()
    assert r["spoke"] is False and r["text"] == "(giggles)"
    assert r["audio_url"] is None
    assert fake_llm.chat_requests == []
    assert store.spoken_touch_times("riko") == []
    hist = client.get("/api/history?persona=riko").json()["messages"]
    row = next(m for m in hist if m["role"] == "assistant")
    assert row["content"] == "(giggles)"
    assert row["meta"]["touch"]["zone_reply"] is True
    assert row["meta"]["touch"]["silent"] is True


def test_zone_reply_records_hub_event(client, fake_llm):
    # R2's hub_event still rides along on the verbatim path's note meta
    assert set_zone(client, "lower_waist", "Mrrp~").status_code == 200
    touch(client, "tickle", part="lower_waist", hub_event="Waist_Tickled")
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert note["meta"]["touch"]["hub_event"] == "Waist_Tickled"


# ── the speak flag ─────────────────────────────────────────────────────────

def test_speak_flag_true_uses_llm_path(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    fake_llm.reply = "[happy] Mrrp!"
    r = touch(client, "poke", part="lower_waist", speak=True).json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert len(fake_llm.chat_requests) == 1


def test_speak_flag_false_is_fast_silent(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    r = touch(client, "pat", part="upper_chest", speak=False).json()
    assert r["spoke"] is False and r["detail"] == "silent_kind"
    assert r["reason"] == "silent_kind"
    hist = client.get("/api/history?persona=riko").json()["messages"]
    assert [m["role"] for m in hist] == ["system", "assistant"]
    assert hist[1]["meta"]["touch"]["silent"] is True
    assert fake_llm.chat_requests == []


def test_non_zone_part_ignores_speak_and_zone_reply(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_zone(client, "upper_chest", "Mrrp!").status_code == 200
    fake_llm.reply = "[happy] Hello!"
    # head part: speak=False must NOT make it silent — the flag is zone-only
    r = touch(client, "pat", part="head", speak=False).json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert r["text"] == "Hello!"          # the LLM reply, not the zone reply
    # grab on a zone part keeps the current gate (NEVER_SPEAK)
    assert touch(client, "grab", part="upper_chest").json()["detail"] == \
        "silent_kind"
    # hold/release keep the current gate too (long release still speaks)
    fake_llm.chat_requests.clear()
    assert touch(client, "release", part="lower_waist",
                 held_ms=5000).json()["reason"] == "llm"


def test_speak_absent_keeps_old_behaviour(client, fake_llm):
    # older clients send no speak flag: quiet poke stays page-local
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    assert touch(client, "poke", part="upper_chest").json()["reason"] == "quiet"
    assert fake_llm.chat_requests == []