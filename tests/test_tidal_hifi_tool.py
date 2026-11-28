"""The `tidal_play_local` client tool: contract shape, registration gate,
and the desktop pack wiring (docs/API.md "tidal_play_local — client tool
contract", docs/ANDROID.md T3). Fake app on a scratch port; the executor
gets a fake sleeper (no real 2 s waits) and a fake index (nothing is ever
launched).
"""
import pytest

from riko.music import tidal_hifi as th
from tests.fake_tidalhifi import FakeTidalHiFi
from tests.test_tidal_hifi import FakeIndex, installed_index, write_app_config


@pytest.fixture()
def fake():
    srv = FakeTidalHiFi()
    srv.seed("track", "15257936", "Halo", "Beyoncé", "RENAISSANCE")
    srv.seed("album", "463900363", "RENAISSANCE", "Beyoncé")
    yield srv
    srv.stop()


def pack_for(fake, tmp_path, monkeypatch, index=None):
    write_app_config(tmp_path, monkeypatch, port=fake.port)
    api = th.TidalHiFi({}, index=index if index is not None else
                       installed_index(), sleeper=lambda s: None)
    return th.TidalLocalPack(api, th.read_app_config())


class FakeRuntime:
    def __init__(self):
        self.set_tools_calls = []

    def set_tools(self, tools, executors):
        self.set_tools_calls.append((tools, executors))
        return {"ok": True}


# ── registration: only when installed; permission_default 'always' ─────────

def test_install_registers_always_lane_provider_with_always_policy(
        fake, tmp_path, monkeypatch):
    """Same hook as the read-aloud pack: client_tools.register_extra
    (always lane, so the awareness gate does not hide TIDAL) + a live
    set_tools re-register."""
    from riko import client_tools
    pack = pack_for(fake, tmp_path, monkeypatch)
    seen = {}
    real = client_tools.register_extra

    def spy_register(provider, always=False):
        seen["provider"], seen["always"] = provider, always
        real(provider, always=always)

    monkeypatch.setattr(client_tools, "register_extra", spy_register)
    runtime = FakeRuntime()
    try:
        assert th.install(pack, runtime=runtime) is True
        assert seen["always"] is True
        tools, executors = seen["provider"](sense=None)
        entry, = tools
        assert entry["name"] == "tidal_play_local"
        assert entry["permission_default"] == "always" and entry["risk"] == "act"
        assert entry["parameters"]["properties"]["artist"]["type"] == "string"
        assert "required" not in entry["parameters"]  # contract: five optional
        #     string fields
        assert executors == {"tidal_play_local": pack.executor}
        # live re-register happened, and the catalogue the runtime got carries
        # the entry (the always lane collects our provider)
        catalogue, ex = runtime.set_tools_calls[0]
        assert any(t.get("name") == "tidal_play_local" for t in catalogue)
        assert ex["tidal_play_local"] is pack.executor
    finally:
        if "provider" in seen:
            client_tools.unregister_extra(seen["provider"])


