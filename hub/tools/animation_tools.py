"""Custom animation hub tools (docs/SELF_ANIMATION.md).

create_animation / keep_animation / delete_animation / list_animations /
adapt_animation for one chat turn, plus generate_animation (Round M2)
while the motion service answers. All names address the persona's KEPT or
DRAFT animations on the model the clients are currently wearing (the
persona's stored VRM sha256, 'default' without an upload) — except
list_animations (every model of the persona) and adapt_animation (which
copies a named animation from another model onto this one, re-clamped).
Generated VRMA rows are model-independent (they list on every model);
adapt_animation on one says so instead of copying.

Validation + clamping live in hub/animations.py; a rejected animation comes
back as {"error": "<what to fix>"} so the model can repair and retry in the
same turn.

Every store mutation publishes `animations_changed` through the hub event
bus (the HTTP routes do the same): the desktop follows that event to
refresh its /custom-animations.json cache, and without it tool-made
animations stay invisible to the avatar page until the next persona switch.
The create_animation preview action also carries the validated animation
JSON INLINE (docs/SELF_ANIMATION.md): the reply and the async cache refresh
race, so the page registers the inline copy before director.say() sees the
name — bounded by MAX_INLINE_ANIMATION_CHARS, larger docs ride the refresh
path only. A generate_animation preview instead carries vrma_url +
duration_s + loop: the desktop downloads the clip file before it lets the
reply through (Round M2 seam).
"""
from __future__ import annotations

import base64
import json
from typing import Any, Callable, Mapping

try:  # package import (repo root)
    from .. import animations as _animations
except (ImportError, SystemError):  # standalone: hub/ is on sys.path (Docker)
    import animations as _animations  # type: ignore[no-redef]

try:
    from .. import motion_client as _motion
except (ImportError, SystemError):
    import motion_client as _motion  # type: ignore[no-redef]

# reply-carried inline animation cap (the validated doc is a few KB; this
# only guards against a pathological keyframe blob eating the chat payload)
MAX_INLINE_ANIMATION_CHARS = 32000


def _animation_doc_description() -> str:
    example = ('{"name":"spotlight_twirl","description":"V arms, sway, tilt, hop",'
               '"duration_s":3.4,"loop":false,"ease":"smooth","keyframes":['
               '{"t":0},'
               '{"t":0.7,"bones":{"leftUpperArm":[0,0,-100],"rightUpperArm":[0,0,100]},'
               '"expression":{"happy":0.8},"hips_y":0.02},'
               '{"t":1.4,"bones":{"spine":[0,0,10],"upperChest":[0,0,7],'
               '"head":[0,0,12]}},'
               '{"t":1.9,"bones":{"spine":[0,0,-10],"upperChest":[0,0,-7],'
               '"head":[0,0,-12]}},'
               '{"t":2.0,"bones":{"leftUpperArm":[0,0,-60],"rightUpperArm":[0,0,60]},'
               '"hips_y":-0.12},'
               '{"t":2.2,"hips_y":-0.12},'
               '{"t":2.55,"bones":{"leftUpperArm":[0,-25,-50],'
               '"rightUpperArm":[0,-25,50]},"hips_y":0.14},'
               '{"t":2.9,"hips_y":0},'
               '{"t":3.1,"hips_y":-0.05},'
               '{"t":3.4}]}')
    return (
        "Doc: {name: lowercase snake_case 2-32, unused on this model, never "
        "a built-in gesture name; description: short; duration_s: 0.4..8; "
        "loop: bool; ease: smooth|linear; keyframes: 2..24x {t: seconds, "
        "first 0, last = duration_s; bones: {bone: [x,y,z]}; expression: "
        "{face: 0..1}; hips_y: -0.25..0.15}}. Bone rotations are LOCAL Euler "
        "DEGREES vs the rest pose (arms hang at sides); a track absent from a "
        "key HOLDS/interpolates between the keys that specify it. Bones: hips, "
        "spine, upperChest (chest may be missing — skip it), head, "
        "Shoulder/UpperArm/LowerArm/Hand/UpperLeg/LowerLeg/Foot with left/ "
        "right prefixes; neck FORBIDDEN; fingers like leftIndexProximal. "
        "Limits clamp (reported in `clamped`): spine/upperChest ±15, head ±40, "
        "shoulder ±30, arms/legs ±137. COOKBOOK (measured on your current "
        "body; axes are per-rig): RAISE arms out = leftUpperArm Z NEGATIVE / "
        "rightUpperArm Z POSITIVE (±70 = straight out sideways, ±100..110 = V "
        "overhead); opposite sign crosses the arms over the body — a 'V/raise' "
        "needs |z|>=70. upperArm Y swings front(-)/back(+); X is a twist "
        "(invisible). Elbow hinge = lowerArm Y: -80 flexes the forearm "
        "forward/up (hands on hips = upperArm z ∓20 + lowerArm [0,-80,±20]). "
        "SWAY side-to-side = spine Z ±10 + upperChest Z ±7 SAME sign, "
        "alternating per key (Y twists, not sway). HEAD: Z tilts ear-to-"
        "shoulder, X nods, Y turns. WAVE = one upperArm Z ±95 + lowerArm "
        "[0,-60,0], oscillate lowerArm Y -40..-90. HOP = legs bend "
        "AUTOMATICALLY, never key them: anticipate hips_y -0.12 ~0.2 s "
        "(HOLD ~0.2 s; player deepens it + leans her; -0.08 reads as "
        "nothing) → apex +0.12..0.15 ~0.3 s post-takeoff → "
        "touchdown "
        "0 → landing dip -0.05 ~0.2 s → 0 (~1.5 s); arms may swing Y- "
        "forward on the rise. Start/end at "
        "rest. Expressions: happy angry "
        "sad relaxed surprised + visemes aa ih ou ee oh blink. Example: " + example)


