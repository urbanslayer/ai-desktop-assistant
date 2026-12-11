"""R4 hub chunk: per-zone touch FEELINGS the model reacts from
(docs/TOUCH.md "R4 zone feelings"), plus the R4 rule that every touch LLM
turn gets the emotion-tag rule and the body action list.

R5 (docs/TOUCH.md "R5 zone cooldown"): the zone lane — zone-part taps with
a saved feeling — carries its OWN cooldown set (zone_cooldown_s /
zone_max_per_10min); this file covers the lane split, the lane-aware
store.spoken_touch_times and the time-bounded scan.

Covers the pure gate(force_speak) seam, the reaction_prompt(feeling) seam
(including the byte-identical no-feeling form), the zone_feelings settings
validation/merge, the R3 zone_replies replacement error, the LLM zone path
(feeling quoted into the user turn, reply parsed through the normal
emotion/action pipeline), the speak-flag fallback when no feeling is set,
and the mode-off / busy precedence in both lanes.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from hub import body as _body
from hub.animations import MODEL_DEFAULT
from hub.emotion import PROMPT_RULE
from hub.touch import (ZONE_FEELING_MAX, ZONE_NAME_MAX, clean_zone_name,
                       gate, reaction_prompt, zone_label)
from test_hub_brain import FakeHubLLM
from test_hub_api import add_persona, make_client  # noqa: F401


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


def set_feeling(client, zone, text):
    return client.put("/api/settings",
                      json={"touch": {"zone_feelings": {zone: text}}})


def set_name(client, zone, text):
    return client.put("/api/settings",
                      json={"touch": {"zone_names": {zone: text}}})


def register_body(client):
    return client.post("/api/clients/desk1/register", json={
        "name": "desk1", "kind": "desktop", "tools": [],
        "body": {"actions": ["wave"], "expressions": ["happy"]}})


# ── gate() force_speak (pure seam, unchanged from R3) ──────────────────────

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


# ── reaction_prompt(feeling) pure seam ─────────────────────────────────────

# the EXACT pre-R4 prompt for a zone poke (R4 pins it: feeling=None must
# keep the output byte-identical)
_NO_FEELING_POKE = ("The owner just poked you. (the upper chest specifically)\n"
                    "React in character with ONE short spoken sentence about "
                    "the touch itself. No tools, no questions back.")


def test_reaction_prompt_without_feeling_is_byte_identical():
    assert reaction_prompt("poke", None, "upper_chest") == _NO_FEELING_POKE
    assert reaction_prompt("poke", None, "upper_chest", None) == _NO_FEELING_POKE
    assert reaction_prompt("poke", None, "upper_chest",
                           feeling=None) == _NO_FEELING_POKE
    # a blank (or control-chars-only) feeling cleans to '' -> same bytes
    assert reaction_prompt("poke", None, "upper_chest",
                           feeling="") == _NO_FEELING_POKE
    assert reaction_prompt("poke", None, "upper_chest",
                           feeling=" \x00\t ") == _NO_FEELING_POKE


def test_reaction_prompt_with_feeling_quotes_it():
    p = reaction_prompt("poke", None, "upper_chest",
                        feeling="shy and flustered")
    assert ('How you feel about being touched there: '
            '"shy and flustered".') in p
    # placement: after the touch description line, before the React line
    assert p.index("poked you") < p.index("How you feel")
    assert p.index("How you feel") < p.index("React in character")
    # the feeling must not grow the reply beyond one sentence
    assert "ONE short spoken sentence" in p
    # a blank-after-clean feeling leaves the prompt byte-identical
    assert reaction_prompt("poke", None, "upper_chest",
                           feeling="  ") == _NO_FEELING_POKE


# ── zone_feelings settings ─────────────────────────────────────────────────

def test_zone_feelings_defaults(client):
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_feelings"] == {"upper_chest": "", "lower_waist": ""}
    assert st["touch_source"]["zone_feelings"] == {"upper_chest": "default",
                                                   "lower_waist": "default"}


def test_zone_feelings_validation(client):
    assert client.put("/api/settings",
                      json={"touch": {"zone_feelings": "hi"}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_feelings": {"head": "hi"}}}
                      ).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_feelings": {"upper_chest": 7}}}
                      ).status_code == 422
    # over the cap is a 422, never a silent truncation
    assert client.put("/api/settings",
                      json={"touch": {"zone_feelings":
                                      {"upper_chest": "x" * (ZONE_FEELING_MAX + 1)}}}
                      ).status_code == 422
    # exactly the cap is fine
    assert client.put("/api/settings",
                      json={"touch": {"zone_feelings":
                                      {"upper_chest": "y" * ZONE_FEELING_MAX}}}
                      ).status_code == 200
    # the failed PUTs saved nothing
    st = client.get("/api/settings").json()["touch"]["zone_feelings"]
    assert st["upper_chest"] == "y" * ZONE_FEELING_MAX
    assert st["lower_waist"] == ""


def test_zone_feelings_merge_clear_and_clean(client):
    assert set_feeling(client, "upper_chest", "  shy and flustered  ").status_code == 200
    assert set_feeling(client, "lower_waist", "Mrrp~").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_feelings"] == {"upper_chest": "shy and flustered",
                                            "lower_waist": "Mrrp~"}
    assert st["touch_source"]["zone_feelings"] == {"upper_chest": "saved",
                                                   "lower_waist": "saved"}
    # partial update must not wipe the other zone
    assert set_feeling(client, "upper_chest", "Oh!").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_feelings"] == {"upper_chest": "Oh!",
                                            "lower_waist": "Mrrp~"}
    # "" clears that zone only
    assert set_feeling(client, "upper_chest", "").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_feelings"] == {"upper_chest": "",
                                            "lower_waist": "Mrrp~"}
    # control characters are stripped and the value trimmed on save
    assert set_feeling(client, "lower_waist", "\x00 Hi\x1f there\t").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_feelings"]["lower_waist"] == "Hi there"


def test_zone_replies_put_is_422_with_replacement_message(client):
    r = client.put("/api/settings",
                   json={"touch": {"zone_replies": {"upper_chest": "Hee!"}}})
    assert r.status_code == 422
    assert r.json() == {"detail": "touch.zone_replies was replaced by "
                                "touch.zone_feelings"}


def test_stored_zone_replies_popped_on_put_and_ignored_on_read(client):
    store = client.app.state.store
    # an R3 leftover in the store: read side ignores it entirely
    store.set_json("touch", {"zone_replies": {"upper_chest": "old line"},
                             "zone_feelings": {"upper_chest": "shy"}})
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_feelings"] == {"upper_chest": "shy",
                                            "lower_waist": ""}
    assert "zone_replies" not in st["touch"]
    assert "zone_replies" not in st["touch_source"]
    # and any touch PUT drops the stored leftover
    assert client.put("/api/settings",
                      json={"touch": {"cooldown_s": 10}}).status_code == 200
    assert "zone_replies" not in store.get_json("touch", {})


# ── the feeling path: the model reacts from it ─────────────────────────────

def test_feeling_reaches_the_model_quoted(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy and flustered").status_code == 200
    fake_llm.reply = "[embarrassed] Oh!"
    r = touch(client, "pat", part="upper_chest").json()
    assert r["ok"] and r["spoke"] is True and r["reason"] == "llm"
    assert len(fake_llm.chat_requests) == 1          # exactly ONE LLM call
    user_msg = fake_llm.chat_requests[-1]["messages"][-1]["content"]
    assert ('How you feel about being touched there: '
            '"shy and flustered".') in user_msg


def test_feeling_reply_parses_emotion_and_actions(client, fake_llm):
    # a connected body client makes [wave] playable; the reply rides the
    # normal parse_emotion/parse_actions pipeline
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "a little embarrassed").status_code == 200
    assert register_body(client).status_code == 200
    fake_llm.reply = "[embarrassed] Oh! [wave]"
    r = touch(client, "pat", part="upper_chest").json()
    assert r["emotion"] == "embarrassed"
    assert [a["name"] for a in r["actions"]] == ["wave"]
    assert r["text"] == "Oh!"                        # tag + gesture stripped
    hist = client.get("/api/history?persona=riko").json()["messages"]
    row = next(m for m in hist if m["role"] == "assistant")
    assert row["emotion"] == "embarrassed"
    assert [a["name"] for a in row["actions"]] == ["wave"]


def test_feeling_speaks_with_speak_false(client, fake_llm):
    # quiet mode: poke would stay silent, but the feeling forces the LLM
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[embarrassed] Eep!"
    r = touch(client, "poke", part="upper_chest", speak=False).json()
    assert r["spoke"] is True and r["reason"] == "llm"
    assert len(fake_llm.chat_requests) == 1


def test_feeling_speaks_with_speak_absent(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[embarrassed] Mrrp!"
    r = touch(client, "poke", part="upper_chest").json()
    assert r["spoke"] is True and r["reason"] == "llm"
    assert len(fake_llm.chat_requests) == 1


def test_blank_feeling_keeps_r3_rules(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "quiet",
                                                "cooldown_s": 0}})
    # speak true -> the LLM path is forced (R3)
    fake_llm.reply = "[happy] Mrrp!"
    r = touch(client, "poke", part="lower_waist", speak=True).json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert len(fake_llm.chat_requests) == 1
    # speak false -> fast silent answer, no LLM
    fake_llm.chat_requests.clear()
    r = touch(client, "pat", part="upper_chest", speak=False).json()
    assert r["spoke"] is False and r["detail"] == "silent_kind"
    assert fake_llm.chat_requests == []
    # speak absent -> pre-R3 behaviour: quiet poke stays page-local
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "quiet"
    assert fake_llm.chat_requests == []


def test_mode_off_wins_over_feeling(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "off"}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    r = touch(client, "pat", part="upper_chest").json()
    assert r["reason"] == "off" and r["detail"] == "mode_off"
    assert r["spoke"] is False
    assert fake_llm.chat_requests == []


def test_zone_cooldown_wins(client, fake_llm):
    # R5: the zone lane runs on zone_cooldown_s — the general cooldown is
    # 0 here, so only the zone value can block the second tap
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 60}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat", part="upper_chest").json()["reason"] == "llm"
    n = len(fake_llm.chat_requests)
    r = touch(client, "pat", part="upper_chest").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    assert len(fake_llm.chat_requests) == n          # no second LLM call


def test_busy_wins_over_feeling(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    lock = client.app.state.persona_lock_for("riko")
    assert lock.acquire(blocking=False)
    try:
        r = touch(client, "pat", part="upper_chest").json()
        assert r["reason"] == "busy" and r["reacted"] is False
    finally:
        lock.release()
    assert fake_llm.chat_requests == []


def test_a_zone_reply_counts_toward_the_zone_lane_only(client, fake_llm):
    # R5: a zone reply lands in the zone lane ONLY — the general lane's
    # spoken list stays empty, so the lanes never feed each other
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60,
                                                "zone_cooldown_s": 60}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    store = client.app.state.store
    fake_llm.reply = "[happy] Mrrp!"
    assert touch(client, "tickle", part="upper_chest").json()["spoke"] is True
    assert store.spoken_touch_times("riko") == []          # general: empty
    assert len(store.spoken_touch_times("riko", lane="zone")) == 1
    r = touch(client, "tickle", part="upper_chest").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False


def test_feeling_stays_on_its_zone(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hello!"
    touch(client, "pat", part="head")
    user_msg = fake_llm.chat_requests[-1]["messages"][-1]["content"]
    assert "How you feel" not in user_msg            # head is not a zone


def test_feeling_path_still_records_hub_event(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "lower_waist", "shy").status_code == 200
    fake_llm.reply = "[embarrassed] Mrrp!"
    touch(client, "tickle", part="lower_waist", hub_event="Waist_Tickled")
    msgs = fake_llm.chat_requests[-1]["messages"]
    assert "Waist_Tickled" in msgs[-1]["content"]    # hub_event still folds in
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert note["meta"]["touch"]["hub_event"] == "Waist_Tickled"


# ── R4: every touch turn gets the emotion rule + action list ───────────────

def test_system_message_has_prompt_rule_and_is_feeling_independent(client,
                                                                    fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    fake_llm.reply = "[happy] Hey!"
    touch(client, "pat")                             # no feeling
    sys_without = fake_llm.chat_requests[-1]["messages"][0]["content"]
    assert PROMPT_RULE in sys_without                # riko has emotes on
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    touch(client, "pat", part="upper_chest")         # with feeling
    sys_with = fake_llm.chat_requests[-1]["messages"][0]["content"]
    assert PROMPT_RULE in sys_with
    assert sys_with == sys_without                   # bytes identical


def test_system_message_without_emotes_has_no_prompt_rule(client, fake_llm):
    add_persona(client, "NoEmote", emotes=False)
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    fake_llm.reply = "Hey!"
    touch(client, "pat", persona="noemote")
    sysmsg = fake_llm.chat_requests[-1]["messages"][0]["content"]
    assert PROMPT_RULE not in sysmsg


def test_body_block_after_history_with_connected_client(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert register_body(client).status_code == 200
    fake_llm.reply = "[happy] Hey!"
    touch(client, "pat")
    msgs = fake_llm.chat_requests[-1]["messages"]
    assert msgs[-1]["role"] == "user"
    body_msg = msgs[-2]                              # ONE system msg after history
    assert body_msg["role"] == "system"
    assert "3D body" in body_msg["content"]
    assert "Available actions: wave" in body_msg["content"]


def test_no_body_block_without_a_body_client(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    fake_llm.reply = "[happy] Hey!"
    touch(client, "pat")
    msgs = fake_llm.chat_requests[-1]["messages"]
    assert msgs[-2]["role"] == "system"              # history is empty here:
    assert "3D body" not in msgs[-2]["content"]     # the only system msg is msgs[0]


def _anim_doc(name):
    return {"name": name, "description": "a small wiggle",
            "duration_s": 1.0, "loop": False, "ease": "smooth",
            "keyframes": [{"t": 0.0, "bones": {}, "expression": {}},
                          {"t": 1.0, "bones": {}, "expression": {}}]}


def test_body_block_splits_custom_like_chat(client, fake_llm):
    # kept moves ride custom_actions, drafts ride draft_actions — the same
    # split chat's run_chat_turn makes (docs/SELF_ANIMATION.md) — while
    # parse_actions still resolves EVERY playable name
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert register_body(client).status_code == 200
    store = client.app.state.store
    assert store.add_animation("riko", MODEL_DEFAULT,
                              _anim_doc("kept_move"), status="kept")
    assert store.add_animation("riko", MODEL_DEFAULT,
                              _anim_doc("draft_move"), status="draft")
    fake_llm.reply = "[happy] Mrrp! [act:draft_move]"
    r = touch(client, "pat", part="upper_chest").json()
    msgs = fake_llm.chat_requests[-1]["messages"]
    body_msg = msgs[-2]["content"]
    assert body_msg == _body.body_prompt(["wave"],
                                         custom_actions=["kept_move"],
                                         draft_actions=["draft_move"])
    # the draft is advertised as not-kept, yet tagging it still plays
    assert "Drafts you made, not kept yet: draft_move" in body_msg
    assert [a["name"] for a in r["actions"]] == ["draft_move"]
    assert r["actions"][0]["custom"] is True


def test_touch_prefix_identical_with_and_without_feeling(client, fake_llm):
    # two fresh personas sharing one system prompt: empty history both
    # times, so msgs[:-1] is the whole touch prefix (system + body block)
    add_persona(client, "PrefixA", system_prompt="You are the same.")
    add_persona(client, "PrefixB", system_prompt="You are the same.")
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy and flustered").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    touch(client, "pat", persona="prefixa")          # no feeling
    pre_without = fake_llm.chat_requests[-1]["messages"][:-1]
    touch(client, "pat", persona="prefixb",
          part="upper_chest")                        # with feeling
    pre_with = fake_llm.chat_requests[-1]["messages"][:-1]
    assert pre_with == pre_without


# ── failure + meta shape ────────────────────────────────────────────────────

def test_llm_error_with_feeling_is_silent_not_500(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.fail = True
    r = touch(client, "pat", part="upper_chest")
    assert r.status_code == 200
    j = r.json()
    assert j["spoke"] is False and j["reason"] == "llm_error"
    hist = client.get("/api/history?persona=riko").json()["messages"]
    row = next(m for m in hist if m["role"] == "assistant")
    assert row["meta"]["touch"]["silent"] is True
    assert row["meta"]["touch"]["zone_feeling"] is True


def test_zone_feeling_meta_on_both_rows_and_text_not_stored(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy and flustered").status_code == 200
    fake_llm.reply = "[embarrassed] Oh!"
    touch(client, "pat", part="upper_chest")
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    row = next(m for m in hist if m["role"] == "assistant")
    assert note["meta"]["touch"]["zone_feeling"] is True
    assert row["meta"]["touch"]["zone_feeling"] is True
    assert row["meta"]["touch"]["note_id"] == note["id"]
    # the feeling TEXT never rides into meta — only the boolean flag
    assert "shy and flustered" not in json.dumps([note["meta"], row["meta"]])

# ── R5 (docs/TOUCH.md "R5 zone cooldown"): the zone lane ────────────────────

def _age_message(client, message_id, seconds):
    """Move a stored row's created_at `seconds` into the past."""
    store = client.app.state.store
    iso = (datetime.now(timezone.utc)
           - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store._lock:
        store.db.execute("UPDATE messages SET created_at=? WHERE id=?",
                         (iso, message_id))
        store.db.commit()


def _silent_row(client, *, kind="poke", zone=True, part="upper_chest"):
    store = client.app.state.store
    return store.add_message("riko", "assistant", "(says nothing)", "touch",
                             meta={"touch": {"kind": kind, "silent": True,
                                             "part": part,
                                             "lane": "zone" if zone else "general",
                                             **({"zone_feeling": True} if zone else {})}})


def test_zone_tap_speaks_while_general_cooldown_active(client, fake_llm):
    # the live R4 complaint: a pat just spoke, the chest tap was held back
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60,
                                                "zone_cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"        # general spoke
    r = touch(client, "tickle", part="upper_chest").json()
    assert r["reason"] == "llm" and r["spoke"] is True           # zone still speaks
    assert len(fake_llm.chat_requests) == 2


def test_pat_speaks_right_after_a_zone_reply(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60,
                                                "zone_cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "tickle", part="upper_chest").json()["spoke"] is True
    r = touch(client, "pat").json()
    assert r["reason"] == "llm" and r["spoke"] is True           # general lane clean
    assert len(fake_llm.chat_requests) == 2


def test_second_zone_tap_within_zone_cooldown_then_after(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 60}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "llm" and r["spoke"] is True
    row_id = next(m["id"] for m in
                  client.get("/api/history?persona=riko").json()["messages"]
                  if m["role"] == "assistant")
    assert touch(client, "poke", part="upper_chest").json()["reason"] == "cooldown"
    _age_message(client, row_id, 61)
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "llm" and r["spoke"] is True           # past zone cooldown
    assert len(fake_llm.chat_requests) == 2


def test_both_zones_share_the_lane(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 60}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    assert set_feeling(client, "lower_waist", "bashful").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "poke", part="upper_chest").json()["spoke"] is True
    r = touch(client, "poke", part="lower_waist").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False     # same lane
    assert len(fake_llm.chat_requests) == 1


def test_general_limit_exhausted_zone_still_speaks(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "max_per_10min": 1,
                                                "zone_max_per_10min": 20}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"
    assert touch(client, "pat").json()["reason"] == "limit"      # general capped
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "llm" and r["spoke"] is True           # zone lane fresh
    assert len(fake_llm.chat_requests) == 2


def test_zone_limit_exhausted_pat_still_speaks(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "max_per_10min": 20,
                                                "zone_max_per_10min": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    # zone max 0 = the zone lane never speaks (docs/TOUCH.md R5)
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "limit" and r["spoke"] is False
    r = touch(client, "pat").json()
    assert r["reason"] == "llm" and r["spoke"] is True           # general unaffected
    assert len(fake_llm.chat_requests) == 1


def test_blank_feeling_zone_tap_uses_general_lane(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60,
                                                "zone_cooldown_s": 0}})
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"
    # zone part, no feeling, speak:true -> still the GENERAL lane
    r = touch(client, "poke", part="upper_chest", speak=True).json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    hist = client.get("/api/history?persona=riko").json()["messages"]
    silent = next(m for m in hist if m["role"] == "assistant"
                  and m["meta"]["touch"].get("silent"))
    assert silent["meta"]["touch"]["lane"] == "general"
    assert "zone_feeling" not in silent["meta"]["touch"]
    assert len(fake_llm.chat_requests) == 1


