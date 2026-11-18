"""Honest music turns (docs/API.md "Music action kind", "Claimed-action
guard", "Retry-after-failure replay").

The live incident (2026-11-18, voice input): turn 1's spotify_play failed
('no Spotify Connect device named "Riko" is online right now'), the owner
started the player and said 'I've started the player, do it here please.' —
turn 2 made NO tool call and announced '"You Oughta Know" ... is now
playing on Riko'. Nothing played: a fabricated completion the guard chain
could not see, because music was not an action kind and 'is now playing'
was not a claim line.

Covered here: the music matcher (positives + mentions/questions), the
music claim lines, the hub's own replay of the previous turn's FAILED tool
call with its stored args (deferred-start token included, real error
injected when it fails again, known-device retargeting through the
location hint), and the negatives (no failed tool => no replay; timer-
fired turns skip the retry path).
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from fake_spotify import DEVICE_ECHO, DEVICE_RIKO, playing_snapshot
from hub import intents
from test_hub_spotify_deferred import ChatEnv
from test_hub_tools import ScriptedLLM

# ── the exact incident lines ───────────────────────────────────────────────

TURN1 = "Could you play You Oughta Know by Alanis Morissette please?"
TURN2 = "I've started the player, do it here please."
REPLY2 = ('"You Oughta Know" by Alanis Morissette is now playing on Riko — '
          "right on the desktop player. *grins* Now *this* is the kind of "
          "commission I like.")
HONEST1 = ("The Riko player isn't online right now, so nothing is "
           "queued. Start it from the tray and ask me again.")


# ── matcher: music action requests ─────────────────────────────────────────

@pytest.mark.parametrize("line", [
    TURN1,
    "Play Hotel California.",
    "Could you play some jazz?",
    "Put on Abbey Road.",
    "Can you put some Coltrane on?",
    "Play my morning coffee playlist.",
    "Play it here.",
    "Can you play it on the House?",
])
def test_music_imperatives_are_action_requests(line):
    assert intents.detect_action_request_kind(line) == "music"
    assert intents.detect_action_request(line, ()) is True


@pytest.mark.parametrize("line", [
    "I played that guitar solo yesterday.",
    "What's playing?",
    "Did you play it?",
    "Is it playing right now?",
    "You play too much metal.",
    "What did you play last night?",
])
def test_music_mentions_and_questions_are_not(line):
    assert intents.detect_action_request_kind(line) is None
    assert intents.detect_action_request(line, ()) is False


def test_turn2_is_not_a_fresh_action_request():
    # Whisper line: acknowledge-the-blocker + short do-it-again ask
    assert intents.detect_action_request(TURN2, ()) is False


# ── matcher: retry-after-failure follow-ups ────────────────────────────────

@pytest.mark.parametrize("line,device", [
    (TURN2, "default"),
    ("it's on now, try again.", None),
    ("ok do it now", None),
    ("go ahead.", None),
    ("try that again", None),
    ("on the desktop please", "default"),
    ("do it here", "default"),
    ("okay, do it now on the kitchen", "kitchen"),
])
def test_retry_followup_lines(line, device):
    assert intents.detect_retry_followup(line) == {"device": device}


@pytest.mark.parametrize("line", [
    "play something else instead",
    "open firefox",
    "do it later",
    "try that again tomorrow",
    "what's playing?",
])
def test_retry_followup_negatives(line):
    assert intents.detect_retry_followup(line) is None


# ── claim detection on the incident reply ──────────────────────────────────

def test_incident_reply_is_a_completed_claim():
    assert intents.claims_completed_action(REPLY2) is True
    assert intents.claims_music_action(REPLY2) is True


@pytest.mark.parametrize("line", [
    "I'll put on some Miles now.",
    "Queuing it up on the speakers.",
    "It starts right after I finish talking.",
    "Up next: Radiohead.",
])
def test_music_promise_and_claim_lines(line):
    assert (intents.promises_action(line)
            or intents.claims_completed_action(line))


@pytest.mark.parametrize("line", [
    "No Spotify device is online right now.",
    "Spotify isn't connected yet.",
])
def test_honest_music_failures_are_not_claims(line):
    assert intents.claims_completed_action(line) is False


# ── server level: the full two-turn incident ───────────────────────────────

@pytest.fixture
def chat_env(tmp_path):
    envs = []

    def make(steps):
        env = ChatEnv(tmp_path, steps)
        envs.append(env)
        return env
    yield make
    for e in envs:
        e.stop()


def play_step(query, kind="track"):
    return {"content": "",
            "tool_calls": [{"id": "c1", "name": "spotify_play",
                            "arguments": json.dumps({"query": query,
                                                     "kind": kind})}]}


def riko_offline(env):
    """Turn 1 of the incident: no Riko device online on Spotify's list."""
    env.fake.devices = [d for d in env.fake.devices
                        if str(d.get("name")) != DEVICE_RIKO["name"]]


def riko_online(env):
    env.fake.devices = [dict(DEVICE_RIKO), dict(DEVICE_ECHO)]


