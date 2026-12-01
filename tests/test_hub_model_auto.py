"""Round MA1 tests (docs/MODEL_AUTO.md): model 'auto' follows the model the
fleet already LOADED (radiance /v1/models `state`), and prewarm/background
work never cause a model switch.

Fakes: a fleet-style HTTP server whose /v1/models carries `state` +
`capabilities` (the live radiance payload shape; all example ids, no real
endpoints) and a plain OpenAI-style server without either. The fleet server
rejects `stream: true` so brain's documented non-streaming fallback runs —
chat turns therefore cost exactly one recorded completion each.
"""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from openai.types.model import Model

from hub import brain as brain_mod
from hub.brain import Brain, NoResidentModel
from hub.server import create_app
from test_hub_episodes import FakeBrain, add_msgs, make_worker, seed_store

REPLY = "All good, senpai."  # complete sentence: never the cut-off retry


def radiance_model(mid, state, chat=True):
    """One entry in the LIVE radiance /v1/models shape (example ids only)."""
    return {"id": mid, "object": "model", "created": 1796144983,
            "owned_by": "radiance", "max_model_len": 200000,
            "capabilities": {"chat": chat, "tools": True, "reasoning": True,
                             "embedding": not chat, "image": True},
            "state": state, "priority": 0, "pinned": False, "tp": 2,
            "cards": [0, 1]}


def plain_model(mid):
    """One entry from a plain OpenAI-compatible server (vLLM, llama.cpp...)."""
    return {"id": mid, "object": "model", "created": 0, "owned_by": "fake"}


class FleetLLM:
    """Fake fleet: configurable /v1/models payload + one canned completion.
    stream:true gets a 400 (like a completion-only server) so the recorded
    completions are the real, final requests."""

    def __init__(self, models):
        self.models = list(models)
        self.models_calls = 0
        self.completions = []  # JSON bodies of every non-streaming completion
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, payload, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/v1/models":
                    outer.models_calls += 1
                    return self._send({"object": "list",
                                       "data": list(outer.models)})
                self._send({"error": "not found"}, 404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path != "/v1/chat/completions":
                    return self._send({"error": "not found"}, 404)
                if body.get("stream"):
                    return self._send(
                        {"error": {"message": "streaming not supported"}}, 400)
                outer.completions.append(body)
                return self._send({
                    "id": "chatcmpl-fleet", "object": "chat.completion",
                    "created": 0, "model": body.get("model") or "",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant",
                                             "content": REPLY}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1,
                              "total_tokens": 11,
                              "prompt_tokens_details": {"cached_tokens": 0}},
                })

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def set_models(self, models):
        self.models = list(models)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def settings_for(fake, **over):
    s = {"base_url": fake.base_url, "api_key": "", "model": "auto",
         "temperature": 0.2, "max_tokens": 256}
    s.update(over)
    return s


def new_fleet(models):
    return FleetLLM(models)


# ── entry normalisation: SDK Model objects AND plain dicts ─────────────────

def test_entry_view_handles_sdk_model_objects():
    # the SDK keeps radiance's extra fields in model_extra (extra="allow")
    m = Model.model_validate(radiance_model("flashnext", "resident"))
    assert "state" not in Model.model_fields  # sanity: it IS an extra field
    assert m.model_extra["state"] == "resident"
    assert brain_mod._entry_view(m) == {"id": "flashnext", "chat": True,
                                        "state": "resident"}
    p = Model.model_validate(plain_model("test-model"))
    assert brain_mod._entry_view(p) == {"id": "test-model", "chat": True,
                                        "state": None}
    e = Model.model_validate(radiance_model("bge", "resident", chat=False))
    assert brain_mod._entry_view(e) == {"id": "bge", "chat": False,
                                        "state": "resident"}
    # plain dicts (the raw JSON shape) normalise identically
    assert brain_mod._entry_view(
        radiance_model("flashnext", "parked"))["state"] == "parked"


# ── resident-first resolution ──────────────────────────────────────────────

def test_resident_chosen_over_list_first():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("darkscarlet", "parked"),
                      radiance_model("flashnext", "resident")])
    try:
        Brain(models_ttl_s=0.0).chat(settings_for(fake),
                                     [{"role": "user", "content": "hi"}])
        assert fake.completions[-1]["model"] == "flashnext"
        assert fake.models_calls == 1
    finally:
        fake.stop()


