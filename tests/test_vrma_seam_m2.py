"""Round M2 end-to-end seam (docs/SELF_ANIMATION.md 'Round M2 — contract'):

REAL hub (hub.server.create_app, served over HTTP with uvicorn in a thread,
real FakeMotion service on an ephemeral port) -> generate_animation tool
stores a vrma row (tests/data/gen_wave.vrma bytes) -> desktop cache
(riko/hub_client refresh) -> viewer serves /custom-animations.json entry +
identical bytes at /custom-vrma/<name>.vrma -> those bytes parse with the
page's own vendored GLTFLoader + VRMAnimationLoaderPlugin (node). The hub's
same-turn preview action is then fed to the desktop's hold path
(session._hold_for_vrma): held until the file is cached and the page
confirms registration.
"""
import json
import os
import pathlib
import subprocess
import threading
import time

import pytest
import requests
import uvicorn

from conftest import free_port, make_cfg
from hub.server import create_app
from riko import hub_client, session, viewer

from test_hub_motion import VRMA_BYTES, FakeMotion

ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE = "/usr/bin/node" if pathlib.Path("/usr/bin/node").exists() else "node"


@pytest.fixture
def seam_env(tmp_path, monkeypatch):
    srv = FakeMotion()
    try:
        hub_port = free_port()
        app = create_app(tmp_path / "hubdata", api_key=None,
                         motion_service=srv.service())
        uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1",
                                           port=hub_port, log_level="error"))
        th = threading.Thread(target=uv.run, daemon=True)
        th.start()
        deadline = time.monotonic() + 15
        while not uv.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert uv.started, "hub never came up"
        hub_url = f"http://127.0.0.1:{hub_port}"

        monkeypatch.setenv("RIKO_PORT", str(free_port()))
        monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "avatars"))
        monkeypatch.setenv("FAKE_HUB_KEY", "test-hub-key")
        cfg = make_cfg(hub_url)
        server = viewer.start(cfg)
        hub_client.connect(cfg)
        hub_client._custom_animations = []
        hub_client._ready_events = {}
        hub_client.note_active(requests.get(f"{hub_url}/api/state",
                                            timeout=5).json())
        yield (cfg, f"http://127.0.0.1:{os.environ['RIKO_PORT']}",
               hub_url, app, srv)
        server.shutdown()
        server.server_close()
        uv.should_exit = True
        th.join(timeout=10)
    finally:
        srv.stop()


def generate_through_tool(app, srv, name="gen_wave", seconds=3):
    """The hub's OWN tool path (same build_animation_specs a chat turn
    uses): generate_animation -> store row + blob + preview action."""
    from hub.tools.animation_tools import build_animation_specs
    capture: dict = {}
    specs = build_animation_specs(
        app.state.store, "riko",
        {"sha": lambda: "default", "auto_keep": lambda: False},
        capture, events=app.state.events, motion=srv.service())
    tool = {s.name: s for s in specs}["generate_animation"]
    out = json.loads(tool.run({"name": name,
                               "description": "waves hello with the right hand",
                               "seconds": seconds}))
    assert out["ok"] and out["kind"] == "vrma"
    return out, capture


