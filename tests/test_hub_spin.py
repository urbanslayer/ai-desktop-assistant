"""Round M3 (docs/SELF_ANIMATION.md): "do a spin" must really turn.

Live bug (owner report 2026-11-19): 'can you do a spin for me?' -> she
hand-wrote the keyframe doc 'little_spin' (spine/head ±14–18° Y + a hips_y
lift) and narrated a 'full hip-driven twirl'. Keyframes have no root yaw,
so the whole round M3 contract is: turning/full-body move requests land on
generate_animation (matcher + two-turn carry), turn-authored keyframe docs
are redirected (healthy motion service) or refused with a plain tool error
(down), the generate path pins the screened full-turn prompt+seed, and a
reply that NARRATES a turn with nothing turning running gets re-run by the
claim guard.

Harness reused here: FakeMotion (tests/test_hub_motion.py — fake service on
an ephemeral port, real gen_wave.vrma payload) and ScriptedLLM/call_step
(tests/test_hub_tools.py).
"""
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hub import animations as A            # noqa: E402
from hub import intents as I               # noqa: E402
from hub.server import create_app          # noqa: E402
from test_hub_motion import FakeMotion     # noqa: E402
from test_hub_tools import ScriptedLLM, call_step  # noqa: E402
from conftest import system_text

VRM_BYTES = b"glTF" + b"-test-vrm-" + b"\0" * 16

SPIN_DOC = {
    "name": "little_spin",
    "description": "does a little spin, full hip-driven twirl",
    "duration_s": 2.0, "loop": False, "ease": "smooth",
    "keyframes": [
        {"t": 0.0, "bones": {"spine": [0, 0, 0], "head": [0, 0, 0]},
         "hips_y": 0.0, "expression": {}},
        {"t": 0.6, "bones": {"spine": [0, 18, 0], "head": [0, 14, 0]},
         "hips_y": 0.05, "expression": {"happy": 1}},
        {"t": 1.3, "bones": {"spine": [0, -18, 0], "head": [0, -14, 0]},
         "hips_y": 0.10, "expression": {"happy": 1}},
        {"t": 2.0, "bones": {"spine": [0, 0, 0], "head": [0, 0, 0]},
         "hips_y": 0.0, "expression": {}},
    ],
}
WAVE_DOC = dict(SPIN_DOC, name="tiny_wave",
                description="waves one hand side to side", duration_s=1.0,
                keyframes=[
                    {"t": 0.0, "bones": {"rightUpperArm": [0, 0, 20]},
                     "expression": {}},
                    {"t": 1.0, "bones": {"rightUpperArm": [0, 0, -20]},
                     "expression": {}},
                ])


def register_body(client, name="desk1"):
    return client.post(f"/api/clients/{name}/register", json={
        "name": name, "kind": "desktop", "tools": [],
        "body": {"actions": ["wave"], "expressions": ["happy"]}})


def sys_prompt(req):
    return system_text(req["messages"])


# ── request matcher: real transcript lines + negatives ──────────────────────

def test_full_body_move_request_positive():
    for t in ["can you do a spin for me?",        # history #784, verbatim
              "do a spin", "do a little spin for me", "do a spin for me!",
              "can you spin for me?", "spin around please", "twirl!",
              "show me a dance", "break into a waltz", "give us a jig",
              "turn around for me", "turn all the way around",
              "I want you to spin", "do a backflip", "can you dance?"]:
        assert I.detect_full_body_move_request(t) == "turn", t
    assert I.detect_full_body_move_request("walk over here") == "travel"
    assert I.detect_full_body_move_request(
        "so can you please do a little spin?") == "turn"


def test_full_body_move_request_negatives():
    for t in ["I saw a spin class", "spin the wheel on the website",
              "what does spin mean", "she spun around yesterday",
              "this washing machine spins fast", "spin me a track",
              "can you spin me a track?", "did you spin the bottle?",
              "what spin state is that?", "the dryer spins",
              "hello", "good morning", "what workspaces do I have?",
              "I don't want to talk about spins"]:
        assert I.detect_full_body_move_request(t) is None, t


