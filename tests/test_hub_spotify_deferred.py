"""Music starts after her announcement (docs/SOLOIST.md), hub side.

When the chat request says the reply will be spoken by an embodied client
(`speak_client: true`) — or a fired timer's reply is due while a desktop
client is online — the `spotify_play` tool resolves everything as always
but parks the START under an opaque token instead of playing: the reply
JSON / timer `turn_finished` event carries `music_after_speech`
{token, label, fallback_s}, the desktop starts it through
POST /api/spotify/deferred/{token}/start after her speech, and the hub's
own safety net starts it if nobody claims (fallback_s + 10 s from the
reply). Tokens are single-use with a 120 s TTL; several defers in one
turn keep only the last.

No test sleeps: the hub takes an injected scheduler seam and a fake
clock. Spotify traffic hits tests/fake_spotify.py; the hub LLM is the
scripted OpenAI stub from test_hub_tools.py.
"""
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from fake_spotify import (DEVICE_ECHO, DEVICE_RIKO,
                          FakeSpotify, playing_snapshot)
from hub.events import EventBus
from hub.server import create_app
from hub.spotify import (DEFERRED_FALLBACK_S, DEFERRED_TTL_S,
                         SAFETY_NET_EXTRA_S, DeferredPlayNotFound,
                         DeferredPlayUsed, SpotifyError, SpotifyHub)
from test_hub_spotify import CID, FULL_SCOPES
from test_hub_tools import ScriptedLLM


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class FakeScheduler:
    """The SpotifyHub scheduler seam: records the scheduled safety nets and
    fires them only when the test says so (no real sleeps)."""

    def __init__(self):
        self.entries = []

    def __call__(self, delay, fn):
        entry = {"delay": float(delay), "fn": fn, "cancelled": False}

        def cancel():
            entry["cancelled"] = True

        self.entries.append(entry)
        return cancel

    def live(self):
        return [e for e in self.entries if not e["cancelled"]]

    def fire_live(self):
        fired = self.live()
        assert fired, "no live safety net to fire"
        for e in fired:
            e["fn"]()


class DictStore:
    """The three JSON methods SpotifyHub touches."""

    def __init__(self):
        self.d = {}

    def get_json(self, key, default=None):
        return self.d.get(key, default)

    def set_json(self, key, value):
        self.d[key] = value

    def del_json(self, key):
        self.d.pop(key, None)


def seed_tokens(store):
    store.set_json("spotify_tokens", {
        "access_token": "ACCESS-1", "refresh_token": "REFRESH-1",
        "expires_at": time.time() + 3600, "scope": FULL_SCOPES})


# ── hub level: resolve / defer / claim / safety net (no HTTP hub) ───────────

@pytest.fixture
def hub_env(tmp_path):
    fake = FakeSpotify()
    settings = {"enabled": True, "client_id": CID, "device_name": "Riko",
                "accounts_url": fake.base, "api_url": fake.base + "/v1"}
    store = DictStore()
    seed_tokens(store)
    clock = FakeClock()
    sched = FakeScheduler()
    hub = SpotifyHub(store, EventBus(), lambda: dict(settings),
                     clock=clock, scheduler=sched)
    try:
        yield hub, fake, store, clock, sched
    finally:
        fake.stop()


def _defer(hub, query="bohemian rhapsody"):
    result, start = hub.resolve_play(query, "track", "", False)
    return result, start, hub.defer_play(start, "Bohemian Rhapsody - Queen")


def test_defer_play_queues_without_touching_the_player(hub_env):
    hub, fake, _store, _clock, sched = hub_env
    result, _start, info = _defer(hub)
    assert result["uri"] == "spotify:track:AAA"
    assert info["label"] == "Bohemian Rhapsody - Queen"
    assert len(info["token"]) >= 16
    assert info["fallback_s"] == DEFERRED_FALLBACK_S == 20.0
    assert not fake.last("PUT", "/v1/me/player/play")       # not started yet
    assert hub.status()["deferred_pending"] == 1
    # safety net armed at fallback_s + 10 s
    assert sched.live()[-1]["delay"] == pytest.approx(
        DEFERRED_FALLBACK_S + SAFETY_NET_EXTRA_S)


