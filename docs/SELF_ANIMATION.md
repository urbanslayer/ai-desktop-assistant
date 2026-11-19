# She makes her own animations (BACKLOG item 6) — contract

Status: **started 2026-11-11 (owner: "when 7 is completed and tested, implement 6 over night").** Round A6 builds
tier 1, **LLM-authored keyframes**, on the pose layer from item 7 (`client/js/pose.js`). Tier 2 (text-to-motion
models on eve: MoMask / T2M-GPT / MotionGPT / HY-Motion → VRMA) stays **plan only**.

## What the owner gets

- "Make up a little victory dance" / "invent a curtsy" → she calls `create_animation`. The hub validates and clamps
  her keyframes, saves them as a **draft**, and she **performs it right away as a preview**, then asks whether to
  keep it. "Keep it" → `keep_animation`. "No" / "delete it" → `delete_animation`.
- Kept animations play later like the built-ins: she can use `[act:victory_dance]` in replies, or the owner asks
  "do your curtsy". **Drafts play on request** (2026-11 fix, see "Drafts are playable on request" below): the
  prompt lists them separately and asks for them by name words — but never offers them spontaneously.
- **Per avatar:** animations belong to a persona **and** the avatar model they were made on (sha256 of the persona's
  VRM file, computed by the hub). Switching model shows only that model's set. `adapt_animation(name, from_model)`
  copies one from another model of the same persona (humanoid normalized bones → same keyframes, re-clamped).
- Web page: **Animations** section per persona: list (name, description, duration, model, draft/kept, created),
  Preview (plays it on the desktop), Rename, Delete, Keep. Setting `animations.auto_keep` (default **false**).
- She can't overwrite built-ins: names of built-in gestures (`client/js/gestures.js`), VRMA clips and action
  tags are reserved.

## Keyframe format (the seam — both children use it literally)

```json
{
  "name": "victory_dance",            // ^[a-z][a-z0-9_]{1,31}$, not reserved
  "description": "both fists up, little hop",
  "duration_s": 2.4,                  // 0.4 .. 8.0
  "loop": false,
  "ease": "smooth",                   // smooth | linear
  "keyframes": [                      // 2 .. 24, t strictly increasing, first t=0, last t=duration_s
    { "t": 0.0, "bones": {}, "expression": {} },
    { "t": 0.6, "bones": { "leftUpperArm": [0, 0, 70], "rightUpperArm": [0, 0, -70],
                           "leftLowerArm": [0, -90, 0] },
      "expression": { "happy": 0.8 }, "hips_y": 0.04 },
    { "t": 2.4, "bones": {}, "expression": {} }
  ]
}
```

- `bones`: humanoid bone name → **Euler degrees `[x, y, z]`, XYZ order, local, relative to the rest pose of the
  normalized humanoid bone** (three-vrm 3 normalized rig). Bone local **axis signs are rig-specific** — they are NOT
  identical between avatars (see the measured convention table below; the live model and the QA sample avatar are
  axis-mirrored on several bones).
- **Hold semantics (2026-11 revision — replaces "missing = rest"):** a bone / expression / `hips_y` value **missing
  from a keyframe interpolates** between the nearest keyframes where that track IS specified (linear in time), and
  the FIRST/LAST keyframes act as implicit rest/0 anchors when the track is absent there — animations still start and
  end at rest via the existing 0.25 s blend. You no longer need to re-key a bone on every key where it should hold a
  pose. `validate_animation` **expands every mentioned track into explicit per-key values at save time**
  (`fill_keyframe_holds`), so stored docs are unambiguous and even an old "missing = rest" player renders the same
  move (hub-normalise-at-save chosen over sampler parity because stored docs then need no semantics version flag at
  all); `client/js/keyframes.js` `holdFillKeyframes()` implements the identical fill defensively for cached /
  hand-written / fixture docs, and `client/js/fixtures/animation_hold_golden.json` is the parity fixture both sides
  test against (`hub/animations.py` fill output == fixture == page fill).
  Stored pre-revision rows are migrated **automatically on hub startup** (`migrate_hold_semantics`; idempotent;
  logs `hold-semantics keyframe migration rewrote N animation row(s)`).
- Allowed bones: `hips, spine, chest, upperChest, head, leftShoulder, rightShoulder, leftUpperArm, rightUpperArm,
  leftLowerArm, rightLowerArm, leftHand, rightHand, leftUpperLeg, rightUpperLeg, leftLowerLeg, rightLowerLeg,
  leftFoot, rightFoot` plus finger bones (`leftThumbProximal` … `rightLittleDistal`). **`neck` is not allowed**
  (Furina garment skinning, docs/BODY.md); `spine`/`chest`/`upperChest` are limited to ±15° per axis; `head` ±40°.
- **Bone conventions (⚠ measured 2026-11 — see "Measured pose cookbook" below):** VRM bone local axes are
  **rig-specific**, not standardised. The **live-model convention (Furina)**: `leftUpperArm`/`rightUpperArm`
  **Z raises the arm out to the side** (left −Z, right +Z; |z|≈70 ≈ out to the side, 100+ = overhead V),
  **Y swings it front/back** (−=forward), X ≈ twist (near no-op). The old doc said "left +Z raises the left
  arm" — that was measured on the **sample avatar**, whose arm/head/spine axes are **mirrored** vs Furina.
  Keyframe numbers are per-model assets (`animations.model_sha256`), so the cookbook is authored against the
  live rig and the table below records both rigs' signs.
- `expression`: VRM expression name (`happy, angry, sad, relaxed, surprised, aa, ih, ou, ee, oh, blink`) → 0..1.
- `hips_y`: optional vertical hip offset in metres, −0.25 .. 0.15 (a hop or a curtsy dip). Measured (2026-11):
  the player **translates the whole body** by the offset — with no leg bone keyed the feet ride with it and
  **leave the ground** (≈36 px of lift per 0.1 m at the QA capture zoom, airborne confirmed on both probe
  rigs), so a hop is visible without touching legs (this is the chosen hop behavior). There is no
  feet-pinned mode: keying legs only adds knee bends on top (keep `hips_y` near 0 for a planted crouch).
- Limits: the hub owns `hub/animation_limits.json` (per-bone min/max degrees per axis, matching the page's
  `pose.js` grab/joint limits) and **clamps** out-of-range values and **rejects** structural errors (bad name,
  reserved name, keyframe count/timing, unknown bone, `neck`) with a message the model can act on.
  The page clamps again on playback (defence in depth).

## Measured pose cookbook

> Renders of the owner's Furina model (third-party VRM, licence unknown) are kept out of the public repo; the sample-avatar renders in `docs/evidence/` are published.
 (2026-11, headless on both rigs)