def test_move_confirm_short_yes_only():
    for t in ["yes", "yes please!", "yes.", "yeah", "sure", "ok", "okay",
              "please", "please do!", "do it!", "go ahead", "go for it",
              "sounds great", "that would be great", "let's see",
              "i'd love that", "perfect"]:
        assert I.detect_move_confirm(t), t
    for t in ["yes but not now", "no thanks", "maybe later", "not now",
              "good morning", "please check the weather", "yes and "
              "then play some music", "yesterday"]:
        assert not I.detect_move_confirm(t), t


def test_claims_turn_move():
    for t in ["*does the little spin \u2014 full hip-driven twirl*",
              "*spins around once*", "I just spun around!",
              "and there it was: a full hip-driven twirl",
              "I did a little spin for you!", "*she turns in a full circle*"]:
        assert I.claims_turn_move(t), t
    for t in ["I can't spin yet, but I'd love to learn",
              "I didn't actually spin \u2014 sorry",
              "spinning is something I can't do",
              "no spin here, sorry", "hello there!",
              "*waves cheerfully* Hi senpai!"]:
        assert not I.claims_turn_move(t), t


# ── keyframes cannot turn: claim, lint note, doc check ──────────────────────

def test_turn_claim_detection_on_keyframe_docs():
    assert A.detect_turn_claim("little_spin does a little spin, full "
                               "hip-driven twirl")
    assert A.detect_turn_claim("cartwheel")
    text = json.dumps(SPIN_DOC)
    assert A.detect_turn_claim(text)
    assert not A.detect_turn_claim("tiny_wave waves one hand side to side")


def test_lint_notes_turn_impossible_with_keyframes():
    clean, _ = A.validate_animation(SPIN_DOC)
    notes = A.lint_animation(SPIN_DOC, clean)
    assert any("cannot rotate the whole body" in n for n in notes), notes
    # the 'little_spin' doc does NOT actually turn (hips Y stays ±18°)
    assert not A.doc_has_whole_body_turn(clean)
    clean_w, _ = A.validate_animation(WAVE_DOC)
    notes_w = A.lint_animation(WAVE_DOC, clean_w)
    assert not any("whole body" in n for n in notes_w), notes_w


def test_turn_move_override_pins_screened_prompt():
    assert A.turn_move_override("little_spin", "a spin with arms up") == \
        (A.TURN_MOVE_PROMPT, A.TURN_MOVE_SEED, A.TURN_MOVE_SECONDS)
    assert A.turn_move_override("tiny_wave", "waves one hand") is None


# ── create_animation: redirect (service up) / honest error (service down) ───

def anim_specs(app_state_store, events, motion, pid="riko"):
    from hub.tools.animation_tools import build_animation_specs
    capture: dict = {}
    specs = build_animation_specs(
        app_state_store, pid,
        {"sha": lambda: "default", "auto_keep": lambda: False},
        capture, events=events, motion=motion)
    return {s.name: s for s in specs}, capture