def test_sticky_last_used_while_resident():
    fake = new_fleet([radiance_model("alpha", "resident"),
                      radiance_model("beta", "resident")])
    try:
        b = Brain(models_ttl_s=0.0)
        b.chat(settings_for(fake), [{"role": "user", "content": "1"}])
        assert fake.completions[-1]["model"] == "alpha"  # first resident
        fake.set_models([radiance_model("beta", "resident"),
                         radiance_model("alpha", "resident")])
        b.chat(settings_for(fake), [{"role": "user", "content": "2"}])
        assert fake.completions[-1]["model"] == "alpha"  # sticky, not list-first
    finally:
        fake.stop()


def test_switch_followed_after_ttl():
    fake = new_fleet([radiance_model("alpha", "resident")])
    try:
        b = Brain(models_ttl_s=0.05)
        b.chat(settings_for(fake), [{"role": "user", "content": "1"}])
        fake.set_models([radiance_model("alpha", "parked"),
                         radiance_model("beta", "resident")])
        time.sleep(0.08)
        b.chat(settings_for(fake), [{"role": "user", "content": "2"}])
        assert fake.completions[-1]["model"] == "beta"  # switch followed
    finally:
        fake.stop()


def test_not_refetched_within_ttl():
    fake = new_fleet([radiance_model("alpha", "resident")])
    try:
        b = Brain()  # default 5 s TTL
        b.chat(settings_for(fake), [{"role": "user", "content": "1"}])
        fake.set_models([radiance_model("beta", "resident")])
        b.chat(settings_for(fake), [{"role": "user", "content": "2"}])
        assert fake.models_calls == 1
        assert fake.completions[-1]["model"] == "alpha"  # within the TTL
    finally:
        fake.stop()


def test_invalidate_clears_ttl_cache_and_stickiness():
    fake = new_fleet([radiance_model("alpha", "resident"),
                      radiance_model("beta", "resident")])
    try:
        b = Brain()  # default TTL: would otherwise cache both ways
        b.chat(settings_for(fake), [{"role": "user", "content": "1"}])
        assert b.cached_model(settings_for(fake)) == "alpha"
        fake.set_models([radiance_model("beta", "resident"),
                         radiance_model("alpha", "resident")])
        b.invalidate()  # settings changed: cache AND last-used both gone
        b.chat(settings_for(fake), [{"role": "user", "content": "2"}])
        assert fake.models_calls == 2
        assert fake.completions[-1]["model"] == "beta"  # residents[0], not sticky
        assert b.cached_model(settings_for(fake)) == "beta"
    finally:
        fake.stop()


def test_cached_model_never_touches_network():
    fake = new_fleet([radiance_model("flashnext", "resident")])
    try:
        b = Brain(models_ttl_s=0.0)  # even with a per-call TTL...
        b.chat(settings_for(fake), [{"role": "user", "content": "hi"}])
        calls = fake.models_calls
        assert b.cached_model(settings_for(fake)) == "flashnext"
        time.sleep(0.01)
        assert b.cached_model(settings_for(fake)) == "flashnext"  # past the TTL
        assert fake.models_calls == calls
    finally:
        fake.stop()


# ── nothing resident: turns may load, background never does ────────────────

def test_turn_none_resident_prefers_last_used():
    fake = new_fleet([radiance_model("alpha", "resident"),
                      radiance_model("beta", "parked")])
    try:
        b = Brain(models_ttl_s=0.0)
        b.chat(settings_for(fake), [{"role": "user", "content": "1"}])
        assert fake.completions[-1]["model"] == "alpha"
        fake.set_models([radiance_model("beta", "parked"),
                         radiance_model("alpha", "parked")])  # fleet idled
        b.chat(settings_for(fake), [{"role": "user", "content": "2"}])
        assert fake.completions[-1]["model"] == "alpha"  # last-used, still listed
    finally:
        fake.stop()


def test_turn_none_resident_picks_first_parked():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("darkscarlet", "parked"),
                      radiance_model("flashnext", "parked")])
    try:
        Brain(models_ttl_s=0.0).chat(
            settings_for(fake), [{"role": "user", "content": "hi"}])
        assert fake.completions[-1]["model"] == "darkscarlet"
    finally:
        fake.stop()


def test_turn_none_resident_all_cold_picks_first_listed():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("flashnext", "cold")])
    try:
        Brain(models_ttl_s=0.0).chat(
            settings_for(fake), [{"role": "user", "content": "hi"}])
        assert fake.completions[-1]["model"] == "artemis"
    finally:
        fake.stop()


def test_prewarm_raises_no_resident_model_when_parked():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("darkscarlet", "parked")])
    try:
        with pytest.raises(NoResidentModel):
            Brain(models_ttl_s=0.0).prewarm(
                settings_for(fake), [{"role": "user", "content": "hi"}])
        assert fake.completions == []  # never even asked for a completion
    finally:
        fake.stop()