def test_hold_on_zone_with_feeling_uses_general_lane(client, fake_llm):
    # hold is not a ZONE_KINDS kind: even on a zone part with a feeling it
    # stays in the general lane
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60,
                                                "zone_cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"
    r = touch(client, "hold", part="upper_chest", held_ms=4000).json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert note["meta"]["touch"]["lane"] == "general"
    assert len(fake_llm.chat_requests) == 1


def test_mode_off_and_busy_win_in_both_lanes(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "off"}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    assert touch(client, "pat", part="upper_chest").json()["detail"] == "mode_off"
    assert touch(client, "pat").json()["detail"] == "mode_off"
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 0}})
    lock = client.app.state.persona_lock_for("riko")
    assert lock.acquire(blocking=False)
    try:
        assert touch(client, "pat", part="upper_chest").json()["detail"] == "busy"
        assert touch(client, "pat").json()["detail"] == "busy"
    finally:
        lock.release()
    assert fake_llm.chat_requests == []


def test_meta_touch_lane_recorded(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 0}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    touch(client, "poke", part="upper_chest")
    touch(client, "pat")
    hist = client.get("/api/history?persona=riko").json()["messages"]
    lanes = [m["meta"]["touch"]["lane"] for m in hist if "meta" in m]
    assert lanes == ["zone", "zone", "general", "general"]      # note+reply per touch


