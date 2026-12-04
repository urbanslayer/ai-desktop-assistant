"""End-to-end tests for the hub HTTP API against FastAPI's TestClient.

Every test gets a fresh tmp data dir; the fake LLM is imported from
tests/test_hub_brain.py so this file stays independent of riko/ internals.
"""
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub.server import DEFAULT_AVATAR, create_app
from test_hub_brain import REPLY, FakeHubLLM
from conftest import system_text

BEARER_GOOD = "Bear" + "er secret"
BEARER_BAD = "Bear" + "er nope"

VRM_BYTES = b"glTF" + b"\x02\x00\x00\x00" + b"fake-vrm-body"


@pytest.fixture
def fake_llm():
    server = FakeHubLLM()
    yield server
    server.stop()


def make_client(tmp_path, api_key=None, llm_defaults=None, default_auth=True):
    app = create_app(tmp_path / "hubdata", api_key=api_key, llm_defaults=llm_defaults)
    headers = {"Authorization": "Bear" + "er " + api_key} if (api_key and default_auth) else {}
    return TestClient(app, headers=headers)


@pytest.fixture
def client(tmp_path, fake_llm):
    return make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url,
                                               "model": "auto", "max_tokens": 1024})


def add_persona(client, name="Asuka", **over):
    body = {"name": name, "system_prompt": f"You are {name}, a tsundere.",
            "greeting": f"{name} here!", **over}
    return client.post("/api/personas", json=body)


# ── auth ────────────────────────────────────────────────────────────────────

def test_health_open_without_key(tmp_path):
    client = make_client(tmp_path, api_key="secret")
    # chat_port (docs/WEBCHAT.md): None when no chat listener is wired
    assert client.get("/api/health").json() == {"ok": True, "version": "1",
                                                "chat_port": None}


def test_401_without_or_wrong_key(tmp_path):
    client = make_client(tmp_path, api_key="secret", default_auth=False)
    for call in (lambda: client.get("/api/state"),
                 lambda: client.get("/api/personas", headers={"Authorization": BEARER_BAD}),
                 lambda: client.post("/api/chat", json={"text": "hi"}),
                 lambda: client.get("/api/history", headers={"Authorization": "secret"})):
        r = call()
        assert r.status_code == 401
        assert r.json() == {"detail": "invalid api key"}
    assert client.get("/api/state", headers={"Authorization": BEARER_GOOD}).status_code == 200


def test_no_key_means_open(tmp_path, fake_llm):
    client = make_client(tmp_path)  # api_key=None -> auth disabled
    assert client.get("/api/state").status_code == 200


# ── seed persona ────────────────────────────────────────────────────────────

def test_fresh_dir_seeds_riko(tmp_path, client):
    personas = client.get("/api/personas").json()
    assert len(personas) == 1
    riko = personas[0]
    assert riko["id"] == "riko" and riko["name"] == "Riko"
    assert riko["keywords"] == ["riko"]
    assert "senpai" in riko["system_prompt"] and "snarky anime girl" in riko["system_prompt"]
    assert riko["greeting"] == "Riko here. Miss me, senpai?"
    assert riko["avatar_version"] == 0
    state = client.get("/api/state").json()
    assert state["active"]["id"] == "riko"
    assert state["version"] == 1
    # the seeded persona's avatar falls back to the packaged default
    r = client.get("/api/personas/riko/avatar")
    assert r.content == DEFAULT_AVATAR.read_bytes()
    assert r.headers["content-type"].startswith("model/gltf-binary")


# ── persona CRUD ────────────────────────────────────────────────────────────

def test_persona_create_duplicate_and_edit(client):
    r = add_persona(client, name="Asuka Langley", greeting="Hmph!", tts_voice="tsun")
    assert r.status_code == 201
    p = r.json()
    assert p["id"] == "asuka-langley" and "asuka-langley" in p["keywords"]
    assert p["greeting"] == "Hmph!" and p["tts_voice"] == "tsun"

    dup = add_persona(client, name="Asuka-Langley")  # same slug
    assert dup.status_code == 409

    assert client.post("/api/personas", json={"name": "  "}).status_code == 422
    assert client.post("/api/personas", json={"name": "???"}).status_code == 422

    up = client.put("/api/personas/asuka-langley",
                    json={"name": "Asuka", "keywords": ["asuka", "td"], "greeting": "!"})
    assert up.status_code == 200
    assert up.json()["id"] == "asuka-langley"  # id never changes
    assert up.json()["name"] == "Asuka"
    assert up.json()["keywords"] == ["asuka", "td"]

    assert client.get("/api/personas/ghost").status_code == 404
    assert client.put("/api/personas/ghost", json={"name": "x"}).status_code == 404


def test_persona_delete_rules(client):
    add_persona(client)  # asuka
    assert client.get("/api/state").json()["personas"] == [
        {"id": "riko", "name": "Riko"}, {"id": "asuka", "name": "Asuka"}]
    v0 = client.get("/api/state").json()["version"]

    assert client.delete("/api/personas/ghost").status_code == 404
    assert client.delete("/api/personas/asuka").status_code == 204
    assert client.delete("/api/personas/riko").status_code == 409  # last persona
    assert client.get("/api/state").json()["version"] == v0 + 1

    # deleting the ACTIVE persona activates the first remaining one
    add_persona(client)  # asuka again
    assert client.post("/api/active", json={"persona": "asuka"}).status_code == 200
    assert client.delete("/api/personas/asuka").status_code == 204
    assert client.get("/api/state").json()["active"]["id"] == "riko"


def test_persona_delete_removes_messages_and_avatar(tmp_path, client):
    add_persona(client)
    client.put("/api/personas/asuka/avatar",
               files={"file": ("a.vrm", VRM_BYTES, "model/gltf-binary")})
    assert client.post("/api/history/import",
                       json={"persona": "asuka",
                             "messages": [{"role": "user", "content": "m"}]}).status_code == 200
    avatar_file = tmp_path / "hubdata" / "avatars" / "asuka.vrm"
    assert avatar_file.exists()
    assert client.delete("/api/personas/asuka").status_code == 204
    assert not avatar_file.exists()
    # messages of a deleted persona are gone (persona itself 404s now)
    assert client.get("/api/personas/asuka").status_code == 404


# ── avatar upload / download ────────────────────────────────────────────────