def test_plain_raises_no_resident_model_when_parked():
    fake = new_fleet([radiance_model("darkscarlet", "parked")])
    try:
        with pytest.raises(NoResidentModel):
            Brain(models_ttl_s=0.0).plain(
                settings_for(fake), [{"role": "user", "content": "summarise"}])
        assert fake.completions == []
    finally:
        fake.stop()


def test_prewarm_ok_when_something_resident():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("flashnext", "resident")])
    try:
        res = Brain(models_ttl_s=0.0).prewarm(
            settings_for(fake), [{"role": "user", "content": "hi"}],
            label="riko-prewarm-riko")
        assert res["model"] == "flashnext"
        assert fake.completions[-1]["model"] == "flashnext"
        assert fake.completions[-1]["max_tokens"] == 1
    finally:
        fake.stop()


# ── entry filtering, plain servers, explicit models, empty list ────────────

def test_non_chat_entries_skipped():
    fake = new_fleet([radiance_model("bge-m3", "resident", chat=False),
                      radiance_model("flashnext", "resident")])
    try:
        Brain(models_ttl_s=0.0).chat(
            settings_for(fake), [{"role": "user", "content": "hi"}])
        assert fake.completions[-1]["model"] == "flashnext"
    finally:
        fake.stop()


def test_only_non_chat_entries_raise_set_the_model():
    fake = new_fleet([radiance_model("bge-m3", "resident", chat=False)])
    try:
        with pytest.raises(RuntimeError, match="no chat-capable models"):
            Brain(models_ttl_s=0.0).chat(
                settings_for(fake), [{"role": "user", "content": "hi"}])
    finally:
        fake.stop()


def test_empty_model_list_keeps_existing_error():
    fake = new_fleet([])
    try:
        with pytest.raises(RuntimeError,
                           match="lists no models; set the model in the hub settings"):
            Brain(models_ttl_s=0.0).chat(
                settings_for(fake), [{"role": "user", "content": "hi"}])
    finally:
        fake.stop()


def test_plain_server_unchanged_first_id_sticky():
    fake = new_fleet([plain_model("m1"), plain_model("m2")])
    try:
        b = Brain(models_ttl_s=0.0)
        b.chat(settings_for(fake), [{"role": "user", "content": "1"}])
        assert fake.completions[-1]["model"] == "m1"  # first id, as before
        fake.set_models([plain_model("m2"), plain_model("m1")])
        b.chat(settings_for(fake), [{"role": "user", "content": "2"}])
        assert fake.completions[-1]["model"] == "m1"  # sticky while listed
        fake.set_models([plain_model("m2")])
        b.chat(settings_for(fake), [{"role": "user", "content": "3"}])
        assert fake.completions[-1]["model"] == "m2"  # followed when gone
    finally:
        fake.stop()


def test_explicit_model_untouched_no_models_call():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("flashnext", "resident")])
    try:
        b = Brain(models_ttl_s=0.0)
        s = settings_for(fake, model="my-model")
        b.chat(s, [{"role": "user", "content": "hi"}])
        b.prewarm(s, [{"role": "user", "content": "hi"}])
        assert fake.models_calls == 0  # explicit: no /v1/models at all
        assert all(r["model"] == "my-model" for r in fake.completions)
        assert b.cached_model(s) == "my-model"
    finally:
        fake.stop()


def test_explicit_model_works_even_when_all_parked():
    fake = new_fleet([radiance_model("darkscarlet", "parked")])
    try:
        b = Brain(models_ttl_s=0.0)
        b.prewarm(settings_for(fake, model="darkscarlet"),
                  [{"role": "user", "content": "hi"}])
        assert fake.completions[-1]["model"] == "darkscarlet"
    finally:
        fake.stop()


# ── settings test(): turn rules, always fresh ──────────────────────────────

def test_settings_test_uses_turn_rules_and_always_networks():
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("darkscarlet", "parked")])
    try:
        b = Brain()  # default TTL must NOT make test() skip the call
        assert b.test(settings_for(fake)) == "darkscarlet"  # first parked
        assert b.test(settings_for(fake)) == "darkscarlet"
        assert fake.models_calls == 2  # every test() re-hits /v1/models
        fake.set_models([radiance_model("flashnext", "resident"),
                         radiance_model("darkscarlet", "parked")])
        assert b.test(settings_for(fake)) == "flashnext"  # resident wins
        assert b.cached_model(settings_for(fake)) == "flashnext"
        assert b.test(settings_for(fake, model="x")) == "x"  # explicit passthrough
    finally:
        fake.stop()