def test_store_spoken_touch_times_lane_filter(client):
    store = client.app.state.store
    general_id = store.add_message("riko", "assistant", "a", "touch",
                                   meta={"touch": {"kind": "pat"}})
    zone_id = store.add_message("riko", "assistant", "b", "touch",
                                meta={"touch": {"kind": "poke",
                                                "zone_feeling": True}})
    store.add_message("riko", "assistant", "c", "touch",
                      meta={"touch": {"kind": "pat", "silent": True,
                                      "zone_feeling": True}})
    store.add_message("riko", "assistant", "d", "touch",
                      meta={"touch": {"kind": "action"}})
    assert store.spoken_touch_times("riko") == [store.get_message(general_id)["created_at"]]
    assert store.spoken_touch_times("riko", lane="zone") == \
        [store.get_message(zone_id)["created_at"]]
    # since_iso bounds the scan in SQL
    _age_message(client, general_id, 120)
    _age_message(client, zone_id, 120)
    cutoff = (datetime.now(timezone.utc)
              - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert store.spoken_touch_times("riko", since_iso=cutoff) == []
    assert store.spoken_touch_times("riko", lane="zone",
                                    since_iso=cutoff) == []
    # no bound: still correct, just unbounded
    assert len(store.spoken_touch_times("riko")) == 1
    assert len(store.spoken_touch_times("riko", lane="zone")) == 1


def test_silent_zone_rows_never_evict_the_general_cooldown(client, fake_llm):
    # the pre-R5 scan read the newest 60 touch rows INCLUDING silent ones,
    # so 70 silent zone rows pushed the spoken general row out of view and
    # the cooldown silently expired. The time-bounded scan fixes that.
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60,
                                                "zone_cooldown_s": 0}})
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"
    for _ in range(70):
        _silent_row(client)
    r = touch(client, "pat").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    assert len(fake_llm.chat_requests) == 1


