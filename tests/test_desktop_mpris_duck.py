"""Desktop music helpers kept after round MA6a (docs/MUSIC_ASSISTANT.md
"MA6"): the generic MPRIS duck for LOCAL players (TIDAL Hi-Fi, the official
Spotify client — moved out of the retired spotifyd manager into
riko/music/mpris_duck.py) and the loopback OAuth listener (the hub's own
Spotify connection, which still controls the Echos/phone). Fakes only — a
fake props-bus for ducking, a fake hub client for the listener. No
compositor, no live session, no real network.

The spotifyd/Soloist manager tests left with their modules (the desktop's
own Spotify player is retired)."""
import urllib.request

import pytest

from riko.music import mpris_duck as sd
from riko.music.mpris_duck import MPRIS_PLAYERS, MprisDuck
from riko.music.oauth_local import OAuthListener


def test_duck_targets_local_players_only_never_spotifyd_or_riko():
    # MA6a: spotifyd is gone from the list; Riko's own export never ducks
    assert MPRIS_PLAYERS == ("spotify", "tidal-hifi")
    assert sd.MPRIS_SELF == "riko"


# ── ducking (fake props-bus; silent no-op without it) ────────────────────────

class FakeProps:
    def __init__(self, volume=0.8, status="Playing"):
        self.volume = volume
        self.status = status
        self.set_calls = []

    def Get(self, iface, key):
        return {"Volume": self.volume, "PlaybackStatus": self.status}[key]

    def Set(self, iface, key, value):
        self.set_calls.append((key, float(value)))
        if key == "Volume":
            self.volume = float(value)


class BoomProps:
    def Get(self, iface, key):
        raise RuntimeError("no such property")

    def Set(self, iface, key, value):
        raise RuntimeError("denied")


def test_duck_and_restore():
    props = FakeProps(volume=0.8)
    duck = MprisDuck(0.15, bus={"tidal-hifi": props})
    duck.duck()
    assert props.volume == pytest.approx(0.8 * 0.15)
    duck.restore()
    assert props.volume == pytest.approx(0.8)             # original value back


def test_double_duck_is_noop_and_restore_idempotent():
    props = FakeProps(volume=0.5)
    duck = MprisDuck(0.2, bus={"tidal-hifi": props})
    duck.duck()
    ducked = props.volume
    duck.duck()                                           # nested speech
    assert props.volume == pytest.approx(ducked)          # not ducked twice
    duck.restore()
    assert props.volume == pytest.approx(0.5)
    duck.restore()                                        # no-op, no crash


def test_unduckable_player_skipped():
    bad, good = BoomProps(), FakeProps(volume=0.4)
    duck = MprisDuck(0.5, bus={"spotify": bad, "tidal-hifi": good})
    duck.duck()
    assert good.volume == pytest.approx(0.2)
    duck.restore()


def test_duck_skips_players_fronting_a_remote_session():
    # bug B's twin on the MPRIS leg (live 2026-11-12): a local Spotify
    # front player mirrors a Connect session held by the PHONE. Its
    # PlaybackStatus is NOT Playing (the active device owns playback), and
    # Set Volume would ride the session to the phone — exactly the write
    # that raced and left the owner's volume stuck low. Players that
    # aren't locally Playing must not be touched at all.
    front = FakeProps(volume=0.8, status="Paused")   # phone holds playback
    local = FakeProps(volume=0.6, status="Playing")
    duck = MprisDuck(0.5, bus={"spotify-front": front, "tidal-hifi": local})
    duck.duck()
    assert front.set_calls == []                     # remote front untouched
    assert local.volume == pytest.approx(0.3)
    duck.restore()
    assert local.volume == pytest.approx(0.6)


def test_restore_now_restores_a_live_duck():
    # desktop shutdown hook: duck active, speech never closed
    props = FakeProps(volume=0.6, status="Playing")
    duck = MprisDuck(0.5, bus={"p": props})
    duck.duck()
    assert props.volume == pytest.approx(0.3)
    duck.restore_now()
    assert props.volume == pytest.approx(0.6)


def test_no_bus_silent_noop():
    duck = MprisDuck(0.15, bus=None)                      # module default path
    monkeypatch_target = sd.SESSION_BUS
    try:
        sd.SESSION_BUS = lambda: (_ for _ in ()).throw(RuntimeError("no dbus"))
        duck.duck()                                       # must not raise
        duck.restore()
        duck.on_speak(True)
        duck.on_speak(False)
    finally:
        sd.SESSION_BUS = monkeypatch_target
    assert duck._saved == {}


def test_on_speak_hook_wires_duck_and_restore():
    props = FakeProps(volume=1.0)
    duck = MprisDuck(0.1, bus={"tidal-hifi": props})
    duck.on_speak(True)
    assert props.volume == pytest.approx(0.1)
    duck.on_speak(False)
    assert props.volume == pytest.approx(1.0)


# ── loopback OAuth listener ──────────────────────────────────────────────────

class FakeHub:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def _json(self, method, path, json=None):
        self.calls.append((method, path, json))
        if method == "GET":
            return {"url": "https://accounts/example?state=ST", "state": "ST"}
        if self.fail:
            raise RuntimeError("409 no handshake")
        return {"connected": True}


class TestOAuthListener:
    def test_callback_forwards_and_answers(self):
        hub = FakeHub()
        # port 0 = OS-picked; the listener builds redirect_uri from self.port
        listener = OAuthListener(hub, port=0, log=lambda *a: None)
        # port 0 binds ephemerally; recover the real port after start
        assert listener.start()
        try:
            port = listener._server.server_address[1]
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/callback?code=CODE9&state=ST",
                    timeout=5) as resp:
                page = resp.read().decode()
            assert resp.status == 200
            assert "close" in page.lower()
            method, path, payload = hub.calls[-1]
            assert (method, path) == ("POST", "/api/spotify/connect")
            assert payload["code"] == "CODE9" and payload["state"] == "ST"
            assert payload["redirect_uri"].startswith("http://127.0.0.1:")
            assert payload["redirect_uri"].endswith("/callback")
        finally:
            listener.stop()

    def test_callback_error_page_on_hub_failure(self):
        hub = FakeHub(fail=True)
        listener = OAuthListener(hub, port=0, log=lambda *a: None)
        listener.start()
        try:
            port = listener._server.server_address[1]
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/callback?code=X&state=ST")
            try:
                urllib.request.urlopen(req, timeout=5)
                code = 200
            except urllib.error.HTTPError as e:
                code = e.code
            assert code == 400
            assert "hub refused" in listener.last_error or "409" in listener.last_error
        finally:
            listener.stop()

    def test_user_denied_forwarded_as_error(self):
        hub = FakeHub()
        listener = OAuthListener(hub, port=0, log=lambda *a: None)
        ok, detail = listener.handle_callback(
            "error=access_denied&error_description=user%20denied")
        assert ok is False and detail == "user denied"
        assert hub.calls == []                            # nothing POSTed