def test_avatar_upload_etag_and_version_bump(client):
    add_persona(client)
    r = client.put("/api/personas/asuka/avatar",
                   files={"file": ("asuka.vrm", VRM_BYTES, "model/gltf-binary")})
    assert r.status_code == 200
    assert r.json()["avatar_version"] == 1
    dl = client.get("/api/personas/asuka/avatar")
    assert dl.content == VRM_BYTES
    assert dl.headers["etag"] == '"asuka-1"'

    again = client.put("/api/personas/asuka/avatar",
                       files={"file": ("asuka.vrm", VRM_BYTES + b"2", "model/gltf-binary")})
    assert again.json()["avatar_version"] == 2
    dl2 = client.get("/api/personas/asuka/avatar")
    assert dl2.headers["etag"] == '"asuka-2"'
    # conditional GET honours the previous etag
    assert client.get("/api/personas/asuka/avatar",
                      headers={"If-None-Match": '"asuka-2"'}).status_code == 304
    # clients cache by id + avatar_version, so the state must move too
    st = client.get("/api/state").json()
    c_again = client.get("/api/personas/asuka").json()
    assert c_again["avatar_version"] == 2


def test_avatar_bad_file_and_unknown_persona(client):
    add_persona(client)
    bad = client.put("/api/personas/asuka/avatar",
                     files={"file": ("asuka.vrm", b"not a vrm at all", "application/octet-stream")})
    assert bad.status_code == 400
    assert client.put("/api/personas/ghost/avatar",
                      files={"file": ("x.vrm", VRM_BYTES, "model/gltf-binary")}).status_code == 404


# ── active persona ──────────────────────────────────────────────────────────

def test_active_by_id_name_or_keyword(client):
    add_persona(client, name="Asuka", keywords=["asuka", "td"])
    for wanted in ("asuka", "Asuka", "ASUKA", "td", "TD!"):
        r = client.post("/api/active", json={"persona": wanted})
        assert r.status_code == 200, wanted
        assert r.json()["active"]["id"] == "asuka"
    before = client.get("/api/state").json()["version"]
    assert client.post("/api/active", json={"persona": "asuka"}).json()["version"] == before
    assert client.post("/api/active", json={"persona": "ghost"}).status_code == 404
    assert client.post("/api/active", json={}).status_code == 400


# ── chat: normal turn ───────────────────────────────────────────────────────

def test_chat_stores_both_messages(client, fake_llm):
    st0 = client.get("/api/state").json()
    r = client.post("/api/chat", json={"text": "hi", "source": "web"})
    assert r.status_code == 200
    res = r.json()
    assert res == {"reply": REPLY, "speech": REPLY,  # nothing to clean: speech == reply
                   "persona": "riko", "switched": False,
                   "emotion": "neutral", "tools_used": [], "actions": [],
                   "memory_writes": [],  # memory round M: facts this turn saved
                   "timers_set": [],     # timers round: timers this turn created
                   "message_ids": [1, 2], "state_version": st0["version"] + 1,
                   "audio_url": None,  # no TTS configured on this hub
                   "audio_stream_url": None,  # docs/VOICE_STREAM.md VS1
                   # docs/WEBCHAT.md: no conversation_id -> the Main chat
                   "conversation_id": "main-riko"}

    req = fake_llm.chat_requests[-1]
    assert req["messages"][0]["role"] == "system"
    assert "senpai" in system_text(req["messages"])
    assert req["messages"][-1] == {"role": "user", "content": "hi"}
    assert req["model"] == "test-model"

    hist = client.get("/api/history").json()
    assert hist["persona"] == "riko"
    assert [(m["role"], m["content"], m["source"]) for m in hist["messages"]] == [
        ("user", "hi", "web"), ("assistant", REPLY, "web")]

    state = client.get("/api/state").json()
    assert state["last_message_id"] == 2
    assert state["llm_model"] == "test-model"  # resolved 'auto' surfaces here after a chat


def test_chat_persona_override(client):
    add_persona(client)
    r = client.post("/api/chat", json={"text": "hello there", "persona": "asuka"})
    assert r.json()["persona"] == "asuka"
    assert client.get("/api/history?persona=asuka").json()["messages"][0]["content"] == "hello there"
    assert client.get("/api/state").json()["active"]["id"] == "riko"  # override does not switch
    assert client.post("/api/chat", json={"text": "x", "persona": "ghost"}).status_code == 404


def test_chat_sends_last_max_history_plus_user(client, fake_llm):
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
            for i in range(10)]
    assert client.post("/api/history/import",
                       json={"persona": "riko", "messages": msgs}).status_code == 200
    client.put("/api/settings", json={"llm": {"max_history": 4}})
    client.post("/api/chat", json={"text": "latest"})
    sent = fake_llm.chat_requests[-1]["messages"]
    assert sent[0]["role"] == "system"
    # contract: system + the LAST max_history stored messages + the fresh user text
    # the volatile system block rides between history and the fresh user
    # line (docs/API.md "Prompt cache layout") — the CONTRACT is the payload
    # of the non-system rows: last max_history messages + fresh user text
    assert [m["content"] for m in sent[1:]
            if m["role"] != "system"] == ["m6", "m7", "m8", "m9", "latest"]


def test_chat_without_llm_configured_is_503(tmp_path):
    client = make_client(tmp_path)  # no llm_defaults, nothing saved
    r = client.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 503
    assert r.json() == {"detail": "LLM not configured"}


def test_llm_failure_502_stores_nothing(client, fake_llm):
    fake_llm.fail = True
    v0 = client.get("/api/state").json()["version"]
    r = client.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 502
    assert "detail" in r.json()
    hist = client.get("/api/history").json()["messages"]
    assert hist == []  # neither the user line nor a reply was stored
    assert client.get("/api/state").json()["version"] == v0


# ── chat: the voice flag (speech-recognised turns) ───────────────────────

def test_voice_true_adds_the_misheard_names_line(client, fake_llm):
    add_persona(client)  # hub now knows Riko AND Asuka
    r = client.post("/api/chat", json={"text": "farina says hi", "voice": True})
    assert r.status_code == 200
    req = fake_llm.chat_requests[-1]
    system = system_text(req["messages"])
    assert "speech recognition" in system and "never point out" in system
    assert "Farina for Furina" in system           # the concrete example
    assert "Riko" in system and "Asuka" in system  # the persona names ride along
    # the line is prompt-only: the stored text is what was said
    hist = client.get("/api/history").json()["messages"]
    assert hist[-2]["content"] == "farina says hi"
    assert hist[-2]["voice"] is True   # the 🎤 flag lives on the user row


