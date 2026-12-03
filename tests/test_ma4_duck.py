"""Round MA4: ducking the Music Assistant desktop companion while she speaks
(docs/MUSIC_ASSISTANT.md "Round MA4"). The companion's MPRIS mirrors
whatever MA queue it CONTROLS — possibly the Show's — so the duck asks the
HUB whether the PC's own MA player is playing, never MPRIS. Fake bus props
in the MprisDuck test style; no session bus, no hub."""
import pytest

from riko.music import ma_companion as mac
from riko.music import mpris_duck
from riko.music.tidal_hifi import DuckChain

NAME = "org.mpris.MediaPlayer2.io_music_assistant_companion.instance4242"
IFACE = mac.MPRIS_PLAYER_IFACE


class Props:
    """MPRIS props of the companion. `status` is what its MPRIS SAYS —
    'Playing' even when it only mirrors the Show's queue."""

    def __init__(self, volume=0.8, status="Playing", get_fails=False,
                 set_fails=False):
        self.volume = volume
        self.status = status
        self.get_fails = get_fails
        self.set_fails = set_fails
        self.sets = []
        self.closed = 0

    def Get(self, iface, prop):
        assert iface == IFACE
        if self.get_fails:
            raise RuntimeError("no such property")
        return {"Volume": self.volume, "PlaybackStatus": self.status}[prop]

    def Set(self, iface, prop, value):
        assert iface == IFACE and prop == "Volume"
        if self.set_fails:
            raise RuntimeError("read-only")
        self.sets.append(value)
        self.volume = value

    def close(self):
        self.closed += 1


class Hub:
    """The hub's client-player answer, switchable per test."""

    def __init__(self, playing=False, known=True, fail=False):
        self.playing, self.known, self.fail = playing, known, fail
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.fail:
            raise OSError("hub unreachable")
        return {"registered": True, "known": self.known,
                "playing": self.playing,
                "state": "playing" if self.playing else "idle",
                "entity_id": "media_player.desk_pc", "player": "Desk PC",
                "title": "Halo" if self.playing else "", "artist": "Beyoncé",
                "album": ""}


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def make(props, hub, fraction=0.15, clock=None):
    state = mac.PcPlayerState(hub, clock=clock or Clock(), log=lambda s: None)
    state.set_active({"kind": "sendspin", "name": "Desk PC"})
    duck = mac.MaCompanionDuck(state, fraction, bus=lambda: {NAME: props})
    return duck, state


def test_ducks_and_restores_exactly_when_the_pc_player_plays():
    props = Props(volume=0.73)
    duck, _ = make(props, Hub(playing=True))
    duck.on_speak(True)
    assert props.volume == pytest.approx(0.73 * 0.15)
    duck.on_speak(False)
    assert props.volume == 0.73                       # the exact level
    assert props.closed == 1                          # real-seam conn closed


def test_remote_queue_mirror_never_ducks():
    # the companion's MPRIS says Playing (it mirrors the Show's queue), but
    # the hub says the PC's own MA player is idle → hands off
    props = Props(volume=0.6, status="Playing")
    duck, _ = make(props, Hub(playing=False))
    duck.on_speak(True)
    duck.on_speak(False)
    assert props.sets == [] and props.volume == 0.6


def test_unknown_hub_state_never_ducks():
    for hub in (Hub(playing=True, known=False), Hub(fail=True)):
        props = Props()
        duck, _ = make(props, hub)
        duck.on_speak(True)
        assert props.sets == [], vars(hub)
        duck.on_speak(False)
        assert props.sets == []


def test_no_registered_player_never_asks_the_hub():
    props, hub = Props(), Hub(playing=True)
    state = mac.PcPlayerState(hub, clock=Clock(), log=lambda s: None)
    duck = mac.MaCompanionDuck(state, 0.15, bus=lambda: {NAME: props})
    duck.on_speak(True)
    assert props.sets == [] and hub.calls == 0


def test_volume_read_failure_means_no_duck():
    props = Props(get_fails=True)
    duck, _ = make(props, Hub(playing=True))
    duck.on_speak(True)
    duck.on_speak(False)
    assert props.sets == []