Method: `client/tools/capture_frames.py custom … --gaze 0,0` on 3 s probe animations holding one bone at a
time, then **objective world-space deltas** from each frame's `bones`/`metrics` (hand/head/foot positions vs
the rest baseline; `eyesWorld` for head roll) plus vision confirmation on the contact sheets. Evidence PNGs:
`docs/evidence/pose_measured_*.png` (generated from `client/tools/probe_evidence/` probe runs; labels give
the exact keyed values). Rest pose = **arms at sides** (`{}`), not T-pose, on both rigs. Signs are for
`[X, Y, Z]` Euler degrees, local, from rest; "Furina" = the live model, "sample" = the QA sample avatar.

| Motion | Furina (LIVE) | sample avatar | Evidence |
| --- | --- | --- | --- |
| `upperArm` Z | **L −Z / R +Z raises the arm out to the side** (70 ≈ horizontal T, 100–110 overhead V); opposite sign crosses the arm over the body | **mirrored** (L +Z / R −Z raise) | Furina render (not published), `pose_measured_sample_arms.png` |
| `upperArm` Y | **− swings the arm FORWARD**, + swings back (both signs lift the hand slightly as the arm swings on its cone) | behaves differently (mixed swing+abduction); prefer Z moves on sample | world deltas (hands z ∓0.35 m at ±60°) |
| `upperArm` X | twist along the arm — near no-op on the hand (<0.01 m at 60°) | same (negligible) | both probe runs |
| `lowerArm` (elbow) | **hinge = Y: −75…−90 flexes the forearm FORWARD/up** (hand rises ~0.15–0.2 m, forward ~0.16 m); + swings it back; Z = small sideways swing (avoid); X = twist | **same sign** (Y− forward confirmed: hand z +0.22 at Y−60) | Furina render (not published) |
| `shoulder` | decorative: ±10–15 shifts the shoulder line slightly (L Z+ pulls the arm slightly inward) | same | probe run |
| `spine` / `upperChest` Z | **lean sideways: +Z leans to HER LEFT** (eyes shift +x); **sway = spine Z ±8…12 plus upperChest Z ±5…8 SAME sign**, alternate sign per key | Z lean works; direction mirrored (lean-right for +Z) | Furina render (not published) (spine rows) |
| `chest` | **no-op on the live rig — the VRM has no Chest bone; use spine + upperChest** | works | world probe (zero delta) |
| `spine` X | + leans BACK (eyes −z); − leans forward | **mirrored** (+ leans forward) | `pose_measured_sample_head.png` |
| `head` X | **+ = look UP (chin up), − = nod down** | **mirrored** (+ = nod) | Furina render (not published) vs `pose_measured_sample_head.png` |
| `head` Y | turn left/right (either sign turns) | either sign turns | same sheets |
| `head` Z | **tilt: Z+ tilts to HER RIGHT, Z− to her left** (ear toward shoulder — the "tilt to the music" axis) | mirrored (+ tilts her left) | Furina render (not published), `pose_measured_sample_roll.png` |
| `upperLeg` X | + swings knee/leg FORWARD (foot +z 0.35 m at +60°); − swings back | same (foot forward at +60°) | Furina render (not published) |
| `lowerLeg` X | **− is the natural knee bend (heel toward glutes)**; + raises the shin forward (kick) | **mirrored** (+ bends naturally) | same sheet |
| `hips_y` | translates the WHOLE body: +0.05…0.15 lifts the feet off the ground (≈36 px / 0.1 m airborne); − dips/sinks. The player now bends the legs **automatically**: `hips_y` < 0 → planted knees (feet stay put), `hips_y` > 0 → airborne tuck; explicitly keyed leg bones always win, but a hop needs **no leg keys** | same | Furina render (not published) |

Reference poses (live rig — exact numbers, each verified by capture; mirror L/R pairs as shown):

- **Arms at sides (rest):** `{}`. Not a T-pose.
- **Arms straight out (T):** `leftUpperArm [0,0,-70]`, `rightUpperArm [0,0,70]`.
- **V overhead:** `leftUpperArm [0,0,-100]`, `rightUpperArm [0,0,100]` (add `leftLowerArm/rightLowerArm
  [0,0,∓10]` to keep the arms straight-looking; clear the shoulder around t=0.6 with ±30 first for a smooth
  wind-up).
- **Hands on hips (waist-height guard):** `leftUpperArm [0,0,-20]` + `leftLowerArm [0,-80,20]`,
  `rightUpperArm [0,0,20]` + `rightLowerArm [0,-80,-20]` — hands land at waist height in front of the hips;
  on a straight-elbow rest rig they don't clasp the hip exactly (verified: hands Δy +0.15 m, Δz +0.16 m).
- **One arm waving overhead:** `rightUpperArm [0,0,95]` to raise (right = +Z on the live rig),
  `rightLowerArm [0,-60,0]` brings the forearm forward-up next to the head, then oscillate
  `rightLowerArm` Y between −40 and −90 across keys (or ±12° on upperArm Z for a wider wave).
- **Side-to-side sway:** spine `Z ±10` + upperChest `Z ±7` **same sign**, one sign per key, alternating;
  NOT the Y axis (Y is a waist twist).
- **Head tilt to the music:** `head Z ±12` matching (or countering) the sway sign — Z is the tilt axis,
  X is the nod, Y is the turn.
- **Hop / jump:** the player bends the legs for you (planted knees when `hips_y` < 0, tuck when airborne) —
  **never key leg bones for a hop**. Author only `hips_y`: crouch −0.08 over ~0.2 s (hold ~0.1 s) → apex
  +0.12…0.15 ~0.3 s after leaving the ground → touchdown 0 → landing dip −0.05 for ~0.2 s → 0
  (~1.4–1.6 s total). Add `head X -6` on the crouch and arms swinging Y− on the rise for weight. For a
  held crouch without a jump keep `hips_y` ≤ 0 the whole time.

### Proof: spotlight_twirl on the live model (Furina)

The owner's saved `spotlight_twirl` ("arms in a V, sway, head tilt, hop") rendered as "arms pointing out
from the elbows and nothing else" for three compounding reasons: the old missing=rest semantics snapped
lowerArm/shoulder/spine back to rest on every intermediate key; the sway was keyed on spine/head **Y**
(twist/turn) instead of **Z**; and the raise pair used the sample-avatar signs, which are **mirrored** on
Furina, so her "V" crossed the arms inward. Renders (headless Furina, ~8–12 timestamps each, ground line
drawn in red):

- `spotlight_as_stored` render (not published) — the stored doc rendered under old rest-fill semantics:
  arms inward/crossed mid-move, no sway, no tilt.
- `spotlight_renormalised` render (not published) — same key values after the hub's hold-fill expansion
  (`holdFillKeyframes`/`fill_keyframe_holds`): limbs hold between keys and the wind-up swing reads,
  but the axis/sign errors remain (still no V, sway is a twist).
