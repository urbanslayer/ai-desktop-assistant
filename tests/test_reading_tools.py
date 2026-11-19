"""read_aloud / reading_control / reading_status: exact contract shapes
(docs/READ_ALOUD.md "Desktop client tools"), registration lane, source
resolution rules (file-safety, ambiguity) and the `reading:` config."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from riko import client_tools
from riko.client_tools import ToolError
from riko.reading import sources
from riko.reading.config import load as load_config
from riko.reading.tools import reading_executors, reading_tools

ROOT = Path(__file__).resolve().parents[1]


# ── specs ────────────────────────────────────────────────────
def test_tool_specs_are_literal():
    tools = {t["name"]: t for t in reading_tools()}
    assert set(tools) == {"read_aloud", "reading_control", "reading_status"}
    ra = tools["read_aloud"]["parameters"]["properties"]
    assert set(ra) == {"query", "source", "path", "upload_id", "chapter",
                       "from_start"}
    assert ra["source"]["enum"] == ["auto", "file", "obsidian", "kate",
                                    "upload", "bookmark"]
    rc = tools["reading_control"]["parameters"]
    assert set(rc["properties"]) == {"action", "chapter"}
    assert rc["required"] == ["action"]
    assert set(rc["properties"]["action"]["enum"]) == {
        "pause", "resume", "stop", "next_paragraph", "previous_paragraph",
        "next_chapter", "previous_chapter", "goto_chapter", "where"}
    assert tools["reading_status"]["parameters"]["properties"] == {}
    assert all(t["parameters"]["additionalProperties"] is False
               for t in tools.values())
    # results are one-line `message` dicts — executors return what the
    # manager returns; the contract keeps them small.
    assert all(t["risk"] in ("read", "act") for t in tools.values())


class FakeMgr:
    def __init__(self):
        self.calls = []
        self.state = "idle"

    def start(self, prepared, *, chapter=None, from_start=False):
        self.calls.append(("start", prepared, chapter, from_start))
        return {"message": f"Okay, reading {prepared.title}, chapter 1.",
                "title": prepared.title, "chapter_index": 0,
                "chapters_total": 2, "chapter_title": "Ch 1",
                "resumed": False}

    def control(self, action, chapter=None):
        self.calls.append(("control", action, chapter))
        return {"message": "Pausing the book here.", "state": "paused"}

    def status(self):
        return {"state": "idle", "message": "Nothing is reading right now."}


def test_executors_pass_args_through():
    mgr = FakeMgr()
    ex = reading_executors(mgr, resolve_fn=lambda **kw: sources.Prepared(
        path=Path("/home/user/book.epub"), format="epub", title="Book",
        doc_key="k", size_bytes=1, source={"kind": "file", "path": "x"},
        extractor=object()))
    out = ex["read_aloud"](query="Book", source="auto", chapter=3,
                           from_start=True)
    kind, prepared, chapter, from_start = mgr.calls[0]
    assert (kind, chapter, from_start) == ("start", 3, True)
    assert out["message"].startswith("Okay, reading Book")
    out = ex["reading_control"](action="pause")
    assert out["message"] == "Pausing the book here." and out["state"] == "paused"
    with pytest.raises(ToolError):
        ex["reading_control"]()                    # action is required
    st = ex["reading_status"]()
    assert st["state"] == "idle" and "message" in st


def test_registered_ungated_when_enabled():
    calls = []

    def provider(sense=None):
        calls.append(sense)
        return reading_tools(), {"read_aloud": lambda **k: {}}

    client_tools.register_extra(provider, always=True)
    try:
        tools = client_tools.desktop_tools(sense=None)   # awareness OFF
        names = {t["name"] for t in tools}
        assert {"read_aloud", "reading_control", "reading_status"} <= names
        assert calls == [None]                     # gate never consulted
    finally:
        client_tools.unregister_extra(provider)
    names = {t["name"] for t in client_tools.desktop_tools(sense=None)}
    assert "read_aloud" not in names


# ── source resolution rules ──────────────────────────────────
@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "Documents").mkdir()
    return tmp_path


def test_path_source_respects_file_safety(home):
    ok = home / "Documents" / "book.txt"
    ok.write_text("Chapter One\n\nWords.\n")
    prep = sources.resolve(hub=None, source="path", path=str(ok))
    assert prep.format == "txt" and prep.source["kind"] == "file"
    ssh = home / ".ssh"
    ssh.mkdir()
    (ssh / "id_rsa").write_text("secret\n")
    with pytest.raises(ToolError):
        sources.resolve(hub=None, source="path", path="~/.ssh/id_rsa")
    with pytest.raises(ToolError):
        sources.resolve(hub=None, source="path", path="/etc/passwd")
    with pytest.raises(ToolError):
        sources.resolve(hub=None, source="path")   # no path given


def test_auto_ambiguity_lists_candidates(home):
    for p in ("Documents/trip.txt", "Documents/old/trip.txt"):
        f = home / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("Chapter One\n\nTravel words.\n")
    with pytest.raises(ToolError) as exc:
        sources.resolve(hub=None, query="trip")
    assert "which one" in str(exc.value)
    # unique name resolves
    (home / "Documents" / "old" / "trip.txt").unlink()
    prep = sources.resolve(hub=None, query="trip")
    assert prep.path.name == "trip.txt"
    with pytest.raises(ToolError):
        sources.resolve(hub=None, query="nothere")
    with pytest.raises(ToolError):
        sources.resolve(hub=None)                  # nothing to go on


def test_auto_prefers_bookmark_by_title(home):
    f = home / "Documents" / "dune.txt"
    f.write_text("Chapter One\n\nWords.\n")

    class Hub:
        def reading_list(self):
            return {"bookmarks": [{"doc_key": "B1", "title": "Dune",
                                   "format": "txt",
                                   "source": {"kind": "file",
                                              "path": str(f)}}]}

        def reading_get(self, key):
            return self.reading_list()["bookmarks"][0]
    prep = sources.resolve(hub=Hub(), query="read me dune")
    assert prep.path == f


def test_file_source_hint_resolves_name_or_path(home):
    # review R1 finding 4: the hub sends source='file' only with a path- or
    # filename-like object; it must skip bookmark/obsidian/Kate guessing
    f = home / "Documents" / "trip.txt"
    f.write_text("Chapter One\n\nTrip words.\n")
    prep = sources.resolve(hub=None, source="file", query="trip")
    assert prep.path == f and prep.source["kind"] == "file"
    prep2 = sources.resolve(hub=None, source="file", path=str(f))
    assert prep2.path == f
    with pytest.raises(ToolError):
        sources.resolve(hub=None, source="file")   # nothing to go on


def test_upload_id_and_file_type_are_validated(home):
    # review R1 finding 5: a crafted upload id/filename must not steer the
    # destination path outside the reading cache
    class Hub:
        def upload_stream(self, uid, dest):
            Path(dest).write_text("Chapter One\n\nWords.\n")

    prep = sources._from_upload("upl-1_x", "alice.txt", Hub())
    assert prep.path == sources.cache_dir() / "upl-1_x.txt"
    assert prep.format == "txt"
    for bad in ("../evil", "a" * 65, "", "..", "up/1", "upl 1",
                "upl;rm -rf"):
        with pytest.raises(ToolError, match="upload id"):
            sources._from_upload(bad, "a.txt", Hub())
    for bad in ("a.exe", "notes", "a.txt/../../evil", "evil.sh", "a.txtx"):
        with pytest.raises(ToolError, match="document type"):
            sources._from_upload("upl-1_x", bad, Hub())
    # an unknown-but-real suffix keeps its format (no more .bin fallback)
    assert sources._from_upload("upl-2", "book.md", Hub()).format == "md"


# ── config section ───────────────────────────────────────────
def test_config_accepts_yaml_bools_and_strings():
    on = load_config({"reading": {"enabled": True, "speed": "1.3",
                                  "prefetch": "2", "listen_gap_ms": "0"}})
    assert on["enabled"] is True and on["speed"] == 1.3
    assert on["prefetch"] == 2 and on["listen_gap_ms"] == 0
    off = load_config({"reading": {"enabled": "off"}})
    assert off["enabled"] is False
    bare = load_config({"reading": {"enabled": False}})   # YAML bare off
    assert bare["enabled"] is False
    junk = load_config({"reading": {"speed": "fast", "prefetch": 99,
                                    "doc_converter": "nano"}})
    assert junk["speed"] == 1.0 and junk["prefetch"] == 2   # clamped
    assert junk["doc_converter"] in ("auto", "antiword", "catdoc",
                                     "soffice", "off")
    assert load_config({})["enabled"] is True      # contract default


def test_shipped_config_section_parses():
    import yaml
    raw = yaml.safe_load((ROOT / "character_config.yaml").read_text())
    cfg = load_config(raw)
    assert cfg["enabled"] is True
    assert cfg["max_chunk_chars"] == 900 and cfg["save_every_chunks"] == 3
    keys = raw["desktop"]["shortcuts"]
    for k in ("read_toggle", "read_stop", "read_next", "read_back",
              "read_next_chapter", "read_prev_chapter"):
        assert k in keys and not keys[k].startswith("Super")


# ── riko-ctl read ────────────────────────────────────────────
def _run_ctl(args, url):
    env = dict(os_environ_with_url(url))
    return subprocess.run([sys.executable, str(ROOT / "bin" / "riko-ctl"),
                           *args], capture_output=True, text=True,
                          timeout=20, env=env)


def os_environ_with_url(url):
    import os
    env = dict(os.environ)
    env["RIKO_URL"] = url
    return env


def test_ctl_read_posts_control_command():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(
                int(self.headers.get("content-length", 0))) or b"{}")
            seen.append((self.path, body))
            raw = json.dumps({"ok": True, "state": "paused",
                              "message": "Pausing the book here."}).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        r = _run_ctl(["read", "pause"], url)
        assert r.returncode == 0, r.stderr
        assert seen[-1] == ("/control/read", {"action": "pause"})
        for sub, action in (("next", "next"), ("next-chapter",
                                               "next-chapter"),
                            ("status", "status")):
            _run_ctl(["read", sub], url)
            assert seen[-1][1] == {"action": action}
        r = _run_ctl(["read", "wiggle"], url)
        assert r.returncode != 0 and "pause|resume|stop" in (
            r.stderr + r.stdout)
    finally:
        srv.shutdown()