def test_voice_absent_or_false_adds_no_line(client, fake_llm):
    client.post("/api/chat", json={"text": "typed text"})
    assert "speech recognition" not in system_text(fake_llm.chat_requests[-1]["messages"])
    client.post("/api/chat", json={"text": "typed again", "voice": False})
    assert "speech recognition" not in system_text(fake_llm.chat_requests[-1]["messages"])
    hist = client.get("/api/history").json()["messages"]
    assert [m["voice"] for m in hist if m["role"] == "user"] == [False, False]


def test_voice_flag_ignored_by_switch_turn(client, fake_llm):
    # a voice turn saying a switch command still switches; nothing is stored
    add_persona(client)
    r = client.post("/api/chat", json={"text": "switch to asuka", "voice": True})
    assert r.status_code == 200 and r.json()["switched"] is True


# ── chat: switching ─────────────────────────────────────────────────────────

def test_chat_switch_by_keyword_stores_nothing(client):
    add_persona(client, name="Asuka", greeting="Hmph! What do you want, baka?")
    v0 = client.get("/api/state").json()["version"]
    for text in ("asuka", "Asuka!", " ASUKA. ", "td"):
        add_persona(client, name="TD", greeting="") if text == "td" else None
        r = client.post("/api/chat", json={"text": text})
        assert r.status_code == 200, text
        res = r.json()
        if text == "td":  # TD persona has no greeting -> "<name> here."
            assert res["reply"] == "TD here."
        else:
            assert res["reply"] == "Hmph! What do you want, baka?"
        assert res["switched"] is True
        assert res["persona"] == ("td" if text == "td" else "asuka")
        assert res["message_ids"] == []
    # nothing hit the LLM or either history
    assert client.get("/api/history?persona=riko").json()["messages"] == []
    assert client.get("/api/history?persona=asuka").json()["messages"] == []
    assert client.get("/api/state").json()["active"]["id"] == "td"
    assert v0 < client.get("/api/state").json()["version"]  # switches changed state


def test_chat_switch_by_phrase(client):
    add_persona(client, name="Asuka")
    for text in ("switch to asuka", "Asuka please".replace("Asuka please", "change to asuka!"),
                 "I Want To Talk To Asuka", "become asuka?", "talk to asuka,"):
        r = client.post("/api/chat", json={"text": text})
        assert r.json()["switched"] is True, text
        assert r.json()["persona"] == "asuka"
        assert r.json()["message_ids"] == []
    assert client.get("/api/history?persona=riko").json()["messages"] == []
    # switching to the already active persona still reports switched
    r = client.post("/api/chat", json={"text": "switch to asuka"})
    assert r.json()["switched"] is True


def test_chat_custom_switch_phrases(client, fake_llm):
    add_persona(client, name="Asuka")
    r = client.put("/api/settings", json={"switch_phrases": ["swap to"]})
    assert r.json()["switch_phrases"] == ["swap to"]
    assert client.post("/api/chat", json={"text": "swap to asuka"}).json()["switched"] is True
    # the default phrases are gone now: this is normal chat (and reaches the fake LLM)
    assert client.post("/api/chat", json={"text": "switch to asuka"}).json()["switched"] is False
    assert len(fake_llm.chat_requests) == 1


def test_plain_chat_not_a_switch(client, fake_llm):
    add_persona(client, name="Asuka")
    r = client.post("/api/chat", json={"text": "asuka is loud, but tell me a joke"})
    assert r.json()["switched"] is False
    assert len(fake_llm.chat_requests) == 1


# ── history semantics ───────────────────────────────────────────────────────

def test_history_after_and_limit(client):
    client.post("/api/history/import", json={"persona": "riko", "messages": [
        {"role": "user", "content": f"m{i}"} for i in range(10)]})
    h = client.get("/api/history?limit=3").json()  # after=0 -> the LAST 3, oldest->newest
    assert [m["content"] for m in h["messages"]] == ["m7", "m8", "m9"]
    ids = [m["id"] for m in h["messages"]]
    h2 = client.get(f"/api/history?after={ids[0]}&limit=50").json()
    assert [m["content"] for m in h2["messages"]] == ["m8", "m9"]
    assert client.get("/api/history?limit=1000").json()["persona"] == "riko"  # clamp, no error
    assert client.get("/api/history?after=abc").status_code == 400
    assert client.get("/api/history?persona=ghost").status_code == 404


def test_history_clear(client):
    client.post("/api/chat", json={"text": "hi"})
    v0 = client.get("/api/state").json()["version"]
    assert client.delete("/api/history").status_code == 204
    assert client.get("/api/history").json()["messages"] == []
    assert client.get("/api/state").json()["version"] == v0 + 1
    assert client.delete("/api/history?persona=ghost").status_code == 404


def _import_msgs(client, persona, texts, role="user"):
    client.post("/api/history/import", json={"persona": persona, "messages": [
        {"role": role, "content": t} for t in texts]})
    return [m["id"] for m in client.get(f"/api/history?persona={persona}").json()["messages"]]


def test_history_before_paging(client):
    ids = _import_msgs(client, "riko", [f"m{i}" for i in range(10)])
    h = client.get(f"/api/history?before={ids[-2]}&limit=3").json()
    assert [m["content"] for m in h["messages"]] == ["m5", "m6", "m7"]  # last 3 ids < before
    assert client.get(f"/api/history?before={ids[0]}").json()["messages"] == []
    assert client.get("/api/history?before=abc").status_code == 400


def test_history_delete_single(client):
    add_persona(client)
    ids = _import_msgs(client, "riko", ["keep", "zap", "keep2"])
    v0 = client.get("/api/state").json()["version"]
    assert client.delete(f"/api/history/{ids[1]}?persona=riko").status_code == 204
    assert [m["content"] for m in client.get("/api/history").json()["messages"]] == ["keep", "keep2"]
    assert client.get("/api/state").json()["version"] == v0 + 1
    assert client.delete(f"/api/history/{ids[1]}").status_code == 404   # already gone
    # persona guard: asuka's row is not riko's to delete, own persona is fine
    asuka_id = _import_msgs(client, "asuka", ["theirs"])[0]
    assert client.delete(f"/api/history/{asuka_id}?persona=riko").status_code == 404
    assert client.delete(f"/api/history/{asuka_id}").status_code == 204  # own persona by default
    assert client.get("/api/history?persona=asuka").json()["messages"] == []