def test_long_cooldown_does_not_overcount_the_window(client, fake_llm):
    # R5 fix: the scan is bounded by max(window, lane cooldown) so the
    # cooldown check fits, but the 10-min LIMIT must only count rows
    # INSIDE the window — a row older than RATE_WINDOW_S yet inside a
    # long cooldown scan must not push the lane over max_per_10min.
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "max_per_10min": 1}})
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat").json()["reason"] == "llm"
    row_id = next(m["id"] for m in
                  client.get("/api/history?persona=riko").json()["messages"]
                  if m["role"] == "assistant")
    _age_message(client, row_id, 900)     # 15 min: outside the window,
    # but inside a 1200 s cooldown's scan bound
    client.put("/api/settings", json={"touch": {"cooldown_s": 1200}})
    store = client.app.state.store
    scan = (datetime.now(timezone.utc) - timedelta(seconds=1200)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert store.spoken_touch_times("riko", since_iso=scan)  # row IS scanned
    r = touch(client, "pat").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    # cooldown 0: the old row is outside the window -> the limit stays clear
    client.put("/api/settings", json={"touch": {"cooldown_s": 0}})
    r = touch(client, "pat").json()
    assert r["reason"] == "llm" and r["spoke"] is True
    # boundary: at exactly the cooldown age the rows leave the cooldown but
    # would still sit in the scan — pre-fix the limit counted them and
    # returned "limit"; the window count must stay zero.
    for m in client.get("/api/history?persona=riko").json()["messages"]:
        if m["role"] == "assistant":
            _age_message(client, m["id"], 1200)
    client.put("/api/settings", json={"touch": {"cooldown_s": 1200}})
    r = touch(client, "pat").json()
    assert r["reason"] == "llm" and r["spoke"] is True


def test_zone_long_cooldown_does_not_overcount_the_window(client, fake_llm):
    # same contract on the zone lane: zone_cooldown_s=1200 with
    # zone_max_per_10min=1 and a 15-min-old spoken zone row.
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 0,
                                                "zone_max_per_10min": 1}})
    assert set_feeling(client, "upper_chest", "shy").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "poke", part="upper_chest").json()["reason"] == "llm"
    row_id = next(m["id"] for m in
                  client.get("/api/history?persona=riko").json()["messages"]
                  if m["role"] == "assistant")
    _age_message(client, row_id, 900)
    client.put("/api/settings", json={"touch": {"zone_cooldown_s": 1200}})
    store = client.app.state.store
    scan = (datetime.now(timezone.utc) - timedelta(seconds=1200)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert store.spoken_touch_times("riko", lane="zone",
                                    since_iso=scan)     # row IS scanned
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    client.put("/api/settings", json={"touch": {"zone_cooldown_s": 0}})
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "llm" and r["spoke"] is True
    # boundary: at exactly the cooldown age the rows leave the cooldown but
    # would still sit in the zone scan — the window count must stay zero.
    for m in client.get("/api/history?persona=riko").json()["messages"]:
        if m["role"] == "assistant":
            _age_message(client, m["id"], 1200)
    client.put("/api/settings", json={"touch": {"zone_cooldown_s": 1200}})
    r = touch(client, "poke", part="upper_chest").json()
    assert r["reason"] == "llm" and r["spoke"] is True


# ── R7 (docs/TOUCH.md "R7 zone names"): editable display names ────────────

def test_zone_names_defaults(client):
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_names"] == {"upper_chest": "", "lower_waist": ""}
    assert st["touch_source"]["zone_names"] == {"upper_chest": "default",
                                                "lower_waist": "default"}


def test_zone_names_validation(client):
    assert client.put("/api/settings",
                      json={"touch": {"zone_names": "chest"}}).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_names": {"head": "x"}}}
                      ).status_code == 422
    assert client.put("/api/settings",
                      json={"touch": {"zone_names": {"upper_chest": 7}}}
                      ).status_code == 422
    # over the cap is a 422, never a silent truncation
    assert client.put("/api/settings",
                      json={"touch": {"zone_names":
                                      {"upper_chest": "x" * (ZONE_NAME_MAX + 1)}}}
                      ).status_code == 422
    # exactly the cap is fine — and surrounding whitespace is cleaned away
    # BEFORE the length check, so 40 chars + padding still passes
    assert client.put("/api/settings",
                      json={"touch": {"zone_names":
                                      {"upper_chest": "  " + "y" * ZONE_NAME_MAX
                                       + "\t "}}}
                      ).status_code == 200
    st = client.get("/api/settings").json()["touch"]["zone_names"]
    assert st["upper_chest"] == "y" * ZONE_NAME_MAX
    assert st["lower_waist"] == ""