def test_set_failure_leaves_nothing_to_restore():
    props = Props(set_fails=True)
    duck, _ = make(props, Hub(playing=True))
    duck.on_speak(True)
    duck.on_speak(False)                       # no crash, nothing saved
    assert duck._saved is None


def test_idempotent_nested_lines_and_double_restore():
    props = Props(volume=0.5)
    duck, _ = make(props, Hub(playing=True))
    duck.on_speak(True)
    ducked = props.volume
    duck.on_speak(True)                        # second line, still speaking
    assert props.volume == ducked and len(props.sets) == 1
    duck.on_speak(False)
    duck.on_speak(False)
    duck.restore_now()
    assert props.sets == [ducked, 0.5]


def test_restore_runs_in_finally_even_when_the_set_raises():
    props = Props(volume=0.5)
    duck, _ = make(props, Hub(playing=True))
    duck.on_speak(True)
    props.set_fails = True                     # player vanished mid-line
    duck.on_speak(False)
    assert duck._saved is None                 # state cleared anyway
    props.set_fails = False
    duck.on_speak(True)                        # a fresh duck works again
    assert props.volume == pytest.approx(0.5 * 0.15 * 0.15)


def test_restore_after_the_pc_player_stopped_mid_line():
    # the duck decision is made ONCE at speech start; restore never asks
    props, hub = Props(volume=0.9), Hub(playing=True)
    duck, _ = make(props, hub)
    duck.on_speak(True)
    hub.playing = False
    duck.on_speak(False)
    assert props.volume == 0.9


def test_state_cache_is_at_most_two_seconds_old():
    clock, hub = Clock(), Hub(playing=True)
    props = Props()
    duck, state = make(props, hub, clock=clock)
    state.poll()
    n = hub.calls
    clock.t += 1.5
    assert state.playing() is True and hub.calls == n       # cached
    clock.t += 1.0                                          # 2.5 s old
    hub.playing = False
    assert state.playing() is False and hub.calls == n + 1  # re-asked


def test_only_companion_mpris_names_are_touched():
    other = Props(volume=0.4)
    comp = Props(volume=0.7)
    state = mac.PcPlayerState(Hub(playing=True), clock=Clock(),
                              log=lambda s: None)
    state.set_active({"kind": "sendspin", "name": "Desk PC"})
    duck = mac.MaCompanionDuck(state, 0.5, bus=lambda: {
        "org.mpris.MediaPlayer2.spotify": other, NAME: comp})
    duck.on_speak(True)
    assert other.sets == [] and comp.volume == pytest.approx(0.35)
    duck.on_speak(False)


def test_generic_mpris_duck_never_lists_the_companion():
    # MprisDuck only knows fixed player names; the companion's per-pid
    # name is never among them, so a remote-queue mirror can't be ducked
    # through the generic path either
    assert not any(n.startswith("io_music_assistant")
                   for n in mpris_duck.MPRIS_PLAYERS)


def test_chained_with_the_spotify_duck():
    class Spy:
        def __init__(self):
            self.calls = []

        def on_speak(self, s):
            self.calls.append(s)

        def restore_now(self):
            self.calls.append("restore")
    props = Props(volume=0.6)
    duck, _ = make(props, Hub(playing=True))
    spy = Spy()
    chain = DuckChain(spy, duck)
    chain.on_speak(True)
    assert props.volume == pytest.approx(0.09) and spy.calls == [True]
    chain.restore_now()                        # app quit mid-line
    assert props.volume == 0.6 and spy.calls[-1] == "restore"


def test_real_seam_without_a_bus_is_a_no_op(monkeypatch):
    # conftest pops the session bus env: the jeepney seam finds nothing
    monkeypatch.setattr(mac, "mpris_names", lambda list_names=None: [])
    state = mac.PcPlayerState(Hub(playing=True), clock=Clock(),
                              log=lambda s: None)
    state.set_active({"kind": "sendspin", "name": "Desk PC"})
    duck = mac.MaCompanionDuck(state, 0.15)
    duck.on_speak(True)
    duck.on_speak(False)
    assert duck._saved is None