- `spotlight_corrected` render (not published) — re-authored from the owner's description with the cookbook
  (V = L −100/R +100, sway = spine+upperChest Z ±10/7 alternating, tilt = head Z ±12, hop = hips_y
  −0.03→+0.14→−0.03 with a knee-steer): V overhead at t≈0.8–1.6, visible lean both ways, ear-to-shoulder
  tilt following the sway, and a hop whose airborne frame lifts the boot soles ~40 px off the ground line
  (raw lowest-ink row 620 vs planted 657–670), with crouch before and compression on landing.
- `spotlight_arm_lift_compare` render (not published) — as-stored vs renormalised at equal doc times (arm
  elevation difference from hold semantics alone).

All four stored live drafts (`cheeky_swayer`, `curtsey_twirl`, `hat_tip_hop`, `spotlight_twirl`) are
sparse and get rewritten to explicit per-key values by `migrate_hold_semantics` **automatically at hub
startup** (idempotent; logs the row count).

## Seams

### Hub (owned by A6-hub)

- `GET /api/personas/{id}/animations?model=current|all&status=kept|draft|all` → `{model_sha256, animations:[{id,
  name, description, duration_s, loop, ease, keyframes, status, model_sha256, created_at, updated_at}]}`.
  Default `model=current&status=all`.
- `POST /api/personas/{id}/animations` (create; body = keyframe object; returns the saved, clamped object plus
  `clamped: [..notes..]`), `PUT /api/personas/{id}/animations/{name}` (rename/description/keep:
  `{name?, description?, status?: "kept"}`), `DELETE /api/personas/{id}/animations/{name}`,
  `POST /api/personas/{id}/animations/{name}/preview` (publishes a play action to clients).
- Event on the existing hub event channel: `animations_changed {persona_id, model_sha256}`.
- Tools: `create_animation(animation)`, `keep_animation(name)`, `delete_animation(name)`, `list_animations()`,
  `adapt_animation(name, from_model?)`. create → saved as draft (or kept if `auto_keep`) and the reply carries the
  play action `{type:"gesture", name, custom:true, preview:true}`.
- Action tags: `hub/body.py` accepts `[act:<name>]` for this persona's **playable** animations on the current
  model (kept + draft — a draft only plays when asked, see "Drafts are playable on request") and
  emits `{type:"gesture", name, custom:true}`; unknown names are still dropped.

### Desktop + page (owned by A6-page)

- The desktop fetches the active persona's animations for the current model (status kept + drafts) on startup,
  persona switch and `animations_changed`, and serves them to the page at **`GET /custom-animations.json`**
  (riko/viewer.py) as `{animations:[...]}`. The page reloads it on bridge command `custom-animations:reload`.
- Page: `client/js/keyframes.js` (new, pure): sample(anim, t) → per-bone quaternions (slerp between keys; `smooth` =
  cubic ease in/out per segment), expression weights, hips_y; blend in/out 0.25 s; clamps with pose limits. It is
  applied through the **pose layer** (`pose.js` — add an additive API such as `pose.playKeyframes(anim)` /
  `pose.stopKeyframes()`), after motion/director, before `vrm.update()`. While a custom animation plays, idle
  gestures and walking pause, gaze stays on (head bone only), a limb grab or sit **interrupts** it cleanly.
- `applyAction({type:"gesture", custom:true, name})` plays it from the loaded set; unknown name → no-op + console
  warning.

## Ownership (round A6)

| Path | Owner |
|---|---|
| `hub/animations.py` (new), `hub/animation_limits.json` (new), `hub/server.py` (routes, event, store schema bump), `hub/store.py`, `hub/body.py` (custom action tags), `hub/tools/*` (tools + prompt line), `hub/static/index.html` (Animations section), `docs/API.md`, `docs/TOOLS.md`, hub tests | **A6-hub** |
| `client/js/keyframes.js` (new) + test, `client/js/pose.js` (additive API only), `client/index.html`, `client/tools/capture_frames.py` (scenario `custom`), `riko/viewer.py` (`/custom-animations.json`), `desktop.py` + `riko/session.py`/hub client (fetch, cache, reload on event/persona switch), desktop tests | **A6-page** |
| `docs/SELF_ANIMATION.md`, `docs/BACKLOG.md` | reviewer only |

Shared test fixture: `tests/fixtures/animation_victory.json` — **A6-hub creates it** (a valid animation in the format
above); A6-page creates its own copy at `client/js/fixtures/animation_victory.json` (no shared file).

## Reply-action wiring (live bug fix, 2026-11)

A keyframe animation is only playable from a hub reply when the director knows its name:
`director.say()` validates reply actions against `director.gestures` BEFORE the page's `applyAction`
custom branch can play it. `setCustomAnimations` therefore registers every validated animation with
`director.library({name: {loop, duration_s}})` (same seam the `.vrma` drop-ins use), and the `gesture`
branch of `applyAction` additionally checks `customAnims` (director replays actions on emotion change
without the `custom` flag); `gesture_stop` ends a looping custom animation. Regression: the
`cheeky_swayer` case in `client/js/director.test.js` (unknown-action warning must stay silent) and the
`custom_say` capture scenario (`capture_frames.py custom_say <out> <secs>`: a queued `say` event whose
`actions[0].name` names the served animation; the `custom-gate` lines must PASS and the event-driven
kfwatch frames must show a real mid-pose).

## Tool-made animations + the same-turn preview race (live bug fix, 2026-11)

Second live failure: she invented `curtsey_twirl` with `create_animation`, replied "shall I keep
it?", and the page logged `[director] unknown action 'curtsey_twirl' — ignored` anyway. Two causes:

1. **The tools never published `animations_changed`.** Only the HTTP animation routes did, so the
   desktop chain (`_on_animations_changed` -> `refresh_custom_animations` ->
   `/custom-animations.json` cache -> page reload) never learned about tool-created dances.
   `build_animation_specs` now takes the hub `events` bus and publishes
   `animations_changed {persona_id, model_sha256}` after every successful
   create/keep/delete/adapt mutation (failed mutations publish nothing).
2. **The reply races the refresh.** The preview play action ships in the same reply as the tool
   call — seconds before the async refresh can land. The preview action is now self-contained: the
   hub attaches the validated animation JSON inline (`{type:'gesture', custom:true, name,
   preview:true, animation:{…}}`, capped at 32 KB via `animation_tools.inline_animation_doc`;
   oversized docs ride the refresh path only). The page registers inline copies
   (`registerInlineAnimations` in `client/js/inline_anim.js`: `validateAnimation` ->
   `customAnims` -> `director.library`) BEFORE calling `director.say()`, so the name validates and
   the dance plays this same turn. A status `draft` is perfectly playable as a preview; only
   `kept` animations are offered for later `[act:]` tags (the contract is unchanged).
   Safety net: `Director` gained an `onUnknownAction` hook — when `say()` would still drop an
   unknown name the page runs one `loadCustomAnimations()` and plays the name if it appears
   within ~2 s (covers a kept animation referenced later while the cache lags).

