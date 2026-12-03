"""Round MA4, desktop side: detecting the Music Assistant desktop companion
and registering its player with the hub (docs/MUSIC_ASSISTANT.md "Round
MA4"). Never reads the owner's companion settings, /proc or session bus:
every input is a temp file / fake dir / fake bus-name list."""
import json

from riko import client_tools
from riko import hub_client
from riko.music import ma_companion as mac

PLAYER = "Desk PC"


def settings(tmp_path, **over):
    data = {"discord_rpc_enabled": False, "sendspin_enabled": True,
            "sendspin_player_name": PLAYER, "volume_control_mode": "software",
            "sendspin_server_url": "ws://192.0.2.10:8095/sendspin"}
    data.update(over)
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(data))
    return p


def proc(tmp_path, running=True, comm="music-assistant",
         cmd=b"music-assistant-companion\0"):
    root = tmp_path / "proc"
    (root / "1").mkdir(parents=True)
    (root / "1" / "comm").write_text("systemd\n")
    (root / "1" / "cmdline").write_bytes(b"/sbin/init\0")
    if running:
        (root / "4242").mkdir()
        (root / "4242" / "comm").write_text(comm + "\n")
        (root / "4242" / "cmdline").write_bytes(cmd)
    (root / "self").mkdir()
    return root


def no_names():
    return []


def test_settings_path_is_overridable_and_never_the_owners(tmp_path,
                                                          monkeypatch):
    # conftest points the env at a throwaway path for the whole run
    assert "riko-test-state" in str(mac.config_path({}))
    monkeypatch.setenv(mac.CONFIG_ENV, str(tmp_path / "x.json"))
    assert mac.config_path({"ma_companion_config": "/elsewhere"}) \
        == tmp_path / "x.json"
    monkeypatch.delenv(mac.CONFIG_ENV)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert mac.config_path({}) == (tmp_path / "xdg" /
                                   "music-assistant-companion" /
                                   "settings.json")
    assert mac.config_path({"ma_companion_config": str(tmp_path / "c.json")}
                           ) == tmp_path / "c.json"


def test_settings_are_read_only(tmp_path):
    p = settings(tmp_path)
    before = p.read_bytes()
    mtime = p.stat().st_mtime_ns
    root = proc(tmp_path)
    for _ in range(3):
        mac.companion_player({}, path=p, proc_root=root,
                             list_names=no_names)
    assert p.read_bytes() == before and p.stat().st_mtime_ns == mtime


def test_registered_while_running_with_sendspin_on(tmp_path):
    p = settings(tmp_path)
    assert mac.companion_player({}, path=p, proc_root=proc(tmp_path),
                                list_names=no_names) == {
        "kind": "sendspin", "name": PLAYER}


def test_mpris_name_alone_counts_as_running(tmp_path):
    p = settings(tmp_path)
    names = lambda: ["org.freedesktop.DBus",               # noqa: E731
                     "org.mpris.MediaPlayer2.io_music_assistant_companion"
                     ".instance4242"]
    assert mac.companion_player({}, path=p,
                                proc_root=proc(tmp_path, running=False),
                                list_names=names)["name"] == PLAYER


def test_not_registered_cases(tmp_path):
    root = proc(tmp_path)
    off = proc(tmp_path / "off", running=False)
    assert mac.companion_player({}, path=tmp_path / "missing.json",
                                proc_root=root, list_names=no_names) is None
    for over in ({"sendspin_enabled": False}, {"sendspin_player_name": ""},
                 {"sendspin_player_name": "   "},
                 {"sendspin_enabled": "true"}):         # must be a real bool
        p = settings(tmp_path, **over)
        assert mac.companion_player({}, path=p, proc_root=root,
                                    list_names=no_names) is None, over
    p = settings(tmp_path)
    # not running: no process, no MPRIS name
    assert mac.companion_player({}, path=p, proc_root=off,
                                list_names=no_names) is None
    # another process named alike is not the companion
    other = proc(tmp_path / "o", comm="music-assistant-x",
                 cmd=b"/usr/bin/music-assistant-server\0")
    assert mac.companion_player({}, path=p, proc_root=other,
                                list_names=no_names) is None
    # the desktop setting turns it all off (bool or YAML-ish string)
    for v in (False, "off", "false"):
        assert mac.companion_player({"music_assistant": v}, path=p,
                                    proc_root=root,
                                    list_names=no_names) is None, v
    (tmp_path / "bad.json").write_text("[1, 2]")
    assert mac.read_config(tmp_path / "bad.json") is None
    (tmp_path / "junk.json").write_text("{nope")
    assert mac.read_config(tmp_path / "junk.json") is None


