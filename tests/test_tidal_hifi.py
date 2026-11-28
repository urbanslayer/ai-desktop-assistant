"""riko/music/tidal_hifi.py — the TIDAL Hi-Fi wrapper (docs/ANDROID.md T3).

All against tests/fake_tidalhifi.py on a scratch port, built from the real
9.0.1 sources: never the real app, never the owner's live 47836, nothing is
ever launched (fake launcher/index/runner record the exact argv), and the
app's own config is a tmp file with the REAL key shape (never the owner's
~/.config/tidal-hifi/config.json — $XDG_CONFIG_HOME is a throwaway in
conftest and $RIKO_TIDALHIFI_CONFIG pins the path explicitly).
"""
import json

import pytest

from riko.music import tidal_hifi as th
from tests.fake_tidalhifi import FakeTidalHiFi

# The owner's launcher line verbatim (AUR tidal-hifi-bin 9.0.1 desktop file)
OWNER_EXEC = ("tidal-hifi --enable-features=UseOzonePlatform "
              "--ozone-platform-hint=auto "
              "--enable-features=WaylandWindowDecorations %U")


def write_app_config(tmp_path, monkeypatch, port=th.DEFAULT_PORT,
                     hostname="127.0.0.1", api=True, mpris=True):
    """A tidal-hifi config.json with the REAL key shape (extra unrelated
    keys included — the parser must ignore them)."""
    cfg = {"theme": "Dark", "api": api,
           "apiSettings": {"port": port, "hostname": hostname},
           "mpris": mpris, "playBackControl": True, "audioQuality": "HIGH"}
    path = tmp_path / "tidal-hifi" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("RIKO_TIDALHIFI_CONFIG", str(path))
    return path


class FakeIndex:
    """Stands in for riko.desktop_sense.apps.AppIndex."""

    def __init__(self, entry):
        self.entry = entry

    def resolve(self, want):
        return self.entry if str(want).removesuffix(".desktop") in (
            self.entry or {}).get("app", "\x00") else None


def installed_index():
    return FakeIndex({"id": "tidal-hifi.desktop", "app": "tidal-hifi",
                      "name": "TIDAL", "exec": OWNER_EXEC,
                      "path": "/usr/share/applications/tidal-hifi.desktop",
                      "tryexec": "tidal-hifi"})


@pytest.fixture()
def fake():
    srv = FakeTidalHiFi()
    srv.seed("track", "15257936", "Sample Title", "Sample Artist", "Sample Album")
    srv.seed("album", "463900363", "Sample Album", "Sample Artist")
    srv.seed("playlist", "36ea71a8-445e-41a4-82ab-6628c581535d",
             "Sample Playlist", "Sample Artist")
    yield srv
    srv.stop()


def api_for(fake, tmp_path, monkeypatch, **kw):
    write_app_config(tmp_path, monkeypatch, port=fake.port)
    return th.TidalHiFi({}, sleeper=lambda s: None, **kw)


# ── config discovery (real shapes, never the owner's file) ──────────────────

def test_config_reads_the_real_key_shape(tmp_path, monkeypatch):
    write_app_config(tmp_path, monkeypatch, port=47836)
    app_cfg = th.read_app_config()
    # port stays the string form of whatever the file held; resolve_endpoint
    # is what turns it into an int (and falls back on garbage)
    assert app_cfg == {"api": True, "mpris": True,
                       "host": "127.0.0.1", "port": "47836"}


def test_config_missing_or_garbage_is_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_TIDALHIFI_CONFIG",
                       str(tmp_path / "nope" / "config.json"))
    assert th.read_app_config() == {}
    bad = tmp_path / "broken.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("RIKO_TIDALHIFI_CONFIG", str(bad))
    host, port = th.resolve_endpoint(None, th.read_app_config())
    assert (host, port) == ("127.0.0.1", 47836)


def test_endpoint_priority_yaml_over_app_over_default(tmp_path, monkeypatch):
    write_app_config(tmp_path, monkeypatch, port=47836)
    app_cfg = th.read_app_config()
    assert th.resolve_endpoint(None, app_cfg) == ("127.0.0.1", 47836)
    assert th.resolve_endpoint({"host": "192.0.2.7", "port": 5},
                               app_cfg) == ("192.0.2.7", 5)
    # a non-numeric yaml port falls through to the app's, then default
    assert th.resolve_endpoint({"port": "oops"},
                               app_cfg) == ("127.0.0.1", 47836)
    monkeypatch.delenv("RIKO_TIDALHIFI_CONFIG")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nowhere"))
    assert th.resolve_endpoint({}, {}) == ("127.0.0.1", 47836)