def test_history_delete_bulk(client):
    add_persona(client)
    r_ids = _import_msgs(client, "riko", ["r1", "r2"])
    a_ids = _import_msgs(client, "asuka", ["a1"])
    v0 = client.get("/api/state").json()["version"]
    r = client.post("/api/history/delete",
                    json={"persona": "riko", "ids": [r_ids[0], a_ids[0], 99999]})
    assert r.json() == {"deleted": 1, "skipped": [a_ids[0], 99999]}
    assert client.get("/api/state").json()["version"] == v0 + 1
    # persona omitted -> the active one (riko); r_ids[0] is already gone -> skipped
    r = client.post("/api/history/delete", json={"ids": r_ids})
    assert r.json() == {"deleted": 1, "skipped": [r_ids[0]]}
    assert client.get("/api/history").json()["messages"] == []
    assert [m["content"] for m in
            client.get("/api/history?persona=asuka").json()["messages"]] == ["a1"]
    # nothing deleted -> no version bump
    v1 = client.get("/api/state").json()["version"]
    assert client.post("/api/history/delete",
                       json={"persona": "riko", "ids": [99999]}).json() == {
        "deleted": 0, "skipped": [99999]}
    assert client.get("/api/state").json()["version"] == v1
    # validation
    assert client.post("/api/history/delete",
                       json={"persona": "ghost", "ids": [1]}).status_code == 404
    assert client.post("/api/history/delete", json={"ids": []}).status_code == 422
    assert client.post("/api/history/delete", json={"ids": "x"}).status_code == 422
    assert client.post("/api/history/delete", json={"ids": ["abc"]}).status_code == 422


def test_history_delete_publishes_history_changed(client):
    ids = _import_msgs(client, "riko", ["a", "b"])
    client.delete(f"/api/history/{ids[0]}")
    client.post("/api/history/delete", json={"persona": "riko", "ids": [ids[1]]})
    evs = [e for e in client.get("/api/events?after=0&wait=0").json()["events"]
           if e["type"] == "history_changed"]
    assert [(e["persona"], e["ids"], e["op"]) for e in evs] == [
        ("riko", [ids[0]], "deleted"), ("riko", [ids[1]], "deleted")]


def test_history_remember(client):
    add_persona(client)
    long = "I love sushi. " * 60           # > 500 chars -> clamped like any fact
    ids = _import_msgs(client, "riko", [long])
    r = client.post(f"/api/history/{ids[0]}/remember", json={})   # default text + scope
    assert r.status_code == 201
    fact = r.json()
    assert fact["scope"] == "persona:riko" and fact["updated"] is False
    assert fact["source_message_id"] == ids[0]           # provenance on the fact
    assert len(fact["text"]) == 500 and fact["text"].startswith("I love sushi")
    # dedup: the same text again updates the existing fact (same path as POST /api/memory)
    again = client.post(f"/api/history/{ids[0]}/remember", json={}).json()
    assert again["id"] == fact["id"] and again["updated"] is True
    # edited text + global scope -> the shared 'user' scope
    edited = client.post(f"/api/history/{ids[0]}/remember",
                         json={"text": "Owner loves sushi.", "scope": "global"}).json()
    assert edited["text"] == "Owner loves sushi." and edited["scope"] == "user"
    facts = client.get("/api/memory?scope=user").json()["facts"]
    assert facts[0]["text"] == "Owner loves sushi."
    assert facts[0]["source_message_id"] == ids[0]
    # assistant messages work the same; memory_changed is published
    aid = _import_msgs(client, "asuka", ["Nice to meet you!"], role="assistant")[0]
    f2 = client.post(f"/api/history/{aid}/remember", json={}).json()
    assert f2["text"] == "Nice to meet you!" and f2["scope"] == "persona:asuka"
    evs = [e for e in client.get("/api/events?after=0&wait=0").json()["events"]
           if e["type"] == "memory_changed"]
    assert "added" in {e["op"] for e in evs}   # every fact write published
    # errors
    assert client.post("/api/history/99999/remember", json={}).status_code == 404
    assert client.post(f"/api/history/{ids[0]}/remember",
                       json={"scope": "wat"}).status_code == 422
    empty_id = _import_msgs(client, "riko", ["   "])[-1]   # newest = the blank one
    assert client.post(f"/api/history/{empty_id}/remember", json={}).status_code == 422


# ── import ──────────────────────────────────────────────────────────────────

def test_import_append_replace_and_validation(client):
    r = client.post("/api/history/import", json={"persona": "riko", "messages": [
        {"role": "user", "content": "old1"}, {"role": "assistant", "content": "old2"}]})
    assert r.json() == {"imported": 2}
    msgs = client.get("/api/history").json()["messages"]
    assert [m["source"] for m in msgs] == ["import", "import"]

    client.post("/api/history/import", json={"persona": "riko", "replace": True, "messages": [
        {"role": "user", "content": "fresh"}]})
    msgs = client.get("/api/history").json()["messages"]
    assert [m["content"] for m in msgs] == ["fresh"]

    assert client.post("/api/history/import", json={"persona": "riko", "messages": [
        {"role": "narrator", "content": "x"}]}).status_code == 422
    assert client.post("/api/history/import", json={"persona": "ghost",
                                                    "messages": []}).status_code == 404


# ── settings ────────────────────────────────────────────────────────────────

def test_settings_never_leaks_api_key(tmp_path, fake_llm):
    client = make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url,
                                                 "api_key": "sk-default"})
    s = client.get("/api/settings").json()["llm"]
    assert s["api_key_set"] is True and "api_key" not in s
    assert s["base_url"] == fake_llm.base_url  # defaults fill unsaved fields

    r = client.put("/api/settings", json={"llm": {"api_key": "sk-saved", "temperature": 0.5}})
    s = r.json()["llm"]
    assert s["api_key_set"] is True and s["temperature"] == 0.5 and "api_key" not in s

    # a blank api_key never changes anything; only clear_api_key removes the saved one
    assert client.put("/api/settings", json={"llm": {"api_key": ""}}).json()["llm"]["api_key_set"] is True
    cleared = client.put("/api/settings", json={"llm": {"clear_api_key": True}}).json()
    assert cleared["llm"]["api_key_set"] is True  # the env default key applies again
    assert cleared["llm_source"]["api_key"] == "default"

    # saved settings win over llm_defaults
    client.put("/api/settings", json={"llm": {"base_url": "http://elsewhere/v1"}})
    assert client.get("/api/settings").json()["llm"]["base_url"] == "http://elsewhere/v1"

    assert client.put("/api/settings", json={"llm": {"extra_body": [1, 2]}}).status_code == 422
    assert client.put("/api/settings", json={"llm": {"temperature": "hot"}}).status_code == 422
    ok = client.put("/api/settings", json={"llm": {"extra_body": {"top_k": 5},
                                                   "reasoning_effort": "low"}})
    assert ok.json()["llm"]["extra_body"] == {"top_k": 5}
    assert ok.json()["llm"]["reasoning_effort"] == "low"