def test_claim_starts_transfer_first_and_is_single_use(hub_env):
    hub, fake, _store, _clock, sched = hub_env
    # Riko online but NOT the active player -> the claim must transfer
    # to her FIRST, exactly like the immediate play does
    fake.devices = [dict(DEVICE_RIKO, is_active=False), dict(DEVICE_ECHO)]
    _result, _start, info = _defer(hub)
    out = hub.claim_deferred(info["token"])
    assert out["ok"] is True and out["label"] == "Bohemian Rhapsody - Queen"
    play = fake.last("PUT", "/v1/me/player/play")
    assert play and play["json"]["uris"] == ["spotify:track:AAA"]
    assert play["query"]["device_id"] == "dev-riko"
    transfers = [e for e in fake.log if e["method"] == "PUT"
                 and e["path"] == "/v1/me/player"]
    assert transfers and transfers[0]["json"]["device_ids"] == ["dev-riko"]
    assert fake.log.index(transfers[0]) < fake.log.index(play)
    with pytest.raises(DeferredPlayUsed):            # single-use token
        hub.claim_deferred(info["token"])
    assert hub.status()["deferred_pending"] == 0
    assert sched.live() == []                        # safety net disarmed


def test_claim_unknown_or_expired_token(hub_env):
    hub, fake, _store, clock, sched = hub_env
    _r, _s, info = _defer(hub)
    with pytest.raises(DeferredPlayNotFound):
        hub.claim_deferred("0" * 40)
    clock.advance(DEFERRED_TTL_S + 1)
    with pytest.raises(DeferredPlayNotFound):
        hub.claim_deferred(info["token"])
    assert not fake.last("PUT", "/v1/me/player/play")       # expired: no play
    assert sched.live() == []                        # TTL disarmed the net


def test_safety_net_starts_when_the_desktop_never_claims(hub_env):
    hub, fake, _store, _clock, sched = hub_env
    _r, _s, info = _defer(hub)
    sched.fire_live()                                # desktop died mid-speech
    play = fake.last("PUT", "/v1/me/player/play")
    assert play and play["json"]["uris"] == ["spotify:track:AAA"]
    with pytest.raises(DeferredPlayUsed):            # net consumed the token
        hub.claim_deferred(info["token"])
    assert hub.status()["deferred_pending"] == 0


def test_disconnect_cancels_pending_starts(hub_env):
    hub, fake, _store, _clock, sched = hub_env
    _r, _s, _info = _defer(hub)
    hub.disconnect()
    assert sched.live() == []
    assert not fake.last("PUT", "/v1/me/player/play")


def test_last_one_wins_and_safety_net_rearms_from_reply(hub_env):
    hub, fake, _store, _clock, sched = hub_env
    _r1, _s1, a = _defer(hub, "bohemian rhapsody")
    _r2, _s2, b = _defer(hub, "hide and seek")
    out = hub.finalize_deferred_play([a["token"], b["token"]])
    assert out == {"token": b["token"], "label": "Bohemian Rhapsody - Queen",
                   "fallback_s": DEFERRED_FALLBACK_S}
    with pytest.raises(DeferredPlayUsed):            # dropped token is dead
        hub.claim_deferred(a["token"])
    assert hub.status()["deferred_pending"] == 1
    # exactly one live net, armed fresh (the earlier arms were cancelled)
    assert sched.live() == [sched.entries[-1]]
    assert sched.entries[-1]["delay"] == pytest.approx(
        DEFERRED_FALLBACK_S + SAFETY_NET_EXTRA_S)
    fake.now = playing_snapshot()
    assert hub.claim_deferred(b["token"])["ok"] is True
    assert fake.last("PUT", "/v1/me/player/play")["json"]["uris"] == \
        ["spotify:track:HIDE1"]


def test_finalize_without_deferrals_is_none(hub_env):
    hub, *_rest = hub_env
    assert hub.finalize_deferred_play([]) is None
    assert hub.finalize_deferred_play(["nope"]) is None


# ── tool wording: truthful single line, nothing claims playback ─────────────