def test_install_no_runtime_no_registration(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    logs = []
    assert th.install(pack, runtime=None, log=logs.append) is False


def test_install_api_off_still_registers_with_hint(fake, tmp_path,
                                                   monkeypatch):
    from riko import client_tools
    pack = pack_for(fake, tmp_path, monkeypatch)
    pack.app_cfg["api"] = False
    runtime = FakeRuntime()
    logs = []
    monkeypatch.setattr(client_tools, "register_extra",
                        lambda p, always=False: None)
    assert th.install(pack, runtime=runtime, log=logs.append) is True
    assert any("enable API" in m for m in logs)


# ── contract: args in, ONE plain line + separate link out ──────────────────

def test_executor_happy_path_verifies_via_current(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    out = pack.executor({"kind": "track", "id": "15257936", "title": "Halo",
                         "url": "https://tidal.com/track/15257936",
                         "artist": "Beyoncé"})
    assert out["line"] == "Playing Halo — Beyoncé"
    assert out["link"] == "https://tidal.com/track/15257936"
    assert "http" not in out["line"]           # no URL in spoken text
    # the play hit the wire before the verification read
    order = [(m, p) for m, p, _ in fake.requests]
    assert order.index(("POST", "/player/play/track/15257936")) \
        < order.index(("GET", "/current"))


def test_executor_id_comes_from_url_when_id_empty(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    out = pack.executor({"kind": "album", "id": "", "title": "RENAISSANCE",
                         "url": "tidal.com/album/463900363"})
    assert out["line"] == "Playing RENAISSANCE — Beyoncé"
    assert out["link"] == "https://tidal.com/album/463900363"
    assert ("POST", "/player/play/album/463900363", "") in fake.requests


def test_executor_artist_refused_with_link_not_line(fake, tmp_path,
                                                    monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    out = pack.executor({"kind": "artist", "id": "",
                         "url": "https://tidal.com/browse/artist/15919142"})
    assert "http" not in out["line"]
    assert "artist" in out["line"].lower()
    assert out["link"] == "https://tidal.com/browse/artist/15919142"
    assert not [1 for m, p, _ in fake.requests if m == "POST"]  # no wire play


def test_executor_400_text_surfaces_plain(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    out = pack.executor({"kind": "movie", "id": "7"})
    assert out["line"] == ("Invalid media type, expected one of: "
                           "track, album, playlist")
    assert out["link"] == ""


def test_executor_no_playable_id(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    out = pack.executor({"kind": "track", "id": "", "url": ""})
    assert out["line"] == "I don't have a playable TIDAL id for that"


def test_executor_unverified_play_says_so(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    # the fake accepts the play but the app 'never starts' (no catalog seed)
    out = pack.executor({"kind": "track", "id": "99999999",
                         "title": "Ghost Song"})
    assert out["line"] == "I sent it to TIDAL, but it didn't report playing"
    assert ("POST", "/player/play/track/99999999", "") in fake.requests


def test_executor_launches_closed_app_before_play(fake, tmp_path, monkeypatch):
    fake.healthy = False
    calls = []

    def fake_launch():
        calls.append(1)
        fake.healthy = True
        return {"launched": True}

    pack = pack_for(fake, tmp_path, monkeypatch)
    pack.api._launcher = fake_launch
    out = pack.executor({"kind": "track", "id": "15257936", "title": "Halo"})
    assert calls == [1] and out["line"] == "Playing Halo — Beyoncé"


def test_executor_waits_the_documented_two_seconds(fake, tmp_path, monkeypatch):
    pack = pack_for(fake, tmp_path, monkeypatch)
    slept = []
    pack.api._sleeper = slept.append
    pack.executor({"kind": "track", "id": "15257936", "title": "Halo"})
    assert slept == [th.VERIFY_DELAY_S] and th.VERIFY_DELAY_S == 2.0


# ── registration: only when installed; permission_default 'always' ─────────

def test_build_pack_none_when_not_installed(tmp_path, monkeypatch):
    write_app_config(tmp_path, monkeypatch)
    cfg = {"desktop": {"tidal_hifi": {}}}
    api = th.TidalHiFi(cfg["desktop"]["tidal_hifi"], index=FakeIndex(None))
    assert api.installed() is False
    monkeypatch.setattr(th.TidalHiFi, "installed", lambda self: False,
                        raising=True)
    assert th.build_pack(cfg) is None


def test_build_pack_respects_disabled_section(tmp_path, monkeypatch):
    write_app_config(tmp_path, monkeypatch)
    assert th.build_pack({"desktop": {"tidal_hifi": {"enabled": False}}}) is None


def test_build_pack_lives_without_character_config(monkeypatch):
    # a client started without the section still builds (defaults apply);
    # only the install gate (installed .desktop id) decides registration
    monkeypatch.setattr(th.TidalHiFi, "installed", lambda self: True)
    pack = th.build_pack({})
    assert isinstance(pack, th.TidalLocalPack)
    assert (pack.api.host, pack.api.port) == ("127.0.0.1", 47836)