TOOL_DESCRIPTIONS = {
    "create_animation": "Invent a new move: write keyframes, the hub "
                        "validates+clamps them, save a draft, preview it, "
                        "ask the owner to keep it. Keyframes cannot turn "
                        "or travel the whole body: spins/twirls/turns/"
                        "cartwheels go through generate_animation.",
    "generate_animation": "Generate a real full-body move with the motion "
                          "model from a text description (prefer it over "
                          "create_animation when offered — it is the only "
                          "tool that can spin, turn around or walk); "
                          "saves a draft and previews it.",
    "keep_animation": "Keep a drafted animation as a permanent move of this "
                      "model.",
    "delete_animation": "Delete an animation of this model.",
    "list_animations": "List the persona's custom animations across models.",
    "adapt_animation": "Copy a keyframe animation from another VRM model "
                       "onto the current one, re-clamped (generated clips "
                       "already work on every model).",
}

# CB1: the offered-spec texts + schemas, module-level so the find_tools
# discovery index (hub/tool_gate.py) reads the SAME dicts the specs build
# from. ANIMATION_INTROS are the model-facing base descriptions; the
# offered create_animation desc appends the conditional generate-preference
# line and the measured pose cookbook (_animation_doc_description).
NAME_PROP = {"type": "string",
             "description": "the animation's name (snake_case)"}
ANIMATION_INTROS = {
    "create_animation": (
        "Invent a new move or dance: hand-write keyframes; the hub "
        "validates, clamps, saves; you perform it now as a preview, then "
        "ask to keep it. "),
    "generate_animation": (
        "Generate a real full-body move or dance with the text-to-motion "
        "model (PREFERRED for 'make up / invent a move or dance' asks "
        "while offered — it is the only tool that can spin, turn around "
        "or walk): the hub rewrites the description into a motion prompt, "
        "renders a .vrma clip that plays on EVERY avatar, saves it as a "
        "draft and you perform it now as a preview, then ask to keep it."),
    "keep_animation": (
        "Keep a drafted animation (the owner said yes) so it becomes a "
        "permanent move of this model."),
    "delete_animation": (
        "Delete an animation of this model (the owner said no, or wants "
        "it gone)."),
    "list_animations": (
        "List the persona's custom animations across models: name, status "
        "(kept|draft), duration, whether each is on the model you are "
        "wearing."),
    "adapt_animation": (
        "Bring a hand-authored (keyframe) animation made for another VRM "
        "model onto the current one, re-clamped to this body's limits. "
        "Generated (VRMA) clips need no adapt."),
}
ANIMATION_PARAMS = {
    "create_animation": {
        "type": "object", "properties": {
            "animation": {"type": "object",
                          "description": "the animation doc"}},
        "required": ["animation"]},
    "generate_animation": {
        "type": "object", "properties": {
            "name": NAME_PROP,
            "description": {"type": "string",
                            "description": "the move in plain "
                                           "words (no names)"},
            "seconds": {"type": "number",
                        "description": "clip length 1..8 "
                                       "(default 4)"},
            "loop": {"type": "boolean",
                     "description": "loop the clip (default "
                                    "false)"}},
        "required": ["name", "description"]},
    "keep_animation": {"type": "object", "properties": {"name": NAME_PROP},
                       "required": ["name"]},
    "delete_animation": {"type": "object", "properties": {"name": NAME_PROP},
                         "required": ["name"]},
    "list_animations": {"type": "object", "properties": {}},
    "adapt_animation": {
        "type": "object", "properties": {
            "name": NAME_PROP,
            "from_model": {"type": "string",
                           "description": "source model_sha256 "
                           "(only needed when the name exists on "
                           "several models)"}},
        "required": ["name"]},
}