Regression: `test_tool_mutations_publish_animations_changed` (+ bus-crash and size-cap cases), the
updated `test_chat_turn_create_animation_reply_carries_preview` (inline `animation` field +
`animations_changed` on `/api/events`), `client/js/inline_anim.test.js` (say with an inline custom
animation plays with zero unknown-action warnings; hook fires exactly when the name is unknown),
and the `custom_say_inline` capture scenario (`capture_frames.py custom_say_inline <out> <secs>`:
`/custom-animations.json` serves an EMPTY list — the animation exists only inline on the reply
action — and the `custom-gate` lines must still PASS mid-pose).

## The web Animations tab's Preview button (2026-11)

`POST /api/personas/{id}/animations/{name}/preview` publishes an `action` event
(`{persona_id, emotion:null, actions:[<preview action + inline animation>]}`) on the same event
channel chat replies ride. The desktop's events follower (`riko/session.py` `_on_hub_event`)
handles kind `action` for the ACTIVE persona only (dedupe on the event's `seq`+`time` against a
ring replay, same style as the timer handlers) and forwards `actions` to the avatar page as an
**actions-only page event** `{type:'actions', actions}` — the page handler registers the inline
copies BEFORE `director.say()` validates the names (identical ordering to a `say` carrying
actions) and schedules them with an empty line, so the dance plays immediately with NO bubble
and NO voice. The preview route answers `{ok, delivered}` honestly: `delivered:false,
reason:"no desktop online"` when no registered desktop client is online (still 200 — the event
is published for any other live-events follower), and the web page says
"Riko's desktop app isn't connected" instead of pretending it played.
Regression: the desktop tests (`test_action_preview_*` in `tests/test_custom_animations.py`),
the preview-delivery assertions in `test_animations_routes_crud_event_and_preview`, and the
`actions_preview_inline` capture scenario (`capture_frames.py actions_preview_inline <out> <secs>`:
actions-only event, EMPTY custom list, keyframe-gated shots must PASS with zero
"unknown action" console warnings).

## Hops bend the legs (2026-11, owner request) — contract

Owner report: her hop/jump (e.g. the saved `victory_leap`, which keys `hips_y` only) rises and lands with
**straight legs**. Owner wants a real jump: crouch, push off, legs tucked in the air, knees absorbing the landing.

**Reference (measured from the owner's recording of a jump in his VRM viewer, 60 fps, 4 jumps, all
consistent; H = standing height):** crouch: head drops 14 % H over 0.20 s, held ~0.4 s, push-off 0.10 s →
airborne 0.55 s, apex at +0.32 s; at the apex the feet have risen 46 % H but the head only 28 % H, i.e. the
legs are **tucked by ~17 % H (knee flex ≈ 100°)** → feet touch down while the body is still descending, head
sinks to 9 % H below standing within 0.2 s (landing crouch), held 0.25 s, recovers in 0.25 s.

**Design (owner decision: legs bend automatically; she should never have to key legs for a hop):**
- **Page / player (`client/js/pose.js` keyframe layer, solver in a new pure `client/js/legs.js`):** whenever a
  keyframe animation drives `hips_y` and the doc does **not** key a given leg bone, the player derives that
  bone from `hips_y` every frame (explicitly keyed leg bones always win):
  - `hips_y < 0` (crouch / landing): **feet planted** — two-leg IK keeps each foot at its rest world position
    (≤ 1 cm vertical, ≤ 2 cm horizontal drift) while the hips sink; knees bend forward (pole = character
    forward), thighs flex forward, feet stay flat. Leg lengths and the rest hip-to-ankle distance come from the
    attached rig (works on VRM 0.x and 1.0, sample avatar and the owner's model; null-guard missing bones).
    Clamp to `KEYFRAME_LIMITS`; if the dip is deeper than the legs can bend, bend to the limit and let the
    feet sink rather than over-rotate.
  - `hips_y > 0` (airborne): feet ride with the body as today **plus a tuck**: knee flex rises smoothly with
    height to ≈ 95° at `hips_y ≥ 0.10`, thigh forward ≈ 0.3 × knee, foot points ≈ 15°; left/right may differ by
    ~10 % so it doesn't look mechanical. The tuck must ease in/out with no pop at `hips_y = 0` (both branches
    agree at 0 = rest).
  - Blend with the same in/out envelope as other keyed bones; legs written by this go into `k.bones` so the
    final frame restores them exactly; no change to animations without `hips_y`.