def test_incident_turn1_fails_and_turn2_replays_with_stored_args(chat_env):
    env = chat_env([play_step("You Oughta Know Alanis Morissette"),
                    {"content": HONEST1},
                    {"content": REPLY2}])
    riko_offline(env)
    r1 = env.client.post("/api/chat", json={"text": TURN1,
                                            "speak_client": True})
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["reply"] == HONEST1
    # the failed call is on the trace WITH its error and args (toolloop)
    assert b1["tools_used"][0]["tool"] == "spotify_play"
    assert "online" in b1["tools_used"][0]["error"]
    assert b1["tools_used"][0]["args"]["query"] == \
        "You Oughta Know Alanis Morissette"
    assert not env.fake.last("PUT", "/v1/me/player/play")

    # the owner starts the player: Riko is online again
    riko_online(env)
    r2 = env.client.post("/api/chat", json={"text": TURN2,
                                            "speak_client": True})
    assert r2.status_code == 200
    b2 = r2.json()
    # the hub replayed the FAILED call itself, stored args, 'here' = Riko
    chip = b2["tools_used"][0]
    assert chip["tool"] == "spotify_play" and chip["auto"] is True
    assert chip["label"].startswith("retrying")
    assert "error" not in chip
    assert chip["args"]["query"] == "You Oughta Know Alanis Morissette"
    assert chip["args"]["kind"] == "track"
    assert chip["args"]["device"] == "Riko"
    # her reply carries the reply text AND the deferred-start token
    assert b2["reply"] == REPLY2
    mas = b2["music_after_speech"]
    assert set(mas) == {"token", "label", "fallback_s"}
    assert not env.fake.last("PUT", "/v1/me/player/play")   # queued only
    # the desktop claims it after her speech: the track really starts
    env.fake.now = playing_snapshot()
    r3 = env.client.post(f"/api/spotify/deferred/{mas['token']}/start")
    assert r3.status_code == 200 and r3.json()["ok"] is True
    assert env.fake.last("PUT", "/v1/me/player/play") is not None


def test_retry_replay_failure_injects_the_real_error(chat_env):
    env = chat_env([play_step("you oughta know"),
                    {"content": HONEST1},
                    {"content": "Still no Riko on Spotify's list, apparently."}])
    riko_offline(env)
    r1 = env.client.post("/api/chat", json={"text": TURN1})
    assert r1.json()["tools_used"][0]["error"]
    r2 = env.client.post("/api/chat", json={"text": TURN2})
    assert r2.status_code == 200
    chip = r2.json()["tools_used"][0]
    assert chip["tool"] == "spotify_play" and chip["auto"] is True
    assert "online" in chip["error"]                 # the real failure again
    assert "music_after_speech" not in r2.json()
    assert not env.fake.last("PUT", "/v1/me/player/play")
    # the injected error message reached the model before the reply
    bodies = env.llm.chat_requests
    joined = json.dumps(bodies[-1]["messages"])
    assert "failed again" in joined


def test_retry_location_hint_retargets_known_device(chat_env):
    env = chat_env([play_step("you oughta know"),
                    {"content": HONEST1},
                    {"content": "Playing it on the Echo Kitchen now."}])
    riko_offline(env)
    r1 = env.client.post("/api/chat", json={"text": TURN1})
    assert r1.json()["tools_used"][0]["error"]
    riko_online(env)
    r2 = env.client.post("/api/chat",
                         json={"text": "ok do it now on the kitchen"})
    assert r2.status_code == 200
    chip = r2.json()["tools_used"][0]
    assert chip["tool"] == "spotify_play" and "error" not in chip
    assert chip["args"]["device"] == "Echo Kitchen"
    play = env.fake.last("PUT", "/v1/me/player/play")
    assert play and play["query"]["device_id"] == "dev-echo"


def test_unrelated_do_it_without_failed_tool_never_replays(chat_env):
    env = chat_env([{"content": "Sure thing, boss."},
                    {"content": "On it, darling."}])
    r1 = env.client.post("/api/chat", json={"text": "How are you?"})
    assert r1.json()["tools_used"] == []
    r2 = env.client.post("/api/chat", json={"text": "go ahead."})
    assert r2.status_code == 200
    assert r2.json()["tools_used"] == []             # no replay, no chip
    assert not env.fake.last("PUT", "/v1/me/player/play")


def test_zero_tool_music_claim_reruns_once(chat_env):
    # turn 1 asks for music, she CLAIMS success without a tool call:
    # the claimed-action guard re-runs the turn once with the nudge.
    env = chat_env([{"content": REPLY2}, {"content": HONEST1}])
    r = env.client.post("/api/chat", json={"text": TURN1})
    assert r.status_code == 200
    assert r.json()["reply"] == HONEST1              # the honest re-run wins
    assert len(env.llm.chat_requests) == 2           # exactly one retry


def test_timer_fired_turn_skips_retry_replay(chat_env):
    env = chat_env([play_step("you oughta know"),
                    {"content": HONEST1},
                    {"content": "Tea is ready, boss."}])
    riko_offline(env)
    r1 = env.client.post("/api/chat", json={"text": TURN1})
    assert r1.json()["tools_used"][0]["error"]
    riko_online(env)
    # a fired timer whose prompt text looks exactly like a retry follow-up
    store = env.app.state.store
    due = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    assert store.add_timer(
        persona_id="riko", label="nag", prompt=TURN2, due_at=due,
        cancel_on=[],
        captured={"settings": {"base_url": env.llm.base_url,
                               "model": "auto", "tools_enabled": True},
                  "tool_ids": ["spotify_play"]})
    env.app.state.timer_scheduler.tick()
    tf = [e for e in env.events("turn_finished") if e.get("origin") == "timer"]
    assert tf, "timer turn did not fire"
    assert tf[0]["reply"] == "Tea is ready, boss."
    # no hub replay on a timer-fired turn: no retry chip, no play attempt
    assert not any("retrying" in str(t.get("label", ""))
                   for t in tf[0].get("tools_used") or [])
    assert not env.fake.last("PUT", "/v1/me/player/play")