def test_create_turn_doc_redirects_to_generate_when_service_healthy(tmp_path):
    srv = FakeMotion()
    try:
        app = create_app(tmp_path / "hubdata", api_key=None,
                         motion_service=srv.service())
        client = TestClient(app)
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        specs, capture = anim_specs(app.state.store, app.state.events,
                                    srv.service())
        out = json.loads(specs["create_animation"].run(
            {"animation": json.loads(json.dumps(SPIN_DOC))}))
        assert out.get("ok") is True, out
        assert out.get("redirected_from") == "create_animation"
        assert out.get("kind") == "vrma"
        assert "Keyframes cannot turn your whole body" in out["note"]
        # the generation went through the screened turn prompt + seed
        gen = srv.generations[-1]
        assert gen["text"] == A.TURN_MOVE_PROMPT
        assert gen["seed"] == A.TURN_MOVE_SEED
        assert gen["seconds"] == A.TURN_MOVE_SECONDS
        # it is stored as a GENERATED clip and the preview points at the
        # clip file (vrma_url), not inline keyframes
        g = client.get("/api/personas/riko/animations").json()
        assert [(a["name"], a["kind"]) for a in g["animations"]] == \
            [("little_spin", "vrma")]
        assert capture["preview_action"]["vrma_url"].endswith(
            "/animations/little_spin/vrma")
        # a NON-turn doc still takes the keyframe path untouched
        out2 = json.loads(specs["create_animation"].run(
            {"animation": json.loads(json.dumps(WAVE_DOC))}))
        assert out2.get("ok") is True and "redirected_from" not in out2
    finally:
        srv.stop()


def test_create_turn_doc_honest_error_when_service_down(tmp_path):
    srv = FakeMotion(healthy=False)
    try:
        app = create_app(tmp_path / "hubdata", api_key=None,
                         motion_service=srv.service())
        client = TestClient(app)
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        specs, capture = anim_specs(app.state.store, app.state.events,
                                    srv.service())
        out = json.loads(specs["create_animation"].run(
            {"animation": json.loads(json.dumps(SPIN_DOC))}))
        assert "error" in out
        err = out["error"]
        assert "keyframes cannot turn your whole body" in err.lower()
        assert "generate_animation" in err          # names the real tool
        assert "unavailable" in err.lower()         # and says it is down
        assert "preview_action" not in capture      # nothing played
        g = client.get("/api/personas/riko/animations").json()
        assert g["animations"] == []                # nothing saved
        # non-turn docs are unaffected while the service is down
        out2 = json.loads(specs["create_animation"].run(
            {"animation": json.loads(json.dumps(WAVE_DOC))}))
        assert out2.get("ok") is True
    finally:
        srv.stop()


def test_generate_turn_description_uses_screened_prompt_and_seed(tmp_path):
    srv = FakeMotion()
    try:
        app = create_app(tmp_path / "hubdata", api_key=None,
                         motion_service=srv.service())
        client = TestClient(app)
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        specs, _ = anim_specs(app.state.store, app.state.events,
                              srv.service())
        out = json.loads(specs["generate_animation"].run(
            {"name": "owner_spin",
             "description": "a spin, arms up, like a full twirl",
             "seconds": 3.0}))
        assert out.get("ok") is True
        assert out["motion_prompt"] == A.TURN_MOVE_PROMPT
        gen = srv.generations[-1]
        assert gen == {"text": A.TURN_MOVE_PROMPT, "loop": False,
                       "seconds": A.TURN_MOVE_SECONDS,
                       "seed": A.TURN_MOVE_SEED}
        # non-turn descriptions keep the plain rewrite and no seed
        out2 = json.loads(specs["generate_animation"].run(
            {"name": "wave_hi", "description": "waves hello",
             "seconds": 2.0}))
        assert out2.get("ok") is True
        gen2 = srv.generations[-1]
        assert gen2["text"] == "a person waves hello"
        assert "seed" not in gen2
    finally:
        srv.stop()


def test_client_sends_seed_only_when_given():
    srv = FakeMotion()
    try:
        svc = srv.service()
        svc.generate("a person does a spin", seconds=4.0, loop=False,
                     seed=7)
        assert srv.generations[-1] == {"text": "a person does a spin",
                                       "seconds": 4.0, "loop": False,
                                       "seed": 7}
        svc.generate("a person waves", seconds=2.0, loop=False)
        assert "seed" not in srv.generations[-1]
    finally:
        srv.stop()


# ── turn flow through /api/chat ─────────────────────────────────────────────