- **Hub (`hub/tools/animation_tools.py` cookbook text, `hub/animations.py` lint, this doc's cookbook row):**
  the hop recipe teaches the timing above in `hips_y` terms and says **don't key legs**: anticipation
  `hips_y −0.08` over ~0.2 s (hold ~0.1 s) → apex `+0.12…0.15` ~0.3 s after leaving the ground → touchdown
  `0` → landing dip `−0.05` for ~0.2 s → `0` (≈ 1.4–1.6 s total). Lint hint when a hop/jump/leap/bounce
  description has a rise ≥ 0.05 but no dip ≤ −0.05 before it (anticipation) or none after it (landing).
- **Acceptance (measured, both rigs: `character_files/sample_avatar.vrm` and the owner's ACTIVE avatar fetched
  to `$TMPDIR`):** a hop doc following the recipe, captured headless with `capture_frames.py custom`, printing
  per-frame knee flex (deg), thigh flex, foot world y vs ground and foot xz drift:
  crouch key: knee flex 50–110°, feet within 1 cm of the ground, xz drift ≤ 2 cm; apex: knee 70–110°,
  feet clearly airborne; landing key: knee 30–80°, feet planted as above; rest keys: legs at rest (≤ 1°).
  The saved-style legacy doc (`victory_leap` numbers: `hips_y` −0.03/0.12/−0.02/0.02/0.06/0.1/−0.02, no legs)
  must also bend (no straight-legged airborne frame). Contact sheet of the **sample avatar only** in
  `docs/evidence/`; owner-model numbers in the report only (third-party model renders stay out of the repo).
- **Implementation notes (2026-11):** solver `client/js/legs.js` (pure, world-space, no three import); the
  keyframe layer roots the planted chain on the LIVE hip joint so life-layer hip sway cannot drift the
  "planted" foot, blends the foot target passive→pinned over the first cm of dip, and leans the ankle 8 mm
  back as the crouch sets in (heels forward) so long-legged rigs clear the 50° crouch gate inside the 2 cm
  drift budget. Bone writes PRE-MULTIPLY the rest world quaternion (the rig rule). Measurement:
  `legQA`/`autoLegs` in `rikoMeasure.keyframeQA`, doc-time shots via `capture_frames.py --kftime`
  (page `?kftime=`), fixture `client/js/fixtures/animation_hop_legs_qa.json`, sheet
  `docs/evidence/hop_legs_sample.png`.
- **Landing cushion (2026-11 follow-up):** a doc whose `hips_y` dips only shallowly (or not at all) after a
  rise used to land on nearly-straight legs because the planted IK only bends UNDER the ground line. The
  player now writes `hipsEff = max(hips_y − c(t), −0.14)` (`landingCushion`/`landingTouchdowns`/`landingEff`
  in `client/js/legs.js`), where touchdown is where the 120 Hz-sampled doc curve DESCENDS through
  `crossY = 0.01` after peaking ≥ `riseMin = 0.05`, and `c(t)` ramps 0 → `cushion = 0.09` over
  [td − `cushionPre = 0.25`, td + `cushionRise = 0.12`] and decays back to 0 by td + `cushionHold = 0.45`
  (max over overlapping windows). All pure functions of DOCUMENT time — no playback state, seek/QA-safe.
  The sink is rate-limited to `cushionSinkPerFrame = 0.004` m per 60 fps frame (the knee near full
  extension sits on an acos cliff); the rise is uncapped on purpose. Docs with no airborne rise have
  `c ≡ 0`, so their hips offset is byte-identical to the doc curve. Planted-knee pole rule: knees track
  character-forward with a `poleSplayDeg = 12.5°` OUTWARD splay; the rest-knee perpendicular is only used
  when it is a REAL rest bend (magnitude > `poleRestMinFrac = 3 %` of the thigh — a straight leg's
  perpendicular is matrix noise whose direction is arbitrary) AND it clearly points forward within a
  natural turn-out (`dot(perp, forward) > poleFwdDot = 0.94`) so a knock-kneed rest rig cannot bend its
  shins into an X. QA: `rikoMeasure.keyframeQA` exports `hipsEff` (the exact effective target the
  player wrote) plus `hipsDoc`; the `capture_frames.py custom` hips gate compares the measured offset
  against `hipsEff × blend` (±0.011) and independently asserts `hipsEff == hipsDoc` for docs without a
  touchdown. Verify with `--kftime` shots (see Acceptance above).

- **Anticipation crouch, lean, and the backwards-leg root cause (2026-11 follow-up):** the first crouch-to-jump
  build intermittently bent her legs BACKWARDS on the owner's rig. Root cause (measured): the airborne tuck
  drove the shin from a nearly-vertical thigh (`thighFrac` 0.30) so the foot swung up to 35 cm BEHIND the knee,
  and the landing cushion / take-off release moved `hipsEff` 20–60 mm in one frame, which the planted two-bone
  IK answered with the knee BEHIND the hip-ankle line on rigs whose rest axes differ. Fixes:
  - the tuck now LEADS WITH THE THIGH (`thighFrac` 0.55: a 95° tuck = thigh +52° / shin −43°), keeping the knee
    in front of the hip-ankle line at every height;
  - a stateless doc-time ANTICIPATION CROUCH: `hopTakeoffs` finds each ascending rise ≥ `riseMin` on the
    120 Hz doc grid, sizes the dip from the rig's own leg lengths (law of cosines to ≈ 95° knee, capped
    0.26 m, floored −0.30 m) and ramps/holds/springs it BEFORE the take-off — the hop now reads as a jump
    even in silhouette (owner: the old −0.08 dip "didn't read as a crouch");
  - the crouch BODY LEAN (`_autoTorso`): spine pitches forward and unkeyed upper arms swing back, envelope =
    anticipation depth, inside the ±15° spine rule of docs/BODY.md;
  - `hipsEff` rise AND fall are budgeted in KNEE space (`kneeCap`/`kneeFallCap` ≤ 5° flex per 120 Hz sample)
    with proportional catch-up above the release band, so neither the crouch release nor flight tracking
    pops the planted knee at the ground line.
  **Gates** (`capture_frames.py custom`, per frame while `hipsEff` is active): `kneeFwdM ≥ 0` (knee in front
  of the hip-ankle line, signed on the rig's own `worldForward` — a mirrored rig reads the same sign),
  `thighPitchFwdDeg ≥ −2`, `spinePitchFwdDeg ≥ −2` while crouched, plus the existing planted-foot bounds
  (≤ 1 cm vertical, ≤ 2 cm xz drift) and knee-flex windows. Captured green on the sample avatar,
  Furina and the owner's active model (`final/*_hop`, sheet `docs/evidence/hop_legs_sample.png`).

- **Same-side sideways knees, the measured-frame fix (2026-11 follow-up, live bug):** on the owner's live
  rig the hop bent BOTH knees toward the SAME side (her right) — a pole rotated ~90° about vertical, not
  bow-legged splay. Root cause (measured headless, pre-fix metrics commit): the leg landmarks used to
  measure character forward were resolved through `motion._node` only — a cache that holds just the
  MOTION_BONES set — so eyes/toes came back null on the live rig, `forwardSrc` silently degraded to the
  scene-quaternion fallback, and that scene +z was the WRONG facing (her toes/eyes measure the opposite
  way). Every hop pole (crouch/tuck/landing) was then built from a forward that was ~90–180° off her real
  facing, and the old `kneeFwdM` gate dotted the offset against the SAME wrong forward, so the sideways
  fold read as "forward" and passed (pre-fix crouch measured 0.25 m of knee offset pointing 90° off).
  Fixes, in one shared source of truth:
  - landmark resolution falls through `motion._node` → `vrm.humanoid.getNormalizedBoneNode` and tries the
    alternative bone spellings (`leftToes`/`toeLeft`/`leftToe`, `leftEye`/`eyeLeft`), so `forwardSrc`
    reads `toes`/`eyes` — never the fallback — on every real export (VRM0 and VRM1);
  - the hop/crouch/tuck/landing path takes forward from the SAME measured rig frame as the limb grabs
    (`_rigFrame().fwd`, attach-time toes/eyes landmarks via `measureFrontWorld`), and the sagittal hinge
    axis from the same vector — the scene quaternion is only a last resort;
  - leg bone writes are TWIST-LOCKED absolute orientations (`quatFromFrames` maps the rest anatomical
    frame onto the solved direction + solve pole) instead of minimal-arc direction-only rotations, which
    left bone roll — and therefore the knee bend plane — under-determined; solve QA exports `twistDeg`
    (reads 0 on all rigs);
  - the planted rest-perp pole is trusted only for a real forward rest bend (see the pole rule above) —
    on straight-legged rigs its noise pole swung the bend plane 12°→27° between crouch and landing;
  - `_writeAutoLeg` clamps on the CANONICAL Euler branch (`clampRelEuler(rel, lim, [0, 0, 0])`), the same
    decomposition the QA harness re-checks, so twist-locked knees (>90° hinge) cannot land on an alt
    branch and flicker against the limit-box gate.
  **New QA (independent of the code's own forward):** `legQA` per side now exports `kneeLatM` (knee
  offset from the hip-ankle line along the rig's measured right axis), `kneePlaneDevDeg` (bend-plane
  angle from sagittal), `thighTwistDeg`, `hipWorld`/`kneeWorld`/`footWorld`, and `bodyQA.landmarks`
  (attach-time toes/eyes snapshot). The `capture_frames.py custom` gate re-derives forward INDEPENDENTLY
  from those landmarks (`forwardSrc` cross-check + `{side}-knee-forward-independent`, recomputed from
  live world hip/knee/ankle against the landmark forward), and adds `{side}-bend-plane<=15deg` while
  knee flex > 60° (deep-flex regime; at shallow flexion the offset angle reads the rig's legitimate rest
  turn-out) and a splay-aware `{side}-knee-lateral` magnitude cap (max(12 %, 35 %·sin(flex)) of the
  thigh — the designed 12.5° splay reaches ~65 mm at full crouch; the 90° pole error puts 25–30 cm
  sideways). Node regressions: `client/js/pose_hoplegs.test.js` runs the hop on rigs facing +z AND −z
  (scene yawed; landmarks say the truth) and asserts the hop-added knee offset stays within 15° of
  sagittal and solve twist ≤ 10° on every deep frame.
  **Acceptance (live config, `--desktop --headroom 160 --size 561x1068 --scale 1.335`, front + 90° side
  per rig, all three rigs):** `forwardSrc='toes'` everywhere; every frame with flex > 15° has knee
  FORWARD off the hip-ankle line (worst +0.130 m; 0 backward/sideways frames on all rigs); deep-flex
  bend plane ≤ 14.4° (= the designed splay); solve `twistDeg = 0`, live `thighTwistDeg ≤ 19` (rig rest
  roll). Crouch knee ~93° forward, apex tuck forward, landing absorb forward. Grab re-check after the
  shared-code change: front up-drag PASS (limit clamp), side forward-drag PASS (reach clamp, lands on
  the clamped point), circular `cir` park PASS (hand within 8 px of cursor). Sheets:
  `docs/evidence/hop_live_sample_front.png` / `hop_live_sample_side.png` (sample rig only; owner-model
  sheets in the task report).

## Drafts are playable on request (2026-11 live bug fix) — contract

Owner report: "can you try a little hop for me, please?" with `simple_hop` a **draft**
answered "*does the simple hop — little crouch, spring off the ground, soft landing*
There we go…" with `actions: []` — she role-played the move and the TTS read the stage
direction aloud. Cause: kept-only visibility. `hub/server.py` fed only `status="kept"`
names to `body_prompt`/`parse_actions`, and the asked-for fallback (`body.detect_action_request`)
only knew built-in verbs.

Contract now (docs/BODY.md §3/§5 apply unchanged):

- **Playable set** = every animation of the persona on the model the clients wear
  (kept **and** draft), in `Store.list_animations` order — kept first, then drafts,
  newest first. `[act:<name>]`, bare `[name]` and `[action:<name>]` tags resolve
  against this set, server side. The desktop already caches drafts
  (`riko/hub_client.py persona_animations` requests `status=all`) and
  `setCustomAnimations` registers everything served, so the page plays any served
  name regardless of status — no client change.
- **Consent flow unchanged**: the prompt lists kept moves as the repertoire
  ("Your custom moves (animations you made): …") and drafts in a separate line —
  "Drafts you made, not kept yet: … — NOT part of your repertoire; play one with
  [act:<name>] only when the owner asks for it by name." Drafts never enter her
  spontaneous repertoire.
- **Asked-for custom matcher** (`body.detect_custom_request` / `custom_request_hint` /
  `apply_asked(…, custom_actions=…)`): the same conservative request grammar as the
  built-ins, keyed on the NAME — the full name phrase anywhere in a request form, or
  the head word (last token: hop, leap, curtsy) in verb forms (hops/hopping/hopped)
  as the clause's action word. A built-in request wins ties; among custom names the
  playback-priority order decides (kept, then newest). Mentions must not fire
  ("I hopped on a train", "what is a simple hop?", "the victory leap was cool").
  When the reply carries no matching tag, `apply_asked` adds
  `{name, at: 0, asked: true, type: "gesture", custom: true}`; the model's own tag is
  just flagged `asked`. Needs an embodied persona with a body client online
  (empty set otherwise), so web-only chats never force-play.
- **Role-play guard / speech**: a clause-initial `*asterisk*` span naming a playable
  custom move (`*does the simple hop — …*`, `*hops*`) is recorded as that custom
  action and STRIPPED from the reply — `parse_actions` runs before
  `_speech.speech_text`, so the stage direction can never be read aloud again (the
  `_ASTERISK` inner cap grew 40→80 chars to cover full stage directions). Mid-sentence
  asterisks stay prose; names not playable for this persona/model stay prose.

Regression: `tests/test_hub_body.py` (`test_custom_request_matcher_table` incl. the
owner's exact sentence + negatives, `test_custom_request_priority_and_empty`,
`test_apply_asked_custom_moves`, `test_custom_star_stage_direction_plays_move`,
`test_body_prompt_lists_drafts_separately`) and `tests/test_hub_animations.py`
(`test_act_tag_resolves_for_playable_custom_names`,
`test_chat_turn_custom_tag_resolves_for_draft_and_kept`,
`test_chat_turn_asked_draft_hop_actually_plays` — the full owner exchange through
`/api/chat` with a fake LLM: action forced, stage direction absent from reply AND
speech, prompt carries the draft line + hint — and `test_chat_turn_custom_mention_does_not_play`).

## Rules for both children

- Never start a compositor/WM/X server; never query the owner's live session (`hyprctl`, `swaymsg`, `qdbus`,
  `busctl`, `grim`); unset `HYPRLAND_INSTANCE_SIGNATURE WAYLAND_DISPLAY DISPLAY SWAYSOCK DBUS_SESSION_BUS_ADDRESS`;
  offscreen Qt / headless Chromium only; no windowed launches or desktop screenshots.
