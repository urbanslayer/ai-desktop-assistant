"""Unit tests for the A7b training tools (tools/wakeword/): config generation
and the head-upload CLI, against a local fake hub — no network, no GPU.
"""
import hashlib
import importlib.util
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent / "tools" / "wakeword"


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


make_configs = load_tool("make_configs")
upload_heads = load_tool("upload_heads")

PERSONAS = [
    {"id": "riko", "name": "Furina"},
    {"id": "asuka", "name": "Asuka"},
    {"id": "nicole", "name": "Mochi"},
    {"id": "jahoda", "name": "Jahoda"},
]

ONNX_BYTES = b"\x08\x07\x12\x05data" + b"trained-head-payload-bytes"


# ── config generation ──────────────────────────────────────────────────────

def test_build_config_basic_fields():
    cfg = make_configs.build_config(PERSONAS[0], PERSONAS, "/srv/ww")
    assert cfg["target_phrase"] == ["hey furina"]
    assert cfg["model_name"] == "hey_furina"
    assert cfg["output_dir"] == "/srv/ww/models/riko"
    assert cfg["feature_data_files"]["ACAV100M_sample"] == \
        "/srv/ww/data/openwakeword_features_ACAV100M_2000_hrs_16bit.npy"
    assert cfg["false_positive_validation_data_path"] == \
        "/srv/ww/data/validation_set_features.npy"
    # the openWakeWord recipe keys the notebook's config uses
    for key in ("n_samples", "n_samples_val", "tts_batch_size", "rir_paths",
                "background_paths", "batch_n_per_class", "steps",
                "max_negative_weight", "target_false_positives_per_hour",
                "augmentation_rounds", "piper_sample_generator_path"):
        assert key in cfg, key
    assert cfg["n_samples"] >= 1000 and cfg["steps"] >= 10000


def test_adversarial_phrases_exclude_own_phrase():
    for p in PERSONAS:
        cfg = make_configs.build_config(p, PERSONAS, "/srv/ww")
        adv = cfg["custom_negative_phrases"]
        own = cfg["target_phrase"][0]
        assert own not in adv
    # Mochi: the near-names the A7 spec calls out must be there
    mochi = make_configs.build_config(PERSONAS[2], PERSONAS, "/srv/ww")
    adv = set(mochi["custom_negative_phrases"])
    assert {"hey jahoda", "hey furina", "hey asuka", "mochi",
            "hey johanna", "hey jada", "hey furniture", "hey mocha"} <= adv
    # Jahoda: 'jahoda' without hey + the same near-names
    j = make_configs.build_config(PERSONAS[3], PERSONAS, "/srv/ww")
    assert {"jahoda", "hey jada", "hey johanna"} <= set(
        j["custom_negative_phrases"])


def test_configs_carry_no_host_addresses():
    src = "".join((TOOLS / f).read_text() for f in
                  ("make_configs.py", "hub_tts.py", "upload_heads.py",
                   "score_heads.py"))
    assert "192.168" not in src
    assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", src)
    for f in ("make_configs.py", "hub_tts.py", "upload_heads.py", "run_all.sh",
              "setup_env.sh", "score_heads.py"):
        assert (TOOLS / f).exists(), f


def test_pins_are_pinned():
    assert make_configs.OWW_TAG == "v0.6.0"
    assert re.fullmatch(r"[0-9a-f]{40}", make_configs.PIPER_COMMIT)
    assert "libritts" in make_configs.PIPER_MODEL_FILE  # multi-speaker recipe


def test_main_writes_yaml(tmp_path):
    src = tmp_path / "personas.json"
    src.write_text(json.dumps(PERSONAS))
    out = tmp_path / "cfgs"
    rc = make_configs.main(["--personas-file", str(src), "--work-root", "/ww",
                            "--out-dir", str(out)])
    assert rc == 0
    import yaml
    cfg = yaml.safe_load((out / "jahoda.yaml").read_text())
    assert cfg["target_phrase"] == ["hey jahoda"]
    assert "hey mocha" in cfg["custom_negative_phrases"]


# ── upload CLI against a fake hub ──────────────────────────────────────────