# ── health / launch / wait ──────────────────────────────────────────────────

def test_health_ok_and_unreachable(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    data = api.health()
    assert data["status"] == "healthy" and data["service"] == "tidal-hifi-api"
    assert ("GET", "/health", "") in fake.requests
    fake.healthy = False
    assert api.health() is None              # 503 is not healthy
    fake.healthy = True
    fake.stop()
    assert api.health() is None              # connection refused -> None


def test_launch_uses_the_safe_desktop_launcher_exact_argv(
        fake, tmp_path, monkeypatch):
    """The launch is open_app on the installed desktop id; the recorded
    argv must be exactly gtk-launch <id> (gtk-launch present) or the
    sanitized Exec argv — never a shell string, %U field code dropped."""
    launched = []
    api = api_for(fake, tmp_path, monkeypatch, index=installed_index(),
                  runner=launched.append)
    assert api.installed() is True
    import riko.desktop_sense.apps as apps
    monkeypatch.setattr(apps.shutil, "which",
                        lambda name: "/usr/bin/" + name
                        if name == "gtk-launch" else None)
    api.launch()
    assert launched == [["__launch__", "gtk-launch", "tidal-hifi"]]
    # without gtk-launch/gio: the sanitized Exec argv, verbatim flags
    launched.clear()
    monkeypatch.setattr(apps.shutil, "which", lambda name: None)
    api.launch()
    assert launched == [["__launch__", "tidal-hifi",
                         "--enable-features=UseOzonePlatform",
                         "--ozone-platform-hint=auto",
                         "--enable-features=WaylandWindowDecorations"]]


def test_launch_waits_and_reports_when_api_never_answers(
        tmp_path, monkeypatch):
    fake = FakeTidalHiFi()
    port = fake.port
    fake.stop()                               # the app is simply not there
    api = th.TidalHiFi({}, index=installed_index(), runner=lambda a: None,
                       sleeper=lambda s: None)
    monkeypatch.setenv("RIKO_TIDALHIFI_CONFIG", str(tmp_path / "gone.json"))
    api.port = port
    assert api.wait_for_health(0.2) is False
    out = api.launch(timeout=0.2)
    assert out["ok"] is False and "never answered" in out["error"]


def test_ensure_running_launches_only_when_installed(fake, tmp_path,
                                                     monkeypatch):
    fake.healthy = False                      # API off => needs a launch

    def fake_launch():
        calls.append("launch")
        fake.healthy = True                   # 'launch' brings the API up
        return {"launched": True}

    calls = []
    api = api_for(fake, tmp_path, monkeypatch, index=installed_index(),
                  launcher=fake_launch)
    assert api.ensure_running() is True
    assert calls == ["launch"]                # launched exactly once
    # not installed => no launch attempt at all
    api2 = api_for(fake, tmp_path, monkeypatch, index=FakeIndex(None),
                   launcher=lambda: calls.append("launch2") or {})
    api2._opener = lambda m, u: None          # unreachable
    assert api2.ensure_running() is False
    assert "launch2" not in calls


# ── play-by-id, the exact wire contract ────────────────────────────────────

def test_play_by_id_track_album_playlist_uuid(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    for kind, item in (("track", "15257936"), ("album", "463900363"),
                       ("playlist", "36ea71a8-445e-41a4-82ab-6628c581535d")):
        assert api.play_by_id(kind, item) == {"ok": True, "error": ""}
    assert [(m, p) for m, p, _q in fake.requests
            if m == "POST"] == [
        ("POST", "/player/play/track/15257936"),
        ("POST", "/player/play/album/463900363"),
        ("POST", "/player/play/playlist/36ea71a8-445e-41a4-82ab-6628c581535d")]
    assert fake.queue[-1] == ("playlist", "36ea71a8-445e-41a4-82ab-6628c581535d")


def test_play_400_body_surfaces_verbatim(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    out = api.play_by_id("movie", "123")      # the fake is the enum authority
    assert out["ok"] is False
    assert out["error"] == ("Invalid media type, expected one of: "
                            "track, album, playlist")


def test_play_unreachable_and_missing_id(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    fake.stop()
    assert api.play_by_id("track", "1") == {
        "ok": False, "error": "TIDAL Hi-Fi is not reachable"}
    api2 = api_for(FakeTidalHiFi(), tmp_path, monkeypatch)
    with pytest.raises(th.TidalHiFiError):
        api2.play_by_id("track", "  ")


# ── /current + verification ────────────────────────────────────────────────

def test_current_maps_the_real_fields(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    fake.set_media(title="Halo", artists="Beyoncé", album="RENAISSANCE",
                   status="playing", duration="3:28", durationInSeconds=208,
                   playingFrom="RENAISSANCE")
    info = api.current()
    assert info["title"] == "Halo" and info["status"] == "playing"
    assert info["artist"] == info["artists"] == "Beyoncé"
    assert info["durationInSeconds"] == 208 and info["playingFrom"]


def test_verify_playing_requires_status_and_title(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    fake.set_media(status="stopped", title="")
    assert api.verify_playing("Halo")["playing"] is False
    fake.set_media(status="playing", title="Halo")
    out = api.verify_playing("halo")          # case-insensitive
    assert out["playing"] is True and out["title"] == "Halo"
    assert api.verify_playing("Other Song")["playing"] is False
    assert api.verify_playing("")["playing"] is True   # no title to match


# ── volume: read via /current, write via PUT, duck + exact restore ─────────

def test_volume_roundtrip_exact_query(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    assert api.volume() == pytest.approx(0.7)
    assert api.set_volume(0.5) is True
    assert ("PUT", "/player/volume", "volume=0.5") in fake.requests
    assert api.volume() == pytest.approx(0.5)
    assert api.set_volume(0) is True          # 0 % is a real level
    assert ("PUT", "/player/volume", "volume=0") in fake.requests
    assert api.set_volume("nonsense") is False


def test_duck_captures_once_and_restores_exact_level(fake, tmp_path,
                                                     monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    fake.set_media(status="playing", title="Halo", volume=0.83)
    duck = th.TidalHifiDuck(api, fraction=0.15)
    duck.on_speak(True)
    assert api.volume() == pytest.approx(0.83 * 0.15)
    duck.on_speak(True)                       # second duck must not re-capture
    assert api.volume() == pytest.approx(0.83 * 0.15)
    duck.on_speak(False)
    assert api.volume() == pytest.approx(0.83)
    # the restore sent the EXACT captured level, not a rounding of it
    puts = [q for m, _p, q in fake.requests if m == "PUT"]
    assert puts[-1] == "volume=0.83"


def test_duck_skips_paused_and_gone_players(fake, tmp_path, monkeypatch):
    api = api_for(fake, tmp_path, monkeypatch)
    fake.set_media(status="paused", volume=0.9)
    duck = th.TidalHifiDuck(api, fraction=0.1)
    duck.on_speak(True)
    duck.on_speak(False)
    assert api.volume() == pytest.approx(0.9)          # untouched
    assert [q for m, _p, q in fake.requests if m == "PUT"] == []


def test_duck_never_raises_when_the_app_vanishes(tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_TIDALHIFI_CONFIG", str(tmp_path / "gone.json"))
    api = th.TidalHiFi({}, opener=lambda m, u: None)
    duck = th.TidalHifiDuck(api, fraction=0.15)
    duck.on_speak(True)
    duck.on_speak(False)
    duck.restore_now()


# ── DuckChain (desktop.py composes the music duck + the API duck) ───────────

def test_duck_chain_calls_every_duck_and_restores_in_reverse():
    calls = []

    class SpyDuck:
        def __init__(self, name):
            self.name = name

        def on_speak(self, speaking):
            calls.append((self.name, speaking))

        def restore_now(self):
            calls.append((self.name, "shutdown"))

    chain = th.DuckChain(SpyDuck("mpris"), None, SpyDuck("api"))
    chain.on_speak(True)
    chain.on_speak(False)
    assert calls == [("mpris", True), ("api", True),
                     ("api", False), ("mpris", False)]
    calls.clear()
    chain.restore_now()
    assert calls == [("api", "shutdown"), ("mpris", "shutdown")]


def test_duck_chain_survives_a_broken_duck():
    class Angry:
        def on_speak(self, speaking):
            raise RuntimeError("bus exploded")

        def restore_now(self):
            raise RuntimeError("bus exploded")

    calls = []

    class Calm:
        def on_speak(self, speaking):
            calls.append(speaking)

        def restore_now(self):
            calls.append("shutdown")

    chain = th.DuckChain(Angry(), Calm())
    chain.on_speak(True)
    chain.on_speak(False)
    chain.restore_now()
    assert calls == [True, False, "shutdown"]