def test_zone_names_merge_clear_and_clean(client):
    assert set_name(client, "upper_chest", "chest").status_code == 200
    assert set_name(client, "lower_waist", "tummy").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_names"] == {"upper_chest": "chest",
                                         "lower_waist": "tummy"}
    # per-zone touch_source (the R4 shape, not the flat loop's one value)
    assert st["touch_source"]["zone_names"] == {"upper_chest": "saved",
                                                "lower_waist": "saved"}
    # partial update must not wipe the other zone
    assert set_name(client, "upper_chest", "bust").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_names"] == {"upper_chest": "bust",
                                         "lower_waist": "tummy"}
    # "" clears that zone only (back to the built-in name)
    assert set_name(client, "upper_chest", "").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_names"] == {"upper_chest": "",
                                         "lower_waist": "tummy"}
    # control-char runs become single spaces and whitespace collapses
    assert set_name(client, "lower_waist", "  belly\n\nbutton\t").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_names"]["lower_waist"] == "belly button"
    # "a\nb" saves as "a b"
    assert set_name(client, "lower_waist", "a\nb").status_code == 200
    st = client.get("/api/settings").json()
    assert st["touch"]["zone_names"]["lower_waist"] == "a b"


def test_clean_zone_name_and_zone_label_pure():
    assert clean_zone_name("a\nb") == "a b"
    assert clean_zone_name("  x\x00\x01  y\t z ") == "x y z"
    assert clean_zone_name(None) == ""
    assert zone_label("upper_chest", {"upper_chest": "chest"}) == "chest"
    # blank-after-clean falls back to the built-in name
    assert zone_label("upper_chest", {"upper_chest": " \x00 "}) == "upper chest"
    # names None / non-dict are treated as empty
    assert zone_label("upper_chest", None) == "upper chest"
    assert zone_label("upper_chest", "chest") == "upper chest"
    # non-zone parts always render the built-in name
    assert zone_label("head", {"head": "x"}) == "head"


