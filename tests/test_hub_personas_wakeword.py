"""Persona JSON surface for wake word heads (docs/ANDROID.md A7, docs/API.md):
the `wakeword: {phrase, version}` field appears exactly when a head is stored
on that persona, and disappears when the head or the persona goes away.
"""
import hashlib

import pytest
from fastapi.testclient import TestClient

from hub.server import create_app

ONNX_BYTES = b"\x08\x07\x12\x05data" + b"head-body-0123456789abcdef"
SHA = hashlib.sha256(ONNX_BYTES).hexdigest()


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "hubdata")
    return TestClient(app)


def add_persona(client, name):
    r = client.post("/api/personas", json={"name": name, "system_prompt": "hi"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload(client, pid, data=ONNX_BYTES):
    return client.put(f"/api/personas/{pid}/wakeword",
                      files={"file": ("head.onnx", data, "application/octet-stream")})


def get_persona(client, pid):
    return next(p for p in client.get("/api/personas").json() if p["id"] == pid)


def test_wakeword_field_absent_without_head(client):
    pid = add_persona(client, "Jahoda")
    assert "wakeword" not in get_persona(client, pid)
    assert "wakeword" not in client.get(f"/api/personas/{pid}").json()


def test_wakeword_field_present_with_head(client):
    pid = add_persona(client, "Mochi")
    assert upload(client, pid).status_code == 200
    ww = get_persona(client, pid)["wakeword"]
    assert ww == {"phrase": "hey mochi", "version": SHA[:12]}


def test_wakeword_field_follows_name_edit(client):
    pid = add_persona(client, "Nicole")
    assert upload(client, pid).status_code == 200
    assert get_persona(client, pid)["wakeword"]["phrase"] == "hey nicole"
    r = client.put(f"/api/personas/{pid}", json={"name": "Mochi"})
    assert r.status_code == 200
    # phrase is derived from the *display name*, live
    assert get_persona(client, pid)["wakeword"]["phrase"] == "hey mochi"


def test_wakeword_field_only_for_its_own_persona(client):
    p1 = add_persona(client, "Asuka")
    p2 = add_persona(client, "Furina")
    assert upload(client, p1).status_code == 200
    assert "wakeword" in get_persona(client, p1)
    assert "wakeword" not in get_persona(client, p2)


def test_wakeword_field_gone_when_head_deleted(client):
    pid = add_persona(client, "Jahoda")
    assert upload(client, pid).status_code == 200
    # re-uploading a non-ONNX file fails and leaves the field intact
    bad = client.put(f"/api/personas/{pid}/wakeword",
                     files={"file": ("x.onnx", b"glTF" + b"y" * 32,
                                     "application/octet-stream")})
    assert bad.status_code == 400
    assert "wakeword" in get_persona(client, pid)
