"""Desktop side of "music starts after her announcement" (docs/SOLOIST.md).

The hub answers a music request made by voice with the deferred block
`music_after_speech: {token, label, fallback_s}`; this client:
  * tells the hub it will speak the reply (`speak_client: true` on /api/chat,
    only when a real voice is configured);
  * POSTs /api/spotify/deferred/<token>/start exactly once when the speech
    run ends (clip ended, speech skipped, TTS failed, viewer error/timeout)
    or on the hard fallback timer, whichever comes first;
  * restores the duck on every way out of a speech run, so a page that
    never reports the clip end can never hold the music quiet.

Everything runs against the FakeHub: exact route, token and auth asserted.
"""
import threading
import time

import pytest
import requests

from conftest import free_port, make_cfg
from riko import hub_client, session, viewer


def collect_events(url, got, want_types, timeout=20):
    """Poll /next (same helper test_session.py uses) until wanted types land."""
    deadline = time.monotonic() + timeout
    seen = {e["type"] for e in got}
    while time.monotonic() < deadline and not want_types <= seen:
        for e in requests.get(f"{url}/next?r=1", timeout=5).json()["events"]:
            got.append(e)
            seen.add(e["type"])
        time.sleep(0.05)
    return got


@pytest.fixture
def turn_env(monkeypatch, fake_hub, tmp_path):
    port = free_port()
    monkeypatch.setenv("RIKO_PORT", str(port))
    monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "avatars"))
    monkeypatch.setenv("FAKE_HUB_KEY", "test-hub-key")
    cfg = make_cfg(fake_hub.url)
    server = viewer.start(cfg)
    hub_client.connect(cfg)
    url = f"http://127.0.0.1:{port}"
    requests.get(f"{url}/next", timeout=5)  # start from an empty queue
    yield cfg, url, fake_hub
    server.shutdown()
    server.server_close()


def wait_until(fn, timeout=10.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if fn():
            return True
        time.sleep(0.02)
    return False


DEFER = {"token": "tok-7", "label": "Ironic - Alanis Morissette", "fallback_s": 5}


def test_chat_arms_deferred_and_start_posts_exact_route(turn_env):
    """tts off = the speech run ends at the bubble: the start must fire then."""
    cfg, url, fake_hub = turn_env
    fake_hub.music_after_speech = DEFER
    s = session.Session(cfg, source="test")
    s.submit_text("play Ironic")
    collect_events(url, [], {"say"})
    assert wait_until(lambda: fake_hub.deferred_starts)
    assert fake_hub.deferred_starts == [{"token": "tok-7",
                                         "auth": "Bearer test-hub-key"}]
    # and exactly once, even after more time (the fallback timer must not double-fire)
    time.sleep(1.0)
    assert len(fake_hub.deferred_starts) == 1


def test_chat_body_speak_client_flag(turn_env):
    """speak_client: true only when THIS client will voice the reply."""
    cfg, url, fake_hub = turn_env
    s = session.Session(cfg, source="test")  # cfg tts: none
    s.submit_text("hello")
    assert wait_until(lambda: fake_hub.chat_requests)
    assert "speak_client" not in fake_hub.chat_requests[-1]

    speaking_cfg = dict(cfg, tts="hub")  # this desktop will speak
    s2 = session.Session(speaking_cfg, source="test")
    s2.submit_text("hello again")
    assert wait_until(lambda: len(fake_hub.chat_requests) >= 2)
    assert fake_hub.chat_requests[-1]["speak_client"] is True


def test_timer_turn_starts_deferred_after_reply(turn_env):
    """The same contract rides the events stream (timer/other turns)."""
    cfg, url, fake_hub = turn_env
    s = session.Session(cfg, source="test")
    s._turns.put(("timer", {"reply": "On it — that's your timer.",
                            "persona": "default",
                            "music_after_speech": DEFER}))
    collect_events(url, [], {"say"})
    assert wait_until(lambda: fake_hub.deferred_starts)
    assert fake_hub.deferred_starts[0]["token"] == "tok-7"


def test_fallback_timer_fires_once_when_speech_stalls(turn_env, monkeypatch):
    """Speech wedged past fallback_s: start anyway; the late end must not
    post a second time."""
    cfg, url, fake_hub = turn_env
    fake_hub.music_after_speech = dict(DEFER, fallback_s=0.4)
    gate = threading.Event()
    real_play = viewer.play

    def wedged_play(*a, **k):
        try:
            real_play(*a, **k)  # emits say etc.; then pretend the clip hangs
        finally:
            gate.wait(10)

    monkeypatch.setattr(session.viewer, "play", wedged_play)
    s = session.Session(cfg, source="test")
    s.submit_text("play Ironic")
    try:
        assert wait_until(lambda: fake_hub.deferred_starts, timeout=8)
        assert len(fake_hub.deferred_starts) == 1   # fired on the fallback timer
        time.sleep(0.5)
        assert len(fake_hub.deferred_starts) == 1
    finally:
        gate.set()


def test_viewer_error_still_restores_duck_and_starts_music(turn_env, monkeypatch):
    """A viewer.play blow-up (or a wedged page's carry-on) is an end of the
    speech run: duck restored exactly once, deferred music started."""
    cfg, url, fake_hub = turn_env
    fake_hub.music_after_speech = DEFER
    ducks = []
    monkeypatch.setattr(session.viewer, "play",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("page gone")))
    s = session.Session(cfg, source="test")
    s.on_speak = ducks.append
    s.submit_text("play Ironic")
    assert wait_until(lambda: ducks and False in ducks)
    assert ducks[0] is True and ducks[-1] is False
    assert wait_until(lambda: fake_hub.deferred_starts)
    assert fake_hub.deferred_starts[0]["token"] == "tok-7"


def test_no_deferral_no_start_call(turn_env):
    """A reply without the block never touches the deferred route."""
    cfg, url, fake_hub = turn_env
    s = session.Session(cfg, source="test")
    s.submit_text("hello")
    collect_events(url, [], {"say"})
    time.sleep(0.3)
    assert fake_hub.deferred_starts == []