def test_reaction_prompt_part_label():
    # part_label=None keeps the prompt byte-identical (pinned exact string)
    assert reaction_prompt("poke", None, "upper_chest",
                           part_label=None) == _NO_FEELING_POKE
    p = reaction_prompt("poke", None, "upper_chest", part_label="chest")
    assert "(the chest specifically)" in p
    # re-cleaned inside reaction_prompt, like the feeling
    assert "(the belly button specifically)" in reaction_prompt(
        "poke", None, "upper_chest", part_label="  belly\n\nbutton ")
    # blank after cleaning falls back to the built-in bytes
    assert reaction_prompt("poke", None, "upper_chest",
                           part_label=" \x00 ") == _NO_FEELING_POKE
    # non-zone parts: part_label=None keeps the old bytes
    assert reaction_prompt("pat", None, "head",
                           part_label=None) == reaction_prompt("pat", None, "head")


def test_zone_name_reaches_the_model(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_name(client, "upper_chest", "chest").status_code == 200
    fake_llm.reply = "[happy] Mrrp!"
    r = touch(client, "pat", part="upper_chest").json()   # no hub_event sent
    assert r["ok"] and r["spoke"] is True and r["reason"] == "llm"
    msgs = fake_llm.chat_requests[-1]["messages"]
    assert "(the chest specifically)" in msgs[-1]["content"]
    assert "upper chest" not in msgs[-1]["content"]
    # meta carries the cleaned custom name on BOTH rows
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    row = next(m for m in hist if m["role"] == "assistant")
    assert note["meta"]["touch"]["part_label"] == "chest"
    assert row["meta"]["touch"]["part_label"] == "chest"


def test_zone_name_system_message_bytes_identical(client, fake_llm):
    # two fresh personas sharing one system prompt: empty history both
    # times, so the system message must be byte-identical with and
    # without a custom zone name
    add_persona(client, "NameA", system_prompt="You are the same.")
    add_persona(client, "NameB", system_prompt="You are the same.")
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_name(client, "upper_chest", "chest").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    touch(client, "pat", persona="namea")                       # no name
    sys_without = fake_llm.chat_requests[-1]["messages"][0]["content"]
    touch(client, "pat", persona="nameb", part="upper_chest")   # custom name
    sys_with = fake_llm.chat_requests[-1]["messages"][0]["content"]
    assert sys_with == sys_without


def test_zone_name_on_hold_and_release(client, fake_llm):
    # hold/release are not ZONE_KINDS but still reach the LLM in chatty
    # mode on a zone part — the custom name applies there too
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0,
                                                "zone_cooldown_s": 0}})
    assert set_name(client, "upper_chest", "chest").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    r = touch(client, "hold", part="upper_chest", held_ms=4000).json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert "(the chest specifically)" in \
        fake_llm.chat_requests[-1]["messages"][-1]["content"]
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert note["meta"]["touch"]["part_label"] == "chest"
    assert note["meta"]["touch"]["lane"] == "general"
    fake_llm.chat_requests.clear()
    r = touch(client, "release", part="upper_chest", held_ms=4000).json()
    assert r["reason"] == "llm" and r["spoke"] is True
    assert "(the chest specifically)" in \
        fake_llm.chat_requests[-1]["messages"][-1]["content"]