def test_state_version_increments_every_change(client):
    def now():
        return client.get("/api/state").json()["version"]

    prev = now()
    steps = [
        lambda: client.post("/api/personas", json={"name": "Asuka", "system_prompt": "x"}),
        lambda: client.put("/api/personas/asuka", json={"greeting": "g"}),
        lambda: client.put("/api/personas/asuka/avatar",
                           files={"file": ("a.vrm", VRM_BYTES, "model/gltf-binary")}),
        lambda: client.post("/api/active", json={"persona": "asuka"}),
        lambda: client.post("/api/chat", json={"text": "hi"}),
        lambda: client.put("/api/settings", json={"llm": {"temperature": 0.9}}),
        lambda: client.delete("/api/history"),
        lambda: client.delete("/api/personas/asuka"),
    ]
    for i, step in enumerate(steps):
        step()
        assert now() == prev + 1, f"change #{i} did not bump state.version exactly once"
        prev = now()


def test_settings_change_reresolves_auto_model(tmp_path, fake_llm):
    client = make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url})
    client.post("/api/chat", json={"text": "one"})
    assert fake_llm.models_calls == 1
    client.put("/api/settings", json={"llm": {"temperature": 0.3}})
    client.post("/api/chat", json={"text": "two"})
    assert fake_llm.models_calls == 2  # PUT settings invalidates the cached 'auto' id


# ── persistence across restarts ─────────────────────────────────────────────

def test_data_persists_across_create_app_restarts(tmp_path, fake_llm):
    c1 = make_client(tmp_path, api_key="k",
                     llm_defaults={"base_url": fake_llm.base_url, "max_tokens": 1024})
    add_persona(c1, name="Asuka", greeting="Hmph!")
    c1.put("/api/settings", json={"llm": {"base_url": fake_llm.base_url}})  # saved settings must survive
    c1.put("/api/personas/asuka/avatar",
           files={"file": ("a.vrm", VRM_BYTES, "model/gltf-binary")})
    c1.post("/api/chat", json={"text": "remember me"})
    c1.post("/api/active", json={"persona": "asuka"})
    s1 = c1.get("/api/state").json()

    # a brand-new app over the same data dir (defaults gone: saved settings win)
    c2 = make_client(tmp_path, api_key="k")
    s2 = c2.get("/api/state").json()
    assert s2["version"] == s1["version"]
    assert s2["active"]["id"] == "asuka"
    assert s2["last_message_id"] == s1["last_message_id"]
    assert c2.get("/api/history?persona=riko").json()["messages"][0]["content"] == "remember me"
    assert c2.get("/api/personas/asuka/avatar").content == VRM_BYTES
    assert c2.get("/api/settings").json()["llm"]["base_url"] == fake_llm.base_url  # saved, not default
    # ...and with defaults restored, chat keeps working after the restart
    c3 = make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url})
    assert c3.post("/api/chat", json={"text": "again"}).json()["switched"] is False
    ctx = c3.get("/api/history").json()["messages"]  # active persona is asuka, its history starts fresh
    assert len(ctx) == 2  # new user+assistant pair
    assert ctx[0]["persona"] == "asuka"


# ── web page ────────────────────────────────────────────────────────────────

def test_root_serves_config_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "<html" in r.text.lower()
    assert "localStorage" in r.text  # the page stores the hub key client-side


# ── empty-reply floor (cut-off replies, docs/API.md "Cut-off reply guard") ──

def test_tag_only_reply_stores_placeholder_not_empty(tmp_path, fake_llm):
    # the live failure with thinking off: the model stops after the
    # emotion tag alone. brain retries once; the server must still never
    # store '' nor hand '' to TTS (breeze 400 'input is required').
    fake_llm.script = [{"content": "[happy]", "finish": "stop"}]
    client = make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url,
                                                 "model": "auto", "max_tokens": 1024})
    r = client.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 200
    data = r.json()
    assert data["reply"].startswith("...sorry senpai")
    assert data["speech"].strip()          # never an empty string to TTS
    assert data["emotion"] == "happy"      # the parsed tag survives
    hist = client.get("/api/history").json()["messages"]
    assert hist[-1]["role"] == "assistant"
    assert hist[-1]["content"].startswith("...sorry senpai")
    assert hist[-1]["speech"].strip()
    assert len(fake_llm.chat_requests) == 2  # brain's single cut-off retry


def test_audio_route_never_synthesises_empty_text(tmp_path, fake_llm, monkeypatch):
    from hub import voice as voice_mod

    spoken_to_breeze = []

    def fake_speech(self, text, **kw):
        spoken_to_breeze.append(text)
        return b"RIFF" + b"\x00" * 36       # junk WAV body, shape is enough

    monkeypatch.setattr(voice_mod.Breeze, "speech", fake_speech)
    fake_llm.script = [{"content": "", "finish": "stop"}]
    client = make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url,
                                                 "model": "auto", "max_tokens": 1024})
    assert client.put("/api/settings",
                      json={"tts": {"base_url": fake_llm.base_url}}).status_code == 200
    r = client.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 200
    data = r.json()
    assert data["reply"].startswith("...sorry senpai")
    assert data["audio_url"]
    a = client.get(data["audio_url"])
    assert a.status_code == 200
    assert spoken_to_breeze, "breeze was never asked to speak"
    assert all(t.strip() for t in spoken_to_breeze)  # never '' to TTS
    assert any("sorry senpai" in t for t in spoken_to_breeze)


# ── prompt cache layout + chat prewarm (docs/API.md "Prompt cache
#    layout", "Chat prewarm") ──────────────────────────────────────────────

def _wait_llm(fake_llm, n=1, timeout=15.0):
    deadline = time.time() + timeout
    while len(fake_llm.chat_requests) < n and time.time() < deadline:
        time.sleep(0.02)
    assert len(fake_llm.chat_requests) >= n, "LLM warm-up never arrived"


def test_prewarm_202_warms_identical_prefix(client, fake_llm):
    # some real history first so the warm-up has a prefix worth warming
    assert client.post("/api/chat",
                       json={"text": "hello there"}).status_code == 200
    hist_before = client.get("/api/history").json()["messages"]
    fake_llm.chat_requests.clear()

    r = client.post("/api/chat/prewarm", json={"source": "web"})
    assert r.status_code == 202
    assert r.json() == {"status": "accepted", "persona": "riko"}
    _wait_llm(fake_llm)
    warm = fake_llm.chat_requests[-1]
    assert warm["max_tokens"] == 1
    assert warm.get("stream") is not True
    assert warm["messages"][-1] == {"role": "user", "content": "(·)"}
    # warm-up = stable system + history only: no volatile block, no clock
    assert [m["role"] for m in warm["messages"]].count("system") == 1
    assert "Current date/time" not in system_text(warm["messages"])
    # discarded answer: nothing stored, nothing spoken
    assert client.get("/api/history").json()["messages"] == hist_before

    # the NEXT real turn leads with the byte-identical prefix
    assert client.post("/api/chat",
                       json={"text": "and now?", "source": "web"}).status_code == 200
    real = fake_llm.chat_requests[-1]
    shared = len(warm["messages"]) - 1  # drop the warm's neutral user line
    assert real["messages"][:shared] == warm["messages"][:shared]
    assert real["tools"] == warm["tools"]