def test_tool_result_wording_is_truthful_when_deferred(hub_env):
    hub, fake, _store, _clock, _sched = hub_env
    from hub.tools.spotify_tools import build_spotify_specs

    spec = next(s for s in build_spotify_specs(hub)
                if s.name == "spotify_play")
    assert spec.needs_ctx is True
    ctx = {"speak_client": True, "deferred": []}
    line = spec.run({"query": "bohemian rhapsody"}, ctx)
    assert line.startswith("Queued Bohemian Rhapsody by Queen on "
                           "Spotify device")
    assert "it starts right after you finish speaking" in line
    assert "Playing" not in line                     # acting-reliably: no lie
    assert ctx["deferred"] and not fake.last("PUT", "/v1/me/player/play")
    # without the speak flag the very same tool starts immediately
    line2 = spec.run({"query": "hide and seek"}, {"deferred": []})
    assert line2.startswith("Playing HIDE AND SEEK")
    play = fake.last("PUT", "/v1/me/player/play")
    assert play and play["json"]["uris"] == ["spotify:track:HIDE1"]


def test_resolve_failures_still_fail_at_tool_time(hub_env):
    hub, fake, _store, _clock, _sched = hub_env
    from hub.tools.spotify_tools import build_spotify_specs

    spec = next(s for s in build_spotify_specs(hub)
                if s.name == "spotify_play")
    ctx = {"speak_client": True, "deferred": []}
    # field-filtered queries are strict in the fake (plain queries are
    # forgiving and hand back the whole pool, like Spotify's best guess)
    with pytest.raises(SpotifyError):
        spec.run({"query": 'track:"zzz nothing zzz"'}, ctx)
    assert not ctx.get("deferred")                   # nothing queued
    assert hub.status()["deferred_pending"] == 0
    assert not fake.last("PUT", "/v1/me/player/play")


# ── server level: /api/chat field, claim route, safety net, timer turns ────

def play_step(query="bohemian rhapsody"):
    return {"content": "",
            "tool_calls": [{"id": "c1", "name": "spotify_play",
                            "arguments": json.dumps({"query": query})}]}


class ChatEnv:
    def __init__(self, tmp_path, steps):
        self.fake = FakeSpotify()
        self.clock = FakeClock()
        self.sched = FakeScheduler()
        self.llm = ScriptedLLM(steps)
        self.app = create_app(
            tmp_path / "hubdata",
            llm_defaults={"base_url": self.llm.base_url, "model": "auto"},
            tools_defaults={"permissions": {"spotify_play": "always"}},
            spotify_defaults={"enabled": True, "client_id": CID,
                              "device_name": "Riko",
                              "accounts_url": self.fake.base,
                              "api_url": self.fake.base + "/v1",
                              "scheduler": self.sched})
        seed_tokens(self.app.state.store)
        self.client = TestClient(self.app)

    def stop(self):
        self.llm.stop()
        self.fake.stop()

    def events(self, name):
        got = self.client.get("/api/events?after=0&wait=0").json()["events"]
        return [e for e in got if e["type"] == name]


@pytest.fixture
def chat(tmp_path):
    env = None

    def make(steps):
        nonlocal env
        if env:
            env.stop()
        env = ChatEnv(tmp_path, steps)
        return env
    yield make
    if env:
        env.stop()


def test_speak_client_defers_and_claim_route_starts(chat):
    env = chat([play_step(), {"content": "playing it right after this ♪"}])
    r = env.client.post("/api/chat",
                        json={"text": "play bohemian rhapsody",
                              "speak_client": True})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "playing it right after this ♪"
    mas = body["music_after_speech"]
    assert mas["label"] == "Bohemian Rhapsody - Queen"
    assert mas["fallback_s"] == DEFERRED_FALLBACK_S
    assert set(mas) == {"token", "label", "fallback_s"}
    assert not env.fake.last("PUT", "/v1/me/player/play")      # queued only
    # the events stream carries the same field on turn_finished
    tf = [e for e in env.events("turn_finished")
          if e.get("message_id") == body["message_ids"][1]]
    assert tf and tf[0]["music_after_speech"] == mas
    # the desktop claims it after her speech: music actually starts
    env.fake.now = playing_snapshot()            # verify sees the play
    r = env.client.post(f"/api/spotify/deferred/{mas['token']}/start")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "label": "Bohemian Rhapsody - Queen",
                        "error": ""}
    assert env.fake.last("PUT", "/v1/me/player/play")["json"]["uris"] == \
        ["spotify:track:AAA"]
    # single use over HTTP too: second claim -> 409, unknown token -> 404
    assert env.client.post(
        f"/api/spotify/deferred/{mas['token']}/start").status_code == 409
    assert env.client.post(
        "/api/spotify/deferred/" + "0" * 40 + "/start").status_code == 404


