"""Wake word head routes (docs/ANDROID.md A7, docs/API.md 'Wake word').

GET  /api/personas/{id}/wakeword  — ONNX bytes, ETag = sha256, 304 on
If-None-Match, 404 when the persona has no head.
PUT  /api/personas/{id}/wakeword  — admin upload (multipart, bearer auth).
Persona JSON carries `wakeword: {phrase, version}` only when a head exists.
"""
import hashlib

import pytest

from hub.server import create_app
from fastapi.testclient import TestClient

# a minimal stand-in for an openWakeWord head: ONNX ModelProtos open with
# protobuf field 1 (ir_version) => first byte 0x08
ONNX_BYTES = b"\x08\x07\x12\x05data" + b"head-body-0123456789abcdef"
SHA = hashlib.sha256(ONNX_BYTES).hexdigest()


def make_client(tmp_path, api_key=None, default_auth=True):
    app = create_app(tmp_path / "hubdata", api_key=api_key)
    headers = ({"Authorization": "Bearer " + api_key}
               if (api_key and default_auth) else {})
    return TestClient(app, headers=headers)


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path)


def add_persona(client, name="Jahoda"):
    r = client.post("/api/personas", json={"name": name, "system_prompt": "hi"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload(client, pid, data=ONNX_BYTES, filename="head.onnx"):
    return client.put(f"/api/personas/{pid}/wakeword",
                      files={"file": (filename, data, "application/octet-stream")})


def test_get_404_without_head(client):
    pid = add_persona(client)
    r = client.get(f"/api/personas/{pid}/wakeword")
    assert r.status_code == 404


def test_get_404_unknown_persona(client):
    assert client.get("/api/personas/nosuch/wakeword").status_code == 404


def test_persona_json_field_absent_then_present(client):
    pid = add_persona(client, name="Furina")
    body = client.get("/api/personas").json()
    me = next(p for p in body if p["id"] == pid)
    assert "wakeword" not in me

    r = upload(client, pid)
    assert r.status_code == 200, r.text
    assert r.json()["wakeword"] == {"phrase": "hey furina",
                                    "version": SHA[:12]}


def test_get_returns_bytes_strong_etag(client):
    pid = add_persona(client)
    assert upload(client, pid).status_code == 200
    r = client.get(f"/api/personas/{pid}/wakeword")
    assert r.status_code == 200
    assert r.content == ONNX_BYTES
    assert r.headers["content-type"] == "application/octet-stream"
    # strong ETag = sha256 of the served bytes
    assert r.headers["etag"] == f'"{SHA}"'


def test_if_none_match_304(client):
    pid = add_persona(client)
    assert upload(client, pid).status_code == 200
    r = client.get(f"/api/personas/{pid}/wakeword",
                   headers={"If-None-Match": f'"{SHA}"'})
    assert r.status_code == 304
    assert r.content == b""
    # a stale etag still gets the bytes
    r = client.get(f"/api/personas/{pid}/wakeword",
                   headers={"If-None-Match": '"deadbeef"'})
    assert r.status_code == 200


def test_reupload_changes_version(client):
    pid = add_persona(client)
    assert upload(client, pid).status_code == 200
    other = b"\x08\x08\x12\x05data" + b"head-body-9876543210fedcba"
    assert upload(client, pid, data=other).status_code == 200
    r = client.get(f"/api/personas/{pid}/wakeword")
    assert r.content == other
    assert r.headers["etag"] == f'"{hashlib.sha256(other).hexdigest()}"'
    me = next(x for x in client.get("/api/personas").json() if x["id"] == pid)
    assert me["wakeword"]["version"] == hashlib.sha256(other).hexdigest()[:12]


def test_upload_rejects_non_onnx(client):
    pid = add_persona(client)
    assert upload(client, pid, data=b"glTF" + b"x" * 32).status_code == 400
    assert upload(client, pid, data=b"\x08tiny").status_code == 400
    assert client.get(f"/api/personas/{pid}/wakeword").status_code == 404


def test_upload_rejects_oversize(client):
    pid = add_persona(client)
    import hub.server as srv
    big = b"\x08" + b"z" * srv.MAX_WAKWORD_BYTES
    assert upload(client, pid, data=big).status_code == 400


def test_upload_requires_auth(tmp_path):
    client = make_client(tmp_path, api_key="sekret")
    pid = add_persona(client)
    noauth = make_client(tmp_path, api_key="sekret", default_auth=False)
    r = noauth.put(f"/api/personas/{pid}/wakeword",
                   files={"file": ("h.onnx", ONNX_BYTES, "application/octet-stream")})
    assert r.status_code == 401
    assert upload(client, pid).status_code == 200
    assert noauth.get(f"/api/personas/{pid}/wakeword").status_code == 401


def test_delete_persona_removes_head(client, tmp_path):
    client.post("/api/personas", json={"name": "Asuka", "system_prompt": "hi"})
    pid = add_persona(client, name="Mochi")
    assert upload(client, pid).status_code == 200
    head = tmp_path / "hubdata" / "wakewords" / f"{pid}.onnx"
    assert head.exists()
    assert client.delete(f"/api/personas/{pid}").status_code == 204
    assert not head.exists()


def test_phrase_follows_display_name(client):
    # 'hey <display name>' — lowercased display name, whitespace normalised
    pid = add_persona(client, name="Grandma Lu")
    assert upload(client, pid).status_code == 200
    me = next(x for x in client.get("/api/personas").json() if x["id"] == pid)
    assert me["wakeword"]["phrase"] == "hey grandma lu"


# ── A7b: wakeword.threshold travels with the head (docs/API.md) ────────

def upload_thr(client, pid, threshold, data=ONNX_BYTES):
    return client.put(
        f"/api/personas/{pid}/wakeword",
        files={"file": ("head.onnx", data, "application/octet-stream")},
        data={"threshold": str(threshold)},
    )


def test_upload_with_threshold_ships_in_persona_json(client):
    pid = add_persona(client, name="Furina")
    r = upload_thr(client, pid, 0.425)
    assert r.status_code == 200, r.text
    assert r.json()["wakeword"] == {"phrase": "hey furina",
                                    "version": SHA[:12],
                                    "threshold": 0.425}
    me = next(x for x in client.get("/api/personas").json() if x["id"] == pid)
    assert me["wakeword"]["threshold"] == 0.425


def test_upload_without_threshold_has_no_threshold_field(client):
    pid = add_persona(client)
    assert upload(client, pid).status_code == 200
    me = next(x for x in client.get("/api/personas").json() if x["id"] == pid)
    assert "threshold" not in me["wakeword"]


def test_reupload_without_threshold_drops_it(client):
    pid = add_persona(client)
    assert upload_thr(client, pid, 0.6).status_code == 200
    assert upload(client, pid).status_code == 200
    me = next(x for x in client.get("/api/personas").json() if x["id"] == pid)
    assert "threshold" not in me["wakeword"]


@pytest.mark.parametrize("bad", ["0", "1", "1.5", "-0.1", "banana"])
def test_threshold_out_of_range_rejected(client, bad):
    pid = add_persona(client)
    r = upload_thr(client, pid, bad)
    assert r.status_code == 400
    assert client.get(f"/api/personas/{pid}/wakeword").status_code == 404


def test_delete_persona_removes_threshold_sidecar(client, tmp_path):
    pid = add_persona(client)
    assert upload_thr(client, pid, 0.55).status_code == 200
    sidecar = tmp_path / "hubdata" / "wakewords" / f"{pid}.threshold"
    assert sidecar.exists()
    assert client.delete(f"/api/personas/{pid}").status_code == 204
    assert not sidecar.exists()