# ── hub server: prewarm skip line, 202 unchanged, state llm_model ─────────

def test_server_prewarm_skips_when_no_resident_model(tmp_path, capsys):
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("darkscarlet", "parked")])
    try:
        app = create_app(tmp_path / "hubdata",
                         llm_defaults={"base_url": fake.base_url,
                                       "model": "auto", "max_tokens": 1024})
        client = TestClient(app)
        out = app.state.prewarm("riko", reason="test")
        assert out["status"] == "skipped"
        assert out["reason"] == "no-resident-model"
        captured = capsys.readouterr().out
        assert ("[prewarm] persona=riko reason=test skipped: "
                "no resident model") in captured
        assert fake.completions == []  # the fleet was never asked to load
        # the POST contract is unchanged: always 202
        r = client.post("/api/chat/prewarm", json={"reason": "poke"})
        assert r.status_code == 202
        for _ in range(100):  # let the background thread settle
            if not app.state.prewarm_state["inflight"]:
                break
            time.sleep(0.05)
    finally:
        fake.stop()


def test_server_state_llm_model_follows_resident(tmp_path):
    fake = new_fleet([radiance_model("artemis", "cold"),
                      radiance_model("flashnext", "resident")])
    try:
        client = TestClient(create_app(
            tmp_path / "hubdata",
            llm_defaults={"base_url": fake.base_url, "model": "auto",
                          "max_tokens": 1024}))
        assert client.get("/api/state").json()["llm_model"] is None
        r = client.post("/api/chat", json={"text": "hi"})
        assert r.status_code == 200
        assert client.get("/api/state").json()["llm_model"] == "flashnext"
    finally:
        fake.stop()


# ── memory worker: deferral, not failure (docs/MODEL_AUTO.md) ──────────────

class DeferringBrain(FakeBrain):
    """plain() raises NoResidentModel while `deferring` (the parked-fleet
    state); flipping the flag simulates the owner loading a model again."""

    def __init__(self, **over):
        super().__init__(**over)
        self.deferring = True

    def plain(self, settings, messages):
        self.calls.append(messages)
        if self.deferring:
            raise NoResidentModel(
                "http://example.invalid has no resident model (all "
                "parked/cold); 'auto' waits instead of loading one")
        return super().plain(settings, messages)


def seed_closed_episode(tmp_path):
    store = seed_store(tmp_path)
    add_msgs(store, "riko", 4, minutes_ago_start=120.0, gap_min=10.0)
    return store


def test_memory_worker_defers_without_failing(tmp_path, caplog):
    store = seed_closed_episode(tmp_path)
    brain = DeferringBrain()
    w, _ = make_worker(store, brain)
    with caplog.at_level(logging.INFO, logger="hub-memory-worker"):
        w.tick()
        w.tick()  # second deferral inside the rate window: no second line
    ep = store.oldest_pending_episode()
    assert ep is not None  # job stayed pending, not consumed
    assert not ep["error"]  # NOT marked failed
    assert not ep["summary"]
    assert w.last_error == ""  # a deferral is not an error
    lines = [r for r in caplog.records if "no resident model" in r.getMessage()]
    assert len(lines) == 1  # rate-limited: one line per gap, not per tick
    # a resident model appears: the same job completes on the next tick
    brain.deferring = False
    w.tick()
    assert store.oldest_pending_episode() is None
    assert store.episode_stats()["summarised"] == 1


def test_memory_worker_reflect_defers_without_failing(tmp_path):
    store = seed_closed_episode(tmp_path)
    brain = FakeBrain(summary="Title: Testing day — Summary: The user tested.")

    def plain(settings, messages):
        # the summarise call answers; the reflect call hits the parked fleet
        if "JSON array" in messages[-1]["content"]:
            raise NoResidentModel("no resident model (example)")
        return FakeBrain.plain(brain, settings, messages)

    brain.plain = plain
    w, _ = make_worker(store, brain)
    w.tick()  # must not raise, must not look like a failure
    assert store.episode_stats()["summarised"] == 1
    assert w.last_error == ""
    assert store.episode_stats()["pending"] == 0


def test_memory_worker_real_failure_still_marked(tmp_path):
    store = seed_closed_episode(tmp_path)
    w, _ = make_worker(store, FakeBrain(raises=RuntimeError("LLM down")))
    w.tick()
    ep = store.oldest_pending_episode()
    assert ep is not None and "LLM down" in ep["error"]
    assert "LLM down" in w.last_error