def test_watcher_applies_on_change_only(tmp_path):
    state = {"mp": None}
    applied, heard, logs = [], [], []
    w = mac.CompanionWatcher(applied.append, {}, detect=lambda: state["mp"],
                             log=logs.append)
    w.listeners.append(heard.append)
    assert w.check() is True and applied == [None]        # first: tell
    assert w.check() is False                             # unchanged
    state["mp"] = {"kind": "sendspin", "name": PLAYER}    # started
    assert w.check() is True
    state["mp"] = {"kind": "sendspin", "name": "Office"}  # renamed
    assert w.check() is True
    assert w.check() is False
    state["mp"] = None                                    # stopped
    assert w.check() is True
    assert applied == [None, {"kind": "sendspin", "name": PLAYER},
                       {"kind": "sendspin", "name": "Office"}, None]
    assert heard == applied
    assert any("Desk PC" in line for line in logs)


def test_watcher_survives_detect_and_apply_errors():
    def boom():
        raise OSError("nope")

    def bad_apply(mp):
        raise RuntimeError("hub down")
    logs = []
    w = mac.CompanionWatcher(bad_apply, {}, detect=boom, log=logs.append)
    assert w.check() is True                     # None applied (and failed)
    assert w.current is None and logs


def test_interval_is_30_seconds():
    assert mac.RECHECK_S == 30.0
    assert mac.CompanionWatcher(lambda mp: None).interval == 30.0


# ── the client runtime carries music_player on every registration ──────
class FakeHub:
    def __init__(self):
        self.registrations = []

    def client_register(self, client_id, name, kind="desktop", platform="",
                        tools=(), body=None, **extra):
        self.registrations.append(dict(extra))
        return {"ok": True, "heartbeat_s": 30}


def runtime(hub):
    return client_tools.ClientRuntime(hub, [], {}, client_id="pc-1",
                                      heartbeat_interval=30)


def test_runtime_re_registers_on_music_player_change():
    hub = FakeHub()
    rt = runtime(hub)
    rt._register()
    assert hub.registrations == [{}]              # no player: field omitted
    mp = {"kind": "sendspin", "name": PLAYER}
    assert rt.set_music_player(mp)["changed"] is True
    assert hub.registrations[-1] == {"music_player": mp}
    assert rt.set_music_player(dict(mp))["changed"] is False
    assert len(hub.registrations) == 2            # idempotent
    rt.set_body({"actions": ["wave"], "expressions": []})
    assert hub.registrations[-1] == {"music_player": mp}   # rides along
    rt.set_music_player(None)
    assert hub.registrations[-1] == {}            # hub forgets the player


def test_runtime_not_registered_yet_just_remembers():
    hub = FakeHub()
    rt = runtime(hub)
    rt.set_music_player({"kind": "sendspin", "name": PLAYER})
    assert hub.registrations == []
    rt._register()
    assert hub.registrations == [{"music_player": {"kind": "sendspin",
                                                   "name": PLAYER}}]


def test_hub_client_register_body_shape(monkeypatch):
    sent = []
    hc = hub_client.HubClient("http://192.0.2.1:8002")
    monkeypatch.setattr(hc, "_json",
                        lambda method, path, **kw: sent.append(
                            (method, path, kw.get("json"))) or {})
    hc.client_register("pc-1", "Riko desktop", tools=[],
                       music_player={"kind": "sendspin", "name": PLAYER})
    hc.client_register("pc-1", "Riko desktop", tools=[])
    assert sent[0][1] == "/api/clients/pc-1/register"
    # the same field shape the Show sends since MA2 (HubClient.kt)
    assert sent[0][2]["music_player"] == {"kind": "sendspin", "name": PLAYER}
    assert "music_player" not in sent[1][2]
    hc.ma_client_player("pc-1")
    assert sent[-1][:2] == ("GET", "/api/music-assistant/client-player")


def test_character_config_documents_the_setting():
    import pathlib
    import yaml
    root = pathlib.Path(__file__).resolve().parents[1]
    cfg = yaml.safe_load((root / "character_config.yaml").read_text())
    assert cfg["desktop"]["music"]["music_assistant"] is True
    assert "MA4" in (root / "character_config.yaml").read_text()