- **Disk:** `/home` btrfs metadata is ~91% full with no unallocated space. Do not delete anything outside your own
  temp/capture dirs (never clear `~/.cache`), reuse one capture dir, run the full suite once at the end; on ENOSPC
  retry once, then report BLOCKED-DISK.
- Garment skinning (docs/BODY.md): never rotate `neck`; spine/chest only within ±15°.
- The page stays offline (`tests/test_client_vendor.py` green).
- Commit after each green milestone; do not merge; never run `git stash` in the main checkout
  (`~/Development/riko_project` itself) — work only inside your own worktree.

## Tier 2: text-to-motion on eve → VRMA (round M1, started 2026-11-18)

Status: **started 2026-11-18** (owner: "work on items 6, 7 and 9 overnight"; Tier 2 was the recommended option of
a question that timed out: default, owner skipped). Round **M1** builds and proves the motion service; round **M2**
wires it into the hub tools / animation store / page (after M1 is reviewed).

### Model choice (checked 2026-11-18)

| model | licence / health | fit |
|---|---|---|
| **MoMask** (EricGuo5513/momask-codes, CVPR 2024) | MIT code, 1.35k★, last push 2024-09; weights from the authors' official links (Google Drive in `prepare/download_models.sh`, or the authors' HF Space `MeYourHint/MoMask`) | **Chosen.** Small (runs even on CPU per the authors), HumanML3D 22-joint output at 20 fps + BVH export. |
| HY-Motion 1.0 / Lite (Tencent) | licence NOASSERTION, active | **Rejected:** 24–26 GB VRAM minimum; eve has a 16 GB RTX 5060 Ti shared with Breeze/ASR/LLM. |
| MotionGPT (OpenMotionLab) | MIT, 2k★ | Fallback if MoMask can't run on current PyTorch. |
| T2M-GPT | Apache-2.0, 782★ | Older/lower quality than MoMask. |