def test_spin_request_preselects_generate_animation_hint(tmp_path):
    srv = FakeMotion()
    try:
        llm = ScriptedLLM([call_step("generate_animation", {
            "name": "little_spin", "description": "a spin for you",
            "seconds": 4.0}), {"content": "Ta-da! That was a real spin."}])
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        res = client.post("/api/chat", json={
            "text": "can you do a spin for me?"}).json()
        sys = sys_prompt(llm.chat_requests[0])
        assert 'The owner asked you to DO a full-body move: "can you do ' \
               "a spin for me?" in sys
        assert "keyframes" in sys and "generate_animation" in sys
        # the generated preview plays (vrma_url carried, keyframes cannot)
        assert any(a.get("vrma_url") for a in res["actions"]), res["actions"]
        assert srv.generations and \
            srv.generations[-1]["text"] == A.TURN_MOVE_PROMPT
        llm.stop()
    finally:
        srv.stop()


def test_two_turn_ask_offer_confirm_flow_carries_the_request(tmp_path):
    """The real transcript flow: #784 ask -> #785 she offers to choreograph
    -> #786 'yes please!'. By the confirm turn generate_animation is
    pre-selected from the CARRIED previous user message."""
    srv = FakeMotion()
    try:
        llm = ScriptedLLM([
            # turn 1: she answers in prose (guard nudges once; the last
            # script entry repeats, so the offer stands for turn 1)
            {"content": "Oh, a spin? I don't have one yet, but I could "
                        "choreograph a brand new move with my whole body, "
                        "want that?"},
            # turn 2 ('yes please!'): the carried request pre-selected the
            # tool — she finally calls it
            call_step("generate_animation", {
                "name": "little_spin",
                "description": "a spin, full twirl", "seconds": 4.0}),
            {"content": "There — a real spin, did you see the whole turn?"},
        ])
        # NOTE: the last step repeats; turn 1's nudge retry must also get
        # the offer, so the offer step is listed twice.
        llm.steps = [llm.steps[0]] + llm.steps
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        res1 = client.post("/api/chat",
                           json={"text": "can you do a spin for me?"}).json()
        assert "choreograph" in res1["reply"]
        n_after_turn1 = len(llm.chat_requests)
        assert n_after_turn1 >= 2       # zero-tool + turn ask -> nudged once
        assert "generate_animation" in json.dumps(llm.chat_requests[-1])
        res2 = client.post("/api/chat", json={"text": "yes please!"}).json()
        turn2_req = llm.chat_requests[n_after_turn1]
        sys2 = sys_prompt(turn2_req)
        # the CARRIED ask (previous user message), not 'yes please!'
        assert 'The owner asked you to DO a full-body move: "can you do ' \
               "a spin for me?" in sys2
        assert any(a.get("vrma_url") for a in res2["actions"])
        assert "real spin" in res2["reply"]
        llm.stop()
    finally:
        srv.stop()


def test_confirm_not_carried_after_a_tool_already_ran(tmp_path):
    """If the previous assistant turn already answered the move ask with
    an animation tool, a later bare 'yes' must NOT re-fire the hint."""
    srv = FakeMotion()
    try:
        llm = ScriptedLLM([{"content": "Hehe, glad you liked it!"}])
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        st = client.app.state.store
        st.add_message("riko", "user", "can you do a spin for me?", "text")
        st.add_message("riko", "assistant", "Done, that was fun!", "text",
                       tools=[{"tool": "generate_animation",
                               "label": "spin"}])
        res = client.post("/api/chat", json={"text": "yes please!"}).json()
        assert res["reply"]
        sys = sys_prompt(llm.chat_requests[0])
        assert "The owner asked you to DO a full-body move" not in sys
        llm.stop()
    finally:
        srv.stop()