def test_chat_without_speak_client_starts_immediately(chat):
    env = chat([play_step(), {"content": "it is playing ♪"}])
    r = env.client.post("/api/chat", json={"text": "play bohemian rhapsody"})
    assert r.status_code == 200 and "music_after_speech" not in r.json()
    play = env.fake.last("PUT", "/v1/me/player/play")
    assert play and play["json"]["uris"] == ["spotify:track:AAA"]


def test_voice_off_persona_is_never_deferred(chat):
    env = chat([play_step(), {"content": "text only for you."}])
    r = env.client.put("/api/personas/riko/voice", json={"mode": "off"})
    assert r.status_code == 200
    r = env.client.post("/api/chat",
                        json={"text": "play bohemian rhapsody",
                              "speak_client": True})
    assert r.status_code == 200
    assert "music_after_speech" not in r.json()
    assert env.fake.last("PUT", "/v1/me/player/play") is not None


def test_safety_net_route_level_starts_without_claim(chat):
    env = chat([play_step(), {"content": "music coming up ♪"}])
    r = env.client.post("/api/chat",
                        json={"text": "play bohemian rhapsody",
                              "speak_client": True})
    token = r.json()["music_after_speech"]["token"]
    assert not env.fake.last("PUT", "/v1/me/player/play")
    env.sched.fire_live()                            # desktop never claimed
    assert env.fake.last("PUT", "/v1/me/player/play")["json"]["uris"] == \
        ["spotify:track:AAA"]
    assert env.client.post(
        f"/api/spotify/deferred/{token}/start").status_code == 409


def _fire_due_timer(env, prompt_query):
    """Insert an already-due timer and run the scheduler tick synchronously.
    `captured` mirrors what the set-turn stores (docs/TIMERS.md)."""
    store = env.app.state.store
    due = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    row = store.add_timer(
        persona_id="riko", label="music", prompt=f"play {prompt_query}",
        due_at=due, cancel_on=[],
        captured={"settings": {"base_url": env.llm.base_url, "model": "auto",
                               "tools_enabled": True},
                  "tool_ids": ["spotify_play"]})
    assert row is not None
    env.app.state.timer_scheduler.tick()


def test_timer_fired_turn_defers_when_a_desktop_client_is_online(chat):
    env = chat([play_step("hide and seek"), {"content": "time for music ♪"}])
    r = env.client.post("/api/clients/desktop-1/register",
                        json={"kind": "desktop", "name": "lain-box"})
    assert r.status_code == 200
    _fire_due_timer(env, "hide and seek")
    assert not env.fake.last("PUT", "/v1/me/player/play")      # deferred
    tf = [e for e in env.events("turn_finished") if e.get("origin") == "timer"]
    assert tf and "music_after_speech" in tf[0]
    mas = tf[0]["music_after_speech"]
    assert mas["label"] == "HIDE AND SEEK - (G)I-DLE"
    env.fake.now = playing_snapshot()
    r = env.client.post(f"/api/spotify/deferred/{mas['token']}/start")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert env.fake.last("PUT", "/v1/me/player/play")["json"]["uris"] == \
        ["spotify:track:HIDE1"]


def test_timer_fired_turn_starts_now_when_no_client_online(chat):
    env = chat([play_step("hide and seek"), {"content": "time for music ♪"}])
    _fire_due_timer(env, "hide and seek")
    tf = [e for e in env.events("turn_finished") if e.get("origin") == "timer"]
    assert tf and "music_after_speech" not in tf[0]
    assert env.fake.last("PUT", "/v1/me/player/play")["json"]["uris"] == \
        ["spotify:track:HIDE1"]