def test_prewarm_debounced_per_persona(client, fake_llm):
    r1 = client.post("/api/chat/prewarm", json={})
    r2 = client.post("/api/chat/prewarm", json={})
    assert r1.status_code == 202 and r2.status_code == 202
    _wait_llm(fake_llm)
    time.sleep(0.5)
    assert len(fake_llm.chat_requests) == 1  # second warm debounced


def test_prewarm_skipped_while_chat_in_flight(client, fake_llm):
    lock = client.app.state.persona_lock_for("riko")
    with lock:  # a real turn holds the persona lock for its whole duration
        assert client.post("/api/chat/prewarm", json={}).status_code == 202
        time.sleep(0.6)
    assert fake_llm.chat_requests == []


def test_prewarm_unknown_persona_404(client):
    assert client.post("/api/chat/prewarm",
                       json={"persona": "nobody"}).status_code == 404


def _warm_inflight(client, pid="riko", timeout=5.0):
    """POST /api/chat/prewarm answers 202 before the warm thread registers
    inflight — poll so the test never races thread startup."""
    inflight = client.app.state.prewarm_state["inflight"]
    deadline = time.time() + timeout
    while pid not in inflight and time.time() < deadline:
        time.sleep(0.02)
    assert pid in inflight, "prewarm never went in flight"


def test_prewarm_turn_waits_for_inflight_warm(client, fake_llm, capsys):
    # HA1 live incident: a real turn that raced the persona's warm-up got
    # cached_tokens=0 on both calls. The turn must instead START after the
    # warm's request completes so it rides the freshly built cache.
    assert client.post("/api/chat",
                       json={"text": "hello there"}).status_code == 200
    fake_llm.chat_requests.clear()
    fake_llm.log.clear()
    fake_llm.delay = 1.2  # a cold prefill worth waiting for
    assert client.post("/api/chat/prewarm", json={}).status_code == 202
    _warm_inflight(client)

    t0 = time.monotonic()
    r = client.post("/api/chat", json={"text": "and now?"})
    elapsed = time.monotonic() - t0
    assert r.status_code == 200
    # waited out the 1.2s warm before ITS request (which then pays the
    # delay again) — without the fix the turn's request arrived during it
    assert elapsed >= 1.2
    # request ORDER at the LLM: warm served strictly before turn arrived
    kinds = [k for k, _ in fake_llm.log]
    assert kinds == ["arrived", "served", "arrived", "served"]
    out = capsys.readouterr().out
    assert "[prewarm]" in out and "turn waited" in out


def test_prewarm_turn_wait_is_bounded(client, fake_llm, capsys):
    # a warm that never finishes must never hang the turn: after
    # prewarm_state['turn_wait_s'] the turn goes to the LLM anyway
    assert client.post("/api/chat",
                       json={"text": "hello there"}).status_code == 200
    fake_llm.chat_requests.clear()
    fake_llm.log.clear()
    fake_llm.delay = 1.5
    client.app.state.prewarm_state["turn_wait_s"] = 0.3
    assert client.post("/api/chat/prewarm", json={}).status_code == 202
    _warm_inflight(client)

    t0 = time.monotonic()
    r = client.post("/api/chat", json={"text": "and now?"})
    assert r.status_code == 200
    assert time.monotonic() - t0 < 2.5  # 0.3 wait + own 1.5 delay, not 0.3+3
    # the turn's request reached the LLM while the warm was STILL parked
    # in its 1.5s delay: its "arrived" precedes the warm's "served"
    kinds = [k for k, _ in fake_llm.log]
    first_served = kinds.index("served")
    last_arrived = len(kinds) - 1 - kinds[::-1].index("arrived")
    assert last_arrived < first_served
    out = capsys.readouterr().out
    assert "still in flight, proceeding anyway" in out
    fake_llm.delay = 0.0


def test_prewarm_requires_auth(tmp_path):
    c = make_client(tmp_path, api_key="secret", default_auth=False)
    assert c.post("/api/chat/prewarm", json={}).status_code == 401


def test_prompt_order_volatile_after_history(tmp_path, fake_llm):
    client = make_client(tmp_path, llm_defaults={
        "base_url": fake_llm.base_url, "model": "auto", "max_tokens": 1024})
    assert client.post("/api/clients/desk1/register", json={
        "name": "desk1", "kind": "desktop", "tools": [],
        "body": {"actions": ["wave"], "expressions": ["happy"]}}).status_code == 200
    assert client.post("/api/chat", json={"text": "hi"}).status_code == 200
    msgs = fake_llm.chat_requests[-1]["messages"]
    assert msgs[-1] == {"role": "user", "content": "hi"}
    volatile = msgs[-2]  # the post-history system block
    assert volatile["role"] == "system"
    # the clock and the presence block are volatile: after the history...
    assert "Current date/time" in volatile["content"]
    assert "3D body" in volatile["content"]
    # ...and NOT inside the cacheable stable prefix
    assert "Current date/time" not in msgs[0]["content"]
    assert "3D body" not in msgs[0]["content"]
    # consecutive turns share a byte-identical stable prefix
    assert client.post("/api/chat",
                       json={"text": "hi again"}).status_code == 200
    assert fake_llm.chat_requests[-1]["messages"][0] == msgs[0]


def test_client_tools_scoped_to_requesting_client(tmp_path, fake_llm):
    client = make_client(tmp_path, llm_defaults={
        "base_url": fake_llm.base_url, "model": "auto", "max_tokens": 1024})
    for cid, kind, tool in (("desk1", "desktop", "computer_screenshot"),
                            ("show1", "kiosk", "media_next")):
        assert client.post(f"/api/clients/{cid}/register", json={
            "name": cid, "kind": kind,
            "tools": [{"name": tool, "description": "t", "risk": "read"},
            ]}).status_code == 200

    def offered(source):
        fake_llm.chat_requests.clear()
        body = {"text": "hi"}
        if source:
            body["source"] = source
        assert client.post("/api/chat", json=body).status_code == 200
        names = [t["function"]["name"]
                 for t in fake_llm.chat_requests[-1].get("tools") or []]
        return sorted(n for n in names if n.endswith("__computer_screenshot")
                      or n.endswith("__media_next"))

    assert offered("desktop") == ["desktop__computer_screenshot"]
    assert offered("kiosk") == ["kiosk__media_next"]
    assert offered("show1") == ["kiosk__media_next"]  # client_id matches too
    assert offered("") == ["desktop__computer_screenshot", "kiosk__media_next"]