class FakeHub(BaseHTTPRequestHandler):
    key = "kitten"
    stored = {}
    code = 200

    def _auth_ok(self):
        return self.headers.get("Authorization") == "Bearer " + self.key

    def do_PUT(self):
        if not self._auth_ok():
            return self._json(401, {"detail": "invalid api key"},
                              allow_put=True)
        n = int(self.headers["Content-Length"])
        body = self.rfile.read(n)
        m = re.search(r"filename=\"([^\"]+)\"", body[:2000].decode("latin1"))
        assert m, "no multipart filename in PUT body"
        ctype = self.headers["Content-Type"]
        assert ctype.startswith("multipart/form-data")
        # proper split on the boundary (A7b: a `threshold` field may follow
        # the file part)
        boundary = ("--" + ctype.split("boundary=")[1]).encode()
        data, threshold = None, None
        for part in body.split(boundary)[1:]:
            if part.startswith(b"--"):          # closing delimiter
                continue
            head, _, payload = part.partition(b"\r\n\r\n")
            payload = payload.removesuffix(b"\r\n")
            if b"filename=" in head:
                data = payload
            elif b'name="threshold"' in head:
                threshold = payload.decode()
        assert data is not None, "no file part in PUT body"
        pid = self.path.split("/")[3]
        if self.code != 200:
            return self._json(self.code, {"detail": "nope"}, allow_put=True)
        self.stored[pid] = data
        sha = hashlib.sha256(data).hexdigest()
        ww: dict[str, object] = {"phrase": "hey x", "version": sha[:12]}
        if threshold is not None:
            ww["threshold"] = float(threshold)
        self._json(200, {"id": pid, "wakeword": ww, "_sha": sha},
                   allow_put=True)

    def do_GET(self):
        if not self._auth_ok():
            return self._json(401, {"detail": "invalid api key"})
        pid = self.path.split("/")[3]
        if pid not in self.stored:
            return self._json(404, {"detail": "no wake word model"})
        data = self.stored[pid]
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("ETag", '"' + hashlib.sha256(data).hexdigest() + '"')
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj, allow_put=False):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):  # quiet
        pass


@pytest.fixture
def fake_hub():
    FakeHub.stored = {}
    FakeHub.code = 200
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeHub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_upload_head_roundtrip(fake_hub, tmp_path):
    head = tmp_path / "hey_jahoda.onnx"
    head.write_bytes(ONNX_BYTES)
    persona = upload_heads.upload_head(fake_hub, "kitten", "jahoda", head)
    assert persona["wakeword"]["version"] == \
        hashlib.sha256(ONNX_BYTES).hexdigest()[:12]
    assert FakeHub.stored["jahoda"] == ONNX_BYTES
    assert "threshold" not in persona["wakeword"]


def test_upload_head_with_threshold(fake_hub, tmp_path):
    # A7b: the threshold rides in the same multipart PUT and comes back in
    # the persona JSON; upload_head verifies the echo.
    head = tmp_path / "hey_nicole.onnx"
    head.write_bytes(ONNX_BYTES)
    persona = upload_heads.upload_head(fake_hub, "kitten", "nicole", head,
                                       threshold=0.425)
    assert persona["wakeword"]["threshold"] == 0.425
    assert FakeHub.stored["nicole"] == ONNX_BYTES


def test_upload_head_auth_failure(fake_hub, tmp_path):
    head = tmp_path / "h.onnx"
    head.write_bytes(ONNX_BYTES)
    with pytest.raises(RuntimeError):
        upload_heads.upload_head(fake_hub, "wrong-key", "jahoda", head)


def test_upload_head_rejects_version_mismatch(fake_hub, tmp_path, monkeypatch):
    head = tmp_path / "h.onnx"
    head.write_bytes(ONNX_BYTES)
    real = hashlib.sha256(ONNX_BYTES).hexdigest()[:12]

    class LyingHub(FakeHub):
        def _json(self, code, obj, allow_put=False):
            if isinstance(obj, dict) and "wakeword" in obj:
                obj = dict(obj, wakeword=dict(obj["wakeword"],
                                              version="dead" + real[4:]))
            return super()._json(code, obj, allow_put)

    FakeHub.__dict__  # swap handler class for a fresh server
    srv = ThreadingHTTPServer(("127.0.0.1", 0), LyingHub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with pytest.raises(RuntimeError):
            upload_heads.upload_head(
                f"http://127.0.0.1:{srv.server_address[1]}", "kitten",
                "jahoda", head)
    finally:
        srv.shutdown()


def test_upload_head_http_error(fake_hub, tmp_path):
    FakeHub.code = 404
    head = tmp_path / "h.onnx"
    head.write_bytes(ONNX_BYTES)
    with pytest.raises(RuntimeError):
        upload_heads.upload_head(fake_hub, "kitten", "nosuch", head)


def test_upload_cli_env_only(tmp_path, fake_hub, monkeypatch):
    monkeypatch.setenv("RIKO_HUB_URL", fake_hub)
    monkeypatch.setenv("RIKO_HUB_KEY", "kitten")
    d = tmp_path / "models" / "riko"
    d.mkdir(parents=True)
    (d / "hey_furina.onnx").write_bytes(ONNX_BYTES)
    rc = upload_heads.main(["--models-dir", str(tmp_path / "models"),
                            "riko=riko/hey_furina.onnx"])
    assert rc == 0
    assert FakeHub.stored["riko"] == ONNX_BYTES