def test_non_zone_part_prompt_unchanged_by_names(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    assert set_name(client, "upper_chest", "chest").status_code == 200
    fake_llm.reply = "[happy] Mrrp!"
    touch(client, "pat", part="head")
    content = fake_llm.chat_requests[-1]["messages"][-1]["content"]
    assert "(the head specifically)" in content      # the old bytes
    assert "chest" not in content                    # the name never leaks
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    assert "part_label" not in note["meta"]["touch"]


def test_part_label_meta_absent_when_blank(client, fake_llm):
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 0}})
    fake_llm.reply = "[happy] Mrrp!"
    touch(client, "pat", part="upper_chest")         # blank name
    hist = client.get("/api/history?persona=riko").json()["messages"]
    note = next(m for m in hist if m["role"] == "system")
    row = next(m for m in hist if m["role"] == "assistant")
    assert "part_label" not in note["meta"]["touch"]
    assert "part_label" not in row["meta"]["touch"]


def test_part_label_on_a_cooldown_row(client, fake_llm):
    # the gated (no-LLM) path records part_label on the note row too
    client.put("/api/settings", json={"touch": {"mode": "chatty",
                                                "cooldown_s": 60}})
    assert set_name(client, "upper_chest", "chest").status_code == 200
    fake_llm.reply = "[happy] Hey!"
    assert touch(client, "pat", part="upper_chest").json()["reason"] == "llm"
    r = touch(client, "pat", part="upper_chest").json()
    assert r["reason"] == "cooldown" and r["spoke"] is False
    assert len(fake_llm.chat_requests) == 1          # no second LLM call
    hist = client.get("/api/history?persona=riko").json()["messages"]
    notes = [m for m in hist if m["role"] == "system"]
    assert notes[-1]["meta"]["touch"]["reason"] == "cooldown"
    assert notes[-1]["meta"]["touch"]["part_label"] == "chest"