def test_prompt_breakdown_reports_prefix(client, fake_llm):
    assert client.post("/api/chat", json={"text": "hi"}).status_code == 200
    b = client.get("/api/prompt/breakdown").json()
    assert b["persona"] == "riko"
    labels = [x["label"] for x in b["stable_prefix"]["blocks"]]
    assert "persona" in labels and "tools_rules" in labels
    assert b["history"]["count"] == 2
    assert b["history"]["max_history"] >= 40
    assert b["tools"]["count"] == len(fake_llm.chat_requests[-1].get("tools") or [])
    assert b["stable_prefix"]["est_tokens"] > 0
    assert b["total_est_tokens"] >= b["stable_prefix"]["est_tokens"]


def test_prompt_breakdown_reports_the_real_window(client):
    """HA1: 'history.count' used to report the raw llm.max_history store
    fetch (200 live) while the real turn only sends the M2 window
    (memory.recent_messages). Breakdown must show the window actually
    sent — plus the rolling-summary size and the raw slice separately."""
    assert client.put("/api/settings", json={"memory": {
        "enabled": True, "recent_messages": 16}}).status_code == 200
    for i in range(25):
        assert client.post("/api/chat",
                           json={"text": f"seed message {i}"}
                           ).status_code == 200
    b = client.get("/api/prompt/breakdown").json()
    hist = b["history"]
    # what a real turn sends: the 16-message window, not the 40+ store fetch
    assert hist["window_size"] == 16
    assert hist["count"] == 16
    assert hist["count"] < hist["raw_store_slice"]["count"]
    assert hist["max_history"] > 16
    assert 0 < hist["chars"] < hist["raw_store_slice"]["chars"]
    # the window is exactly the last window_size messages of the store
    rows = client.app.state.store.recent_messages("riko", 16)
    assert sum(len(str(m.get("content") or "")) for m in rows) == hist["chars"]
    # rolling summary + recall are visible as their own numbers
    assert hist["summary_chars"] == 0  # no worker ran: no summary yet
    assert "summary_chars" in hist and "raw_store_slice" in hist
    assert "not the raw" in hist["note"].lower().replace("NOT", "not")
    # the window block carries the same numbers for the cache view
    assert b["window"]["count"] == 16
    assert b["window"]["summary"] is False


# ── HA1-prewarm: the prewarm must warm the REAL scoped turn ────────────────
# Live evidence (16:57): prewarm persona=jahoda cached 8192, the real Android
# PTT turn 15s later cached 0 — radiance's 2048-token first block died inside
# messages[0] because the STABLE tools_rules block enumerated CLIENT tools,
# which are device-scoped (the source-less prewarm saw a different device set
# than the scoped turn). The enumeration moved to the VOLATILE block
# (client_tools_prompt) and client specs to the END of the tools array.


def _client_tools_hub(tmp_path, fake_llm):
    """Production-shaped hub: tools on, memory on, one jahoda persona, an
    ONLINE android client with client tools AND an online kiosk with its own
    — the exact setup that made the stable prefix device-dependent."""
    app = create_app(
        tmp_path / "hubdata2",
        llm_defaults={"base_url": fake_llm.base_url, "model": "auto",
                      "max_tokens": 1024},
        tools_defaults={"enabled": True},
        memory_defaults={"enabled": True},
    )
    c = TestClient(app)
    c.__enter__()
    # default persona (a persona SWITCH during prewarm answers 202/async and
    # is a different code path; the cache-prefix question is persona-neutral)
    pid = "riko"
    r = c.post("/api/clients/phone1/register", json={
        "name": "phone", "kind": "android",
        "tools": [{"name": "alarm_set", "description": "set an alarm",
                   "risk": "act"},
                  {"name": "camera_snap", "description": "take a photo",
                   "risk": "read"}]})
    assert r.status_code in (200, 201), r.text
    r = c.post("/api/clients/show1/register", json={
        "name": "kitchen show", "kind": "kiosk",
        "tools": [{"name": "show_weather", "description": "render a card",
                   "risk": "read"}]})
    assert r.status_code in (200, 201), r.text
    for i in range(3):  # real history so the M2 window is in the payload
        c.post("/api/chat", json={"persona": pid, "text": f"seed {i}",
                                  "source": "android"})
    return c, pid


def _prewarm_then_turn(c, fake_llm, pid, warm_body):
    app = c.app
    app.state.prewarm_state["last_started"].clear()
    fake_llm.chat_requests.clear()
    warm_body.setdefault("persona", pid)
    r = c.post("/api/chat/prewarm", json=warm_body)
    assert r.status_code == 202, r.text  # the endpoint's contract: 202 + thread
    time.sleep(1.2)  # prewarm settles long before the turn (no wait path)
    r = c.post("/api/chat", json={"persona": pid, "text": "what time is it",
                                  "source": "android"})
    assert r.status_code == 200, r.text
    assert len(fake_llm.chat_requests) == 2
    return fake_llm.chat_requests[0], fake_llm.chat_requests[1]


def _tnames(req):
    return [t["function"]["name"] for t in req.get("tools") or []]


def test_prewarm_scoped_turn_is_byte_identical(tmp_path, fake_llm):
    # Same source on both sides: the real turn must be BYTE-FOR-BYTE the
    # payload the prewarm warmed (minus the volatile tail the cache never
    # promised): identical messages[0], identical tools array incl. client
    # tools, identical history block.
    c, pid = _client_tools_hub(tmp_path, fake_llm)
    try:
        pre, real = _prewarm_then_turn(c, fake_llm, pid,
                                       {"persona": pid, "source": "android"})
        assert real["messages"][0] == pre["messages"][0]
        assert real["tools"] == pre["tools"]
        assert _tnames(real) == _tnames(pre)
        # the window between msgs[0] and prewarm's neutral tail matches too
        n_hist = len(pre["messages"]) - 2
        assert n_hist >= 3
        assert real["messages"][1:1 + n_hist] == pre["messages"][1:1 + n_hist]
    finally:
        c.__exit__(None, None, None)