def animation_meta() -> dict[str, tuple[str, dict]]:
    """name -> (description, parameters) for the offered specs; the
    create_animation description carries the measured pose cookbook (minus
    the per-turn generate-preference line)."""
    out = {n: (ANIMATION_INTROS[n], ANIMATION_PARAMS[n])
           for n in ANIMATION_INTROS}
    out["create_animation"] = (
        ANIMATION_INTROS["create_animation"] + _animation_doc_description(),
        ANIMATION_PARAMS["create_animation"])
    return out


def inline_animation_doc(clean: dict) -> dict | None:
    """The validated animation JSON the preview reply carries inline, or None
    when it is too big (then only the cache-refresh path can deliver it)."""
    try:
        if len(json.dumps(clean)) > MAX_INLINE_ANIMATION_CHARS:
            return None
    except (TypeError, ValueError):
        return None
    return clean


def build_animation_specs(store: Any, persona_id: str,
                          anim_api: Mapping[str, Callable[..., Any]],
                          capture: dict, events: Any = None,
                          motion: Any = None) -> list:
    """The animation tools for one turn. `anim_api` binds 'sha'
    (current model sha256) and 'auto_keep' (bool). `capture` is the turn's
    mutable dict: create/generate_animation store the reply-carried play
    action under 'preview_action' (docs/SELF_ANIMATION.md). `events` is the
    hub event bus: every store mutation publishes `animations_changed`
    there, exactly like the /api/personas/.../animations routes — the
    desktop follows that event to refresh its custom-animation cache.
    `motion` (motion.MotionService | None) gates generate_animation: the
    tool is only offered while the service is configured AND /health is
    ok (cached verdict, re-checked at most every 60 s)."""
    from .registry import ToolSpec

    sha = anim_api["sha"]
    auto_keep = anim_api["auto_keep"]
    motion_on = bool(motion is not None and motion.configured
                     and motion.health())

    def publish_changed(model_sha: str) -> None:
        if events is not None:
            try:
                events.publish("animations_changed", persona_id=persona_id,
                               model_sha256=model_sha)
            except Exception:  # a dead event bus must not eat the tool turn
                pass

    def find(raw: Any):
        n = _animations.normalize_name(raw)
        if not n:
            return None, "give the animation's name"
        row = store.get_animation(persona_id, n, sha())
        if row is None:
            known = [r["name"] for r in
                     store.list_animations(persona_id, model_sha256=sha())]
            hint = ("known: " + ", ".join(known)) if known else \
                "this model has no animations yet"
            return None, f"no animation '{n}' on the current model ({hint})"
        return row, ""

    def run_create(args: dict) -> str:
        try:
            clean, notes = _animations.validate_animation(args.get("animation"))
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        # ── whole-body turn docs are physically impossible as keyframes
        # (docs/SELF_ANIMATION.md round M3, live 'little_spin' bug): with
        # the motion service healthy, redirect the intent to
        # generate_animation — generated clips carry real root yaw —
        # instead of saving a spine-twist the model will narrate as a
        # twirl. Without a clip the tool result must never look like a
        # success: the claim guard has nothing to re-check on a draft turn,
        # so the honest refusal here is the last line of defence.
        if (_animations.detect_turn_claim(
                f"{clean['name']} {clean['description']}")
                and not _animations.doc_has_whole_body_turn(clean)):
            motion_ok = motion is not None and motion.health()
            if motion_ok:
                try:
                    redirect = run_generate({
                        "name": clean["name"],
                        "description": clean["description"],
                        "seconds": _animations.TURN_MOVE_SECONDS,
                        "loop": False})
                except Exception:  # never swallow into a silent success
                    redirect = None
                if redirect and '"ok"' in redirect:
                    out = json.loads(redirect)
                    out["redirected_from"] = "create_animation"
                    out["note"] = (
                        "Keyframes cannot turn your whole body, so this "
                        "was generated as real motion instead — it is "
                        "playing now. " + str(out.get("note") or ""))
                    return json.dumps(out, ensure_ascii=False)
            return json.dumps(
                {"error": _animations.turn_keyframe_error(
                    clean["name"], down=not motion_ok)},
                ensure_ascii=False)
        status = "kept" if auto_keep() else "draft"
        row = store.add_animation(persona_id, sha(), clean, status=status)
        if row is None:
            return json.dumps({
                "error": f"'{clean['name']}' already exists on this model — "
                         "rename it or delete_animation first"},
                ensure_ascii=False)
        capture["preview_action"] = {"name": clean["name"], "at": 0.0,
                                     "type": "gesture", "custom": True,
                                     "preview": True}
        # the preview action carries the animation INLINE: the page registers
        # it before director.say() validates the name (the cache refresh for
        # this same mutation lands seconds later — too late for this reply)
        inline = inline_animation_doc(clean)
        if inline is not None:
            capture["preview_action"]["animation"] = inline
        publish_changed(sha())
        out = {"ok": True, "name": row["name"], "status": row["status"],
               "duration_s": row["duration_s"]}
        if notes:
            out["clamped"] = notes
        lint = _animations.lint_animation(args.get("animation"), clean)
        if lint:
            out["lint"] = lint
        out["note"] = (
            "You are performing it now as a preview. " +
            ("It is saved: tell the owner, no need to ask." if status == "kept"
             else "It is saved as a draft: describe it, and ask the owner "
                  "whether to keep it (keep_animation) or delete it "
                  "(delete_animation). Until they answer it is NOT part of "
                  "your repertoire — only tag [act:" + clean["name"] + "] "
                  "when the owner explicitly asks for it."))
        return json.dumps(out, ensure_ascii=False)

    def run_keep(args: dict) -> str:
        row, msg = find(args.get("name"))
        if row is None:
            return json.dumps({"error": msg}, ensure_ascii=False)
        if row["status"] == "kept":
            return json.dumps({"ok": True, "name": row["name"],
                               "note": "it was already kept"},
                              ensure_ascii=False)
        upd, cerr = store.update_animation(persona_id, row["name"], sha(),
                                           status="kept")
        if upd is None:
            return json.dumps({"error": msg or "keep failed"},
                              ensure_ascii=False)
        publish_changed(sha())
        return json.dumps({"ok": True, "name": upd["name"],
                           "status": "kept",
                           "note": "the owner keeps it: tag it [act:" +
                                   upd["name"] + "] whenever it fits"},
                          ensure_ascii=False)

    def run_delete(args: dict) -> str:
        row, msg = find(args.get("name"))
        if row is None:
            return json.dumps({"error": msg}, ensure_ascii=False)
        if store.delete_animation(persona_id, row["name"], sha()) is None:
            return json.dumps({"error": msg}, ensure_ascii=False)
        publish_changed(sha())
        return json.dumps({"ok": True, "deleted": row["name"]},
                          ensure_ascii=False)

    def run_generate(args: dict) -> str:
        args = args or {}
        if motion is None or not motion.configured:
            return json.dumps(
                {"error": "the motion service is not configured "
                          "(RIKO_MOTION_URL / RIKO_MOTION_KEY)"},
                ensure_ascii=False)
        try:
            seconds = args.get("seconds")
            if seconds is None:
                seconds = 4.0
            seconds = float(seconds)
        except (TypeError, ValueError):
            return json.dumps({"error": "seconds must be a number "
                                        "between 1 and 8"},
                              ensure_ascii=False)
        lo, hi = _animations.GENERATED_SECONDS
        if not (lo <= seconds <= hi):
            return json.dumps({"error": f"seconds must be between {lo:g} "
                                        f"and {hi:g} (got {seconds:g})"},
                              ensure_ascii=False)
        loop = bool(args.get("loop", False))
        desc = str(args.get("description") or "").strip()
        if not desc:
            return json.dumps({"error": "describe the move (description): "
                                        "what the body does, in plain words"},
                              ensure_ascii=False)
        try:
            clean = _animations.validate_generated(
                args.get("name"), desc, seconds, loop)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        # MoMask-style prompt: deterministic rewrite, no LLM call
        prompt = _animations.motion_prompt(desc)
        seed = None
        turn = _animations.turn_move_override(clean["name"], desc)
        if turn is not None:
            # a promised turn renders the SCREENED prompt + pinned seed:
            # the literal rewrite covers 46–130° on most seeds (measured
            # live — docs/SELF_ANIMATION.md round M3), the screened pair
            # sweeps a full 360°+. Seconds come with the screen too.
            prompt, seed, turn_seconds = turn
            seconds = turn_seconds
        try:
            payload = motion.generate(prompt, seconds=seconds, loop=loop,
                                      seed=seed)
        except _motion.MotionError as exc:
            return json.dumps({"error": exc.message}, ensure_ascii=False)
        try:
            vrma = base64.b64decode(str(payload["vrma_b64"]), validate=True)
        except (ValueError, TypeError, KeyError) as exc:
            return json.dumps({"error": "the motion service returned a "
                                        "clip that is not valid base64"},
                              ensure_ascii=False)
        if not vrma.startswith(_motion.VRMA_MAGIC):
            return json.dumps({"error": "the motion service returned a file "
                                        "that is not a .vrma (binary glTF)"},
                              ensure_ascii=False)
        duration = payload.get("seconds")
        try:
            duration = float(duration) if duration is not None else seconds
        except (TypeError, ValueError):
            duration = seconds
        clean["duration_s"] = round(min(_animations.MAX_DURATION,
                                        max(0.4, duration)), 3)
        status = "kept" if auto_keep() else "draft"
        row = store.add_animation(persona_id, sha(), clean, status=status,
                                  kind=_animations.KIND_VRMA,
                                  source="motion", vrma_bytes=vrma)
        if row is None:
            return json.dumps({
                "error": f"'{clean['name']}' already exists for this "
                         "persona (names are unique across hand-written "
                         "and generated moves) — rename it or "
                         "delete_animation first"}, ensure_ascii=False)
        # the preview action points at the clip file instead of carrying
        # keyframes inline: the desktop caches the file before the reply
        # reaches the page (Round M2), so the same-turn race cannot lose.
        capture["preview_action"] = {
            "name": row["name"], "at": 0.0,
            "type": "gesture", "custom": True, "preview": True,
            "vrma_url": (f"/api/personas/{persona_id}/animations/"
                         f"{row['name']}/vrma"),
            "duration_s": row["duration_s"], "loop": row["loop"]}
        publish_changed(sha())
        out = {
            "ok": True, "name": row["name"], "status": row["status"],
            "duration_s": row["duration_s"], "kind": "vrma",
            "motion_prompt": prompt,
            "message": (
                f"Generated {row['name']} ({row['duration_s']:g}s of real "
                "generated motion) and you are performing it now as a "
                "preview; " + (
                    "it is saved: tell the owner, no need to ask."
                    if status == "kept" else
                    "it is saved as a draft: describe it and ask the owner "
                    "whether to keep it (keep_animation) or delete it "
                    "(delete_animation).")),
        }
        if turn is not None:
            out["note"] = ("this is a turn move: the hub rendered its "
                           "screened full-turn prompt — what you saw IS a "
                           "real full-body spin, describe it truthfully")
        return json.dumps(out, ensure_ascii=False)

    def run_list(args: dict) -> str:
        current = sha()
        rows = store.list_animations(persona_id)
        return json.dumps({
            "model_sha256": current,
            "animations": [{
                "name": r["name"], "description": r["description"],
                "kind": r.get("kind", "keyframes"),
                "duration_s": r["duration_s"], "status": r["status"],
                "loop": r["loop"], "on_current_model":
                    r["model_sha256"] == current or r["model_sha256"] is None,
                "model_sha256": r["model_sha256"]} for r in rows],
            "note": "only animations on the current model can be performed "
                    "or previewed (generated kind=vrma clips work on every "
                    "model); adapt_animation brings another model's "
                    "keyframe move over"}, ensure_ascii=False)

    def run_adapt(args: dict) -> str:
        n = _animations.normalize_name(args.get("name"))
        if not n:
            return json.dumps({"error": "give the animation's name"},
                              ensure_ascii=False)
        current = sha()
        named = [r for r in store.list_animations(persona_id)
                 if r["name"] == n]
        # a generated clip is model-independent by definition (docs/
        # SELF_ANIMATION.md M2): never copy it, just say it already works
        if any(r.get("kind") == _animations.KIND_VRMA for r in named):
            return json.dumps({
                "ok": True, "name": n,
                "note": f"'{n}' is a generated (VRMA) clip: it already "
                        "works on every model — nothing to adapt"},
                ensure_ascii=False)
        rows = [r for r in named if r["model_sha256"] != current]
        src_model = _animations.normalize_name(args.get("from_model"))
        if src_model:
            rows = [r for r in rows if r["model_sha256"] == src_model]
        if not rows:
            return json.dumps({"error": f"no animation '{n}' on another "
                             "model to copy from (list_animations shows all)"},
                              ensure_ascii=False)
        if len(rows) > 1:
            return json.dumps({"error": f"'{n}' exists on "
                              f"{len(rows)} other models — pass from_model "
                              "(one of: " +
                              ", ".join(r["model_sha256"][:12]
                                        for r in rows) + ")"},
                              ensure_ascii=False)
        src = rows[0]
        if store.get_animation(persona_id, n, current) is not None:
            return json.dumps({"error": f"'{n}' already exists on the "
                              "current model"}, ensure_ascii=False)
        doc = {"name": src["name"], "description": src["description"],
               "duration_s": src["duration_s"], "loop": src["loop"],
               "ease": src["ease"], "keyframes": src["keyframes"]}
        try:
            clean, notes = _animations.validate_animation(doc)
        except ValueError as exc:   # source predates today's validator
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        status = "kept" if auto_keep() else "draft"
        row = store.add_animation(persona_id, current, clean, status=status)
        if row is None:
            return json.dumps({"error": f"'{n}' already exists on the "
                              "current model"}, ensure_ascii=False)
        publish_changed(current)
        out = {"ok": True, "name": row["name"], "status": row["status"],
               "from_model": src["model_sha256"],
               "note": "copied onto this model and re-checked; preview it "
                       "with the Animations page or after keep, tag it [act:"
                       + row["name"] + "]"}
        if notes:
            out["clamped"] = notes
        return json.dumps(out, ensure_ascii=False)

    def label_of(verb):
        return lambda args: f"{verb} {(str(args.get('name') or '')).strip()}"

    doc_desc = _animation_doc_description()
    name_prop = NAME_PROP
    specs = [
        ToolSpec(name="create_animation", display="create_animation",
                 description=ANIMATION_INTROS["create_animation"]
                             + ("If generate_animation is offered, prefer "
                                "IT for invent/make-up asks (real generated "
                                "motion); use create_animation only for "
                                "simple pose-authored moves. " if motion_on
                                else "")
                             + doc_desc,
                 parameters=ANIMATION_PARAMS["create_animation"],
                 source="hub", risk="act", run=run_create,
                 label=lambda args: "invent a move"),
        ToolSpec(name="generate_animation", display="generate_animation",
                 description=ANIMATION_INTROS["generate_animation"],
                 parameters=ANIMATION_PARAMS["generate_animation"],
                 source="hub", risk="act", run=run_generate,
                 label=lambda args: "generate a move",
                 available=motion_on),
        ToolSpec(name="keep_animation", display="keep_animation",
                 description=ANIMATION_INTROS["keep_animation"],
                 parameters=ANIMATION_PARAMS["keep_animation"],
                 source="hub", risk="act", run=run_keep,
                 label=label_of("keep")),
        ToolSpec(name="delete_animation", display="delete_animation",
                 description=ANIMATION_INTROS["delete_animation"],
                 parameters=ANIMATION_PARAMS["delete_animation"],
                 source="hub", risk="danger", run=run_delete,
                 label=label_of("delete"),
                 permission_default="ask"),
        ToolSpec(name="list_animations", display="list_animations",
                 description=ANIMATION_INTROS["list_animations"],
                 parameters=ANIMATION_PARAMS["list_animations"],
                 source="hub", risk="read", run=run_list,
                 label=lambda args: "list animations"),
        ToolSpec(name="adapt_animation", display="adapt_animation",
                 description=ANIMATION_INTROS["adapt_animation"],
                 parameters=ANIMATION_PARAMS["adapt_animation"],
                 source="hub", risk="act", run=run_adapt,
                 label=label_of("adapt")),
    ]
    return specs