def test_turn_claim_guard_reruns_when_nothing_turned(tmp_path):
    """'*does the little spin …*' with NO turning animation running (motion
    healthy but no tool called) re-runs the model once with the claim
    nudge; the false reply is discarded."""
    srv = FakeMotion()
    try:
        llm = ScriptedLLM([
            {"content": "*does the little spin \u2014 full hip-driven "
                        "twirl* And that is how it is done!"},
            {"content": "Sorry \u2014 I did not actually spin, no spin "
                        "ran. Want me to generate a real one?"},
        ])
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        res = client.post("/api/chat",
                          json={"text": "how was that twirl?"}).json()
        assert len(llm.chat_requests) >= 2
        nudge = llm.chat_requests[1]["messages"][-1]
        assert nudge["role"] == "system"
        assert "generate_animation" in nudge["content"]
        assert "nothing that can turn the whole body" in nudge["content"]
        assert "twirl" in res["reply"] or "spin" in res["reply"]
        assert res["reply"] != ""
        # the discarded false reply never reached the store as spoken text
        assert "full hip-driven" not in res["reply"]
        llm.stop()
    finally:
        srv.stop()


def test_turn_claim_guard_silent_when_generated_clip_ran(tmp_path):
    """Same narration, but the generate_animation preview DID run: honest,
    no retry."""
    srv = FakeMotion()
    try:
        llm = ScriptedLLM([
            call_step("generate_animation", {
                "name": "little_spin", "description": "a spin",
                "seconds": 4.0}),
            {"content": "*does the little spin \u2014 full hip-driven "
                        "twirl* That was a real spin, hips and all!"},
        ])
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        res = client.post("/api/chat",
                          json={"text": "do a spin for me"}).json()
        # 2 requests: the tool call + the final reply — no third guard
        assert len(llm.chat_requests) == 2, llm.chat_requests
        assert any(a.get("vrma_url") for a in res["actions"])
        llm.stop()
    finally:
        srv.stop()


def test_turn_claim_guard_down_service_refuses_fakery(tmp_path):
    """Motion DOWN: create_animation on the turn doc errors (tool-level
    refusal), and if the reply still narrates the twirl the claim guard
    re-runs it once toward honesty."""
    srv = FakeMotion(healthy=False)
    try:
        llm = ScriptedLLM([
            call_step("create_animation", {"animation": SPIN_DOC}),
            {"content": "*does the little spin \u2014 full hip-driven "
                        "twirl* Ta-da!"},
            {"content": "Sorry, I cannot spin right now \u2014 no motion "
                        "service, and keyframes cannot turn me around."},
        ])
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        res = client.post("/api/chat",
                          json={"text": "do a spin please"}).json()
        assert len(llm.chat_requests) >= 3
        nudge = llm.chat_requests[-1]["messages"][-1]
        assert nudge["role"] == "system"
        assert "keyframes" in nudge["content"].lower()
        assert "cannot" in nudge["content"].lower()
        assert "hip-driven" not in res["reply"]
        g = client.get("/api/personas/riko/animations").json()
        assert g["animations"] == []     # the fake spin doc never saved
        llm.stop()
    finally:
        srv.stop()


def test_spin_mentions_do_not_preselect(tmp_path):
    srv = FakeMotion()
    try:
        llm = ScriptedLLM([{"content": "Fun, tell me about it!"}])
        client = TestClient(create_app(
            tmp_path / "hubdata", api_key=None,
            llm_defaults={"base_url": llm.base_url, "model": "auto"},
            tools_defaults={"searxng_url": ""},
            motion_service=srv.service()))
        assert client.post("/api/personas",
                           json={"name": "Riko"}).status_code in (200, 201,
                                                                  409)
        assert register_body(client).status_code == 200
        for msg in ["I saw a spin class today",
                    "spin the wheel on the website for me",
                    "what does spin mean again?"]:
            res = client.post("/api/chat", json={"text": msg}).json()
            assert res["reply"]
        for req in llm.chat_requests:
            assert "The owner asked you to DO a full-body move" \
                not in sys_prompt(req)
        llm.stop()
    finally:
        srv.stop()