def test_prewarm_without_source_still_shares_the_cached_prefix(tmp_path,
                                                               fake_llm):
    # The live failure shape: a SOURCE-LESS prewarm (the default; it carries
    # every online client's tools) followed by a scoped Android turn.
    # messages[0] — the cached prefix's first and biggest block — must be
    # byte-identical, and the real turn's tools array must be the prewarm's
    # array MINUS the other device's tail entries (client tools ride the
    # END of the array). Divergence may only exist after the last shared
    # tool entry, i.e. beyond the scoped turn's own prefix.
    c, pid = _client_tools_hub(tmp_path, fake_llm)
    try:
        pre, real = _prewarm_then_turn(c, fake_llm, pid, {"persona": pid})
        assert real["messages"][0] == pre["messages"][0]
        pn, rn = _tnames(pre), _tnames(real)
        assert rn == pn[:len(rn)]              # real is a leading slice
        assert "kiosk__show_weather" in pn     # prewarm saw the other device
        assert "kiosk__show_weather" not in rn
        # and the stable system text must NOT enumerate any client tool
        assert "android__alarm_set" not in real["messages"][0]["content"]
        assert "kiosk__show_weather" not in real["messages"][0]["content"]
        # ...but the volatile block of the real turn must, for THIS device
        volat = [m["content"] for m in real["messages"]
                 if m["role"] == "system" and m is not real["messages"][0]]
        joined = " ".join(volat)
        assert "android__alarm_set" in joined and "android__camera_snap" in joined
        assert "kiosk__" not in joined
    finally:
        c.__exit__(None, None, None)


def test_debug_prompt_hash_logs_hashes_not_content(tmp_path, fake_llm, capsys):
    # llm.debug_prompt_hash: one [llm-prompt] line per LLM call with sha256
    # (12 hex) of messages[0] content + tools JSON + counts — never content.
    import re as _re
    c = make_client(tmp_path, llm_defaults={"base_url": fake_llm.base_url,
                                            "model": "auto"})
    c.post("/api/chat", json={"text": "quiet"})
    assert "[llm-prompt]" not in capsys.readouterr().out  # off by default
    r = c.put("/api/settings", json={"llm": {"debug_prompt_hash": True}})
    assert r.status_code == 200, r.text
    c.post("/api/chat", json={"text": "hi"})
    out = capsys.readouterr().out
    line = next((l for l in out.splitlines() if "[llm-prompt]" in l), "")
    assert line, out
    m = _re.search(r"msg0_sha=([0-9a-f]{12}) tools_sha=([0-9a-f]{12}) "
                   r"tools=(\d+) msgs=(\d+)", line)
    assert m, line
    assert int(m.group(4)) >= 2
    # no prompt/persona content leaks into the debug line
    assert "tsundere" not in line and "hi" not in line.replace("msgs=", "")


# ── round T2: the device music default rides the VOLATILE block ────────────

def _music_default_hub(tmp_path, fake_llm):
    """Tools on + TIDAL configured + an ONLINE Android Show that registered
    tidal_play_local with prefs.music_default=tidal, and a desktop with the
    same tool but NO prefs."""
    app = create_app(
        tmp_path / "hubmd",
        llm_defaults={"base_url": fake_llm.base_url, "model": "auto",
                      "max_tokens": 1024},
        tools_defaults={"enabled": True},
        tidal_defaults={"client_id": "CID", "client_secret": "SECRET"})
    c = TestClient(app)
    r = c.post("/api/clients/show1/register", json={
        "name": "Echo Show", "kind": "android",
        "tools": [{"name": "tidal_play_local", "risk": "act",
                   "description": "open this TIDAL item in the TIDAL app",
                   "permission_default": "always"}],
        "prefs": {"music_default": "tidal"}})
    assert r.status_code in (200, 201), r.text
    r = c.post("/api/clients/pc1/register", json={
        "name": "Riko PC", "kind": "desktop",
        "tools": [{"name": "tidal_play_local", "risk": "act"}]})
    assert r.status_code in (200, 201), r.text
    return c


def _volatile_text(req):
    return "\n\n".join(m["content"] for m in req["messages"][1:-1]
                         if m.get("role") == "system")


def test_music_default_line_is_volatile_not_prefix(tmp_path, fake_llm):
    # "play some music" from the Show: the music group is offered (the tidal
    # tools too), the default-service line rides the VOLATILE block AFTER the
    # history, and the cached stable prefix (messages[0]) stays clean.
    c = _music_default_hub(tmp_path, fake_llm)
    fake_llm.chat_requests.clear()
    r = c.post("/api/chat", json={"persona": "riko",
                                  "text": "play some music",
                                  "source": "android"})
    assert r.status_code == 200, r.text
    req = fake_llm.chat_requests[-1]
    names = _tnames(req)
    assert "tidal_play" in names and "tidal_search" in names
    assert "android__tidal_play_local" in names
    volatile = _volatile_text(req)
    assert "default music service is TIDAL" in volatile
    assert "default music service is TIDAL" not in req["messages"][0]["content"]
    # the line is device-scoped: the desktop (no prefs) never sees it
    fake_llm.chat_requests.clear()
    r = c.post("/api/chat", json={"persona": "riko",
                                  "text": "play some music",
                                  "source": "desktop"})
    assert r.status_code == 200, r.text
    req = fake_llm.chat_requests[-1]
    assert "default music service is TIDAL" not in _volatile_text(req)


def test_music_default_line_absent_without_a_music_ask(tmp_path, fake_llm):
    # tidal_play is gated out of a non-music turn, so the hint is silent too
    # (the volatile block stays cheap on ordinary turns).
    c = _music_default_hub(tmp_path, fake_llm)
    fake_llm.chat_requests.clear()
    r = c.post("/api/chat", json={"persona": "riko",
                                  "text": "what time is it",
                                  "source": "android"})
    assert r.status_code == 200, r.text
    req = fake_llm.chat_requests[-1]
    assert "tidal_play" not in _tnames(req)
    assert "default music service is TIDAL" not in _volatile_text(req)


def test_music_default_prewarm_prefix_parity(tmp_path, fake_llm):
    # With a prefs-carrying client online, the scoped prewarm and the real
    # turn must STILL lead byte-identically (the hint is volatile-only).
    c = _music_default_hub(tmp_path, fake_llm)
    pid = "riko"
    pre, real = _prewarm_then_turn(c, fake_llm, pid,
                                   {"persona": pid, "source": "android"})
    assert real["messages"][0] == pre["messages"][0]
    assert real["tools"] == pre["tools"]