Weights are trained on HumanML3D (AMASS-derived, research licences): fine for the owner's personal use; never
bundled in the repo or the public fork — the service downloads them at build/first start from the official
links only. No SMPL body model is needed (MoMask's joints → our own IK).

### Why VRMA

The page already plays `.vrma` clips through `createVRMAnimationClip` (three-vrm-animation), which retargets
humanoid rotations to ANY model, VRM0 or VRM1, with the correct axis handling. LLM-authored keyframes suffer
from per-rig axis signs (Layer 4 notes above); generated motion avoids that entirely by being written as a
humanoid VRMA. One file plays on every model, so Tier-2 animations need no per-model adapt step.

### Service contract (`motion/`, deployed on eve as `riko-motion`, compose project `~/AI/Docker/riko-motion`)

- `GET /health` → `{ok, model: "momask", device: "cuda"|"cpu", vram_mb, loaded: bool}` (no auth).
- `POST /generate` (bearer key `RIKO_MOTION_KEY`) `{text, seconds: 1..8 (default 4), seed?: int, loop?: bool}` →
  `{fps: 20, frames: N, seconds, ms, joints_url?, vrma_b64}` — `vrma_b64` = a binary glTF (`.vrma`) with
  `VRMC_vrm_animation` (specVersion 1.0): humanoid bone map, a rest skeleton, rotation tracks per bone + hips
  translation; `meta.loop` honoured. Errors are JSON `{error}` with 4xx/5xx.
- GPU memory: load lazily, one request at a time (a lock), `torch.cuda.empty_cache()` after each, and refuse
  with 503 `{error: "gpu busy"}` when free VRAM < 1.5 GB instead of OOM-ing Breeze/ASR. CPU fallback setting.
- Port `8003` on eve (8001 ASR, 8002 hub are taken); `restart: unless-stopped`; healthcheck.
- Retarget (pure numpy, unit-tested): HumanML3D 22 joints (positions) → per-bone local rotations via swing/twist
  IK against a T-pose rest (hips, spine, chest, upperChest?, neck, head, shoulders, upper/lower arms, hands,
  upper/lower legs, feet, toes), root yaw/translation normalised so the clip starts at the origin facing +Z
  (VRM 1.0 convention), feet kept on the floor (ground contact from the lowest foot), jitter filtered.

### Round M1 acceptance

1. Unit tests: retarget round-trip (synthetic joints from known rotations → recovered within 3°), VRMA writer
   (parses with a pure-Python glTF reader; the page's `GLTFLoader + VRMAnimationLoaderPlugin` parse it in node).
2. Image builds and runs on eve (`docker compose build && up -d`), `/health` ok on cuda, five prompts generate
   (`"waves hello with the right hand"`, `"does a little happy hop"`, `"bows politely"`, `"spins around once"`,
   `"stretches both arms above the head"`), each < 15 s, VRAM back to the pre-request level ±300 MB after.
3. Headless page proof (ONE capture at a time, muted): each VRMA played on `character_files/sample_avatar.vrm`
   AND the owner's active persona avatar (VRM 0.x), contact sheet at 4 times per clip; gates: the waving hand is
   the RIGHT hand on both rigs (independent landmark check, not the clip's own data), hand above shoulder for
   wave/stretch, feet within 3 cm of the floor except during the hop, no bone flips (frame-to-frame rotation
   jump < 40°), facing preserved (character-forward from toes/eyes landmarks).

### Round M1 result (merged 2026-11-19, c20b6b0)

Service live on eve (`riko-motion`, :8003, cuda, ~0.5 s warm per clip, ~1 GB VRAM peak delta). The five prompts
generate and play on sample/Furina/Jahoda (14/15 gate cells). Reviewer's look at the contact sheets: wave reads
as a right-hand wave on all three rigs; bow and hop read correctly; **stretch never gets the arms above the head**
(they stop at about T-pose height); spin lifts a leg high and the toes sink ~3-4 cm. The writer currently bakes
an A-pose (~38°) rest offset, because the clip landed ~45° low on every rig. That points at how the page APPLIES
VRMA clips (`motion.playGesture` with a clip), not at VRMA itself, so it is fixed properly in M2.

### Round M2 — integration + correctness (contract)

**Seam (both children implement literally):**
- Hub animation rows gain `kind: "keyframes" | "vrma"` (existing rows = keyframes). A vrma row has `name,
  description, duration_s, loop, status (draft|kept), created_at, source: "motion"`, and **no model hash** (VRMA
  retargets to any model, so it is listed for every model of the persona: `?model=current|all|<sha>` include it).
- `GET /api/personas/{id}/animations/{name}/vrma` → `model/gltf-binary` bytes (404 for keyframe rows).
- Hub tool `generate_animation(name, description, seconds? 1..8 default 4, loop? false)` (act / ALWAYS; offered
  only while the motion service is configured AND `/health` ok, re-checked ≤ every 60 s): rewrites the description
  into MoMask style ("a person …", ≤ 30 words, no names), calls `POST {RIKO_MOTION_URL}/generate`
  (`Authorization: Bearer RIKO_MOTION_KEY`, both hub env vars; settings card shows configured/healthy only), stores a
  draft (or kept under `animations.auto_keep`), publishes `animations_changed` on BOTH the tool path and any route
  path, and returns a one-line `message`. Same preview flow as keyframes: the reply carries a preview action
  `{name, at, preview: true, vrma_url: "/api/personas/<id>/animations/<name>/vrma", duration_s, loop}`. Names are
  reserved like keyframes (no built-ins, unique per persona across both kinds). keep/delete/rename/list tools and
  the web Animations section handle both kinds (tag "generated").
- Desktop: the custom-animations cache downloads every vrma row's file (by name+created_at) into its cache dir,
  the viewer serves it at `/custom-vrma/<name>.vrma`, and `/custom-animations.json` lists
  `{name, kind: "vrma", url, duration_s, loop}`. **A reply whose action carries `vrma_url` is held until that file
  is cached and the page has registered it** (fetch → `custom-animations:set` → then the say), so the same-turn
  preview never loses the race (docs above, Layer 3).
- Page: loads vrma entries like drop-ins, `createVRMAnimationClip`, registers each in the director's playable
  library with its real duration (`director.library({name: {loop, duration}})`) and **plays the WHOLE clip** (no
  ~2.9 s gesture-budget fade; looped clips loop until the next action) with a short blend in/out.
- **Correct VRMA application:** a standard VRMA (T-pose rest, identity rest rotations, as VRM 1.0 /
  three-vrm-animation define it) must reproduce its authored pose on the rig. Prove it with a REFERENCE clip that
  our own code did not write: export a VRMA from Blender 5.2 + the VRM add-on (`env -i` launch, see the owner's
  pmx2vrm scripts if present; otherwise build one with the vendored three-vrm-animation's own data model in node)
  holding three poses: both arms straight overhead, right arm straight forward, left arm straight out sideways.
  Measured on all three rigs, each hand is within 10 cm of where that pose puts it (arm length from the rig). If
  the page's clip application layers the clip on top of the idle/rest arm pose, fix the page (clip bones replace,
  not add). Then remove the A-pose hack from `motion/retarget.py`/`vrma.py` so our files are standard VRMA again,
  redeploy riko-motion, and re-run the five prompts: stretch must reach both hands above the head (hand y > head
  y on all three rigs) and spin's toes must stay ≥ −3 cm (toe-sole floor clamp in the retarget).

**Ownership (round M2):** M2-hub = `hub/**`, `tests/test_hub_*`, `docs/API.md`. M2-client = `riko/**`,
`desktop.py`, `client/**`, `motion/**` (+ the eve riko-motion redeploy), `tests/test_motion_*`,
`tests/test_custom_anim*`/new desktop tests, README; M2-client owns the capture slot.

### Live issue: "do a spin" → a jump with arms up, no spin (owner report 2026-11-19) — round M3 (implemented, see below)

Evidence (hub tools log #170, history #784–#787, persona jahoda): the motion service was healthy (the hub polled its
`/health` in that window) so `generate_animation` should have been offered, but the model called the Tier-1
`create_animation` with a keyframe doc "full hip-driven 360 turn mid-air". The keyframe format has **no whole-body
yaw** (only per-bone rotations + `hips_y`); the doc twists spine/head ±14–18° and lifts the hips 10 cm, which is
exactly what the owner saw. The reply then narrated a full twirl (`*does the little spin…*`) — a claim the doc can't
do. Required (M3):
1. When the motion service is healthy, requests for full-body / turning / travelling moves (spin, twirl, turn
   around, pirouette, cartwheel, dance, jump-turn, walk…) go to `generate_animation` deterministically: a hub
   request matcher pre-selects it (the description is the owner's words), and a `create_animation` call whose
   description/name asks for a turn is redirected to `generate_animation` (logged), never stored as keyframes.
2. Keyframe lint: a doc whose description claims a spin/turn/360 but has no whole-body rotation fails with a clear
   tool error naming `generate_animation` (or, with the service down, says plainly she can't turn her whole body
   with keyframes).
3. Claim guard: stage directions/claims of a spin/twirl when the turn's stored animation doesn't turn are re-run
   once (existing guard chain), and the speech cleaner already drops `*…*` stage directions from TTS (check).
4. Prove with the live service: "can you do a spin for me?" → `generate_animation` → VRMA whose hips yaw covers
   ≥ 300° → page capture on Jahoda shows her facing away mid-clip and back at the end.

### Round M3 implemented (2026-11-19, `m3-spin`)

- **Matcher (`hub/intents.py`)**: `detect_full_body_move_request` (order-based `_TURN_MOVE_CASES` behind a
  politeness prefix + a negative list: mentions/past-tense/noun-objects/music-"spin me a track" never fire;
  returns `turn`/`travel`) and `detect_move_confirm` for the real two-turn flow (#784 ask → #785 offer → #786
  "yes please!"): `hub/server.py` carries a matched ask across one prose-offer assistant turn (only when that
  turn ran NO animation tool) and injects `turn_move_hint` with the owner's verbatim words, pre-selecting
  `generate_animation`. The invent-guard twin also nets turn asks answered in prose.
- **Redirect / refusal (`hub/tools/animation_tools.py`)**: a `create_animation` doc whose name/description
  promises a turn (or whose clean tracks actually sweep hips Y ≥ 300°) never stores keyframes — with a healthy
  service it runs `generate_animation` instead (result carries `redirected_from` + a note; stored as a `vrma`
  row), with the service DOWN it fails with `turn_keyframe_refusal` — a plain error naming `generate_animation`
  — instead of shipping the `little_spin` twist (tools log #170). Keyframe lint adds the same hint for
  turn-authored docs (`hub/animations.py`).
- **Screened prompt**: MoMask output varies WILDLY per seed — the 30-run live prompt×seed sweep
  (`hips` heading-yaw on the final `.vrma`, service deterministic per seed) left only 5/30 combos turning a
  full circle. Pinned winner `TURN_MOVE_PROMPT = "a person does a spin"` + `TURN_MOVE_SEED = 1` (+4 s):
  one continuous sweep, heading-yaw path 503.6° / sweep 432.5°, peak 427.8° away at 2.25 s, ends 11.6° off
  front — `turn_move_override` swaps it in for turn descriptions in `generate_animation`, and the tool's
  result carries `motion_prompt` so the swap is visible in the tools log.
- **Claim guard (`hub/server.py`)**: `claims_turn_move` catches `*does the little spin … full hip-driven
  twirl*` narration and "I just spun around" claims; a reply that narrates a turn when nothing that can turn
  ran this turn (no vrma preview, no successful `generate_animation`, no vrma tag) is re-run ONCE with the
  claim nudge — including the live shape where a `create_animation` call did run but only produced keyframes.
  `*…*` stage directions were already dropped from TTS (`hub/speech.py` untouched; shared table case added:
  "spin stage direction not spoken").
- **Tests**: `tests/test_hub_spin.py` (18 tests: transcript positives incl. #784 verbatim + negatives;
  two-turn carry; redirect healthy / honest error down; screened prompt+seed passthrough; claim-guard fire/
  silence paths) and one `tests/data/speech_cases.json` case.
- **Live proof (item 4)**: scratch hub (`python -m hub.server`, fake LLM, live eve service):
  "can you do a spin for me?" → hint in system prompt ✓ → `generate_animation` → `little_spin` stored as
  `vrma`, preview action carried → measured on the hub-served bytes: path **503.6°**, sweep **432.5°**, away
  **427.8°** at 2.25 s, end offset **−11.6°** (≥ 300° gate) ✓; a direct repeat of prompt+seed returned a
  byte-identical clip (determinism) ✓. One muted headless capture on Jahoda (scratch `m3/cap_spin`, sheet
  `m3_spin_sheet.png`): `t004.02s` back-view (~180°,
  no face), `t004.62s` back-side (~135°), `t005.22s` profile, `t005.82s` onward front-facing ✓.