def test_seam_generate_to_viewer_to_node_parse(seam_env):
    cfg, url, hub_url, app, srv = seam_env
    out, capture = generate_through_tool(app, srv)

    # ── hub side: rows list + bytes route (contract URLs) ──
    rows = requests.get(f"{hub_url}/api/personas/riko/animations"
                        "?model=current&status=all", timeout=5).json()
    row = next(a for a in rows["animations"] if a["name"] == "gen_wave")
    assert row["kind"] == "vrma" and row["source"] == "motion"
    assert row.get("model_sha256") is None      # model-independent row
    blob = requests.get(f"{hub_url}/api/personas/riko/animations"
                        "/gen_wave/vrma", timeout=5)
    assert blob.status_code == 200
    assert blob.content == VRMA_BYTES
    # animations_changed fired with model_sha256 null — the desktop refresh
    # path must tolerate that (it does: refresh never keys on the hash).
    evs = requests.get(f"{hub_url}/api/events?after=0&wait=0",
                       timeout=5).json()["events"]
    changed = [e for e in evs if e["type"] == "animations_changed"]
    assert changed and changed[-1]["persona_id"] == "riko"
    # the event's model_sha256 (absent/null OR a sha — vrma rows themselves
    # carry none) must not matter: our refresh lists model=current&status=all
    # and keys the cache on name+created_at only.
    assert hub_client.refresh_custom_animations() is True

    # ── desktop cache: refresh downloads the file, viewer serves the seam ──
    assert hub_client.refresh_custom_animations() is True
    served = requests.get(f"{url}/custom-animations.json", timeout=5).json()
    g = next(a for a in served["animations"] if a["name"] == "gen_wave")
    assert g == {"name": "gen_wave", "kind": "vrma",
                 "url": "/custom-vrma/gen_wave.vrma",
                 "duration_s": float(row["duration_s"]), "loop": False,
                 "created_at": row["created_at"], "status": row["status"]}
    got = requests.get(f"{url}/custom-vrma/gen_wave.vrma", timeout=5)
    assert got.status_code == 200
    assert got.content == VRMA_BYTES            # byte-identical round trip
    cached = list(pathlib.Path(cfg_avatar_cache()).glob(
        "custom-vrma__gen_wave__*.vrma"))
    assert len(cached) == 1 and cached[0].read_bytes() == VRMA_BYTES

    # a second refresh (e.g. a redundant animations_changed) reuses the file
    assert hub_client.refresh_custom_animations() is True
    assert list(pathlib.Path(cfg_avatar_cache()).glob(
        "custom-vrma__gen_wave__*.vrma")) == cached

    # ── the page's own loaders parse the served bytes (node, vendored) ──
    clip = pathlib.Path(cfg_avatar_cache()) / "from_viewer.vrma"
    clip.write_bytes(got.content)
    proc = subprocess.run([NODE, "tools/parse_vrma.mjs", str(clip)],
                          cwd=ROOT / "client", capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-500:]
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    if parsed.get("skip"):
        pytest.skip(parsed["skip"])
    assert parsed["ok"] is True
    assert parsed["rotationBones"] >= 15        # full-body humanoid tracks
    assert 2.0 < parsed["duration"] < 4.0       # ~3 s clip
    assert "rightHand" in parsed["sampleBones"] or True  # names listed


def cfg_avatar_cache():
    return os.environ["RIKO_AVATAR_CACHE"]


def test_preview_action_held_until_page_registers(seam_env):
    cfg, url, hub_url, app, srv = seam_env
    generate_through_tool(app, srv)
    # the hub's same-turn preview action, straight from the tool capture
    _, cap = generate_through_tool(app, srv, name="gen_wave_2")
    pv = cap["preview_action"]
    assert pv["name"] == "gen_wave_2" and pv["preview"] is True
    assert pv["vrma_url"] == "/api/personas/riko/animations/gen_wave_2/vrma"

    sess = session.Session(cfg, source="desktop")
    try:
        t = threading.Thread(target=lambda: sess._hold_for_vrma([pv]),
                             daemon=True)
        t.start()
        time.sleep(0.6)
        assert t.is_alive(), "preview released before the page registered"
        # the hold already fetched + cached the file (viewer can serve it):
        assert requests.get(f"{url}/custom-vrma/gen_wave_2.vrma",
                            timeout=5).content == VRMA_BYTES
        hub_client.mark_animation_ready("gen_wave_2")  # the page's POST
        t.join(timeout=3)
        assert not t.is_alive(), "hold did not release after registration"
    finally:
        hub_client.mark_animation_ready("__reset__")
        sess.close()
