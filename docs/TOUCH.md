# Touch and posing (BACKLOG item 7) — contract

Status: **approved by owner 2026-11-10 ("proceed with 7"), round T1 in progress.** Item 6 (she makes her own
animations) follows after T1 is merged and tested, and reuses the posing code built here (`client/js/pose.js`).

## What the owner gets

1. **Grab a limb.** Press and hold still (~250 ms) on her hand, forearm, foot or head, then drag: that limb follows
   the cursor through two-bone IK within joint limits. Let go and it eases back over ~0.4 s.
2. **Pat / poke / tickle.** Short clicks on her are recognised as touches:
- `pat`: a single click (each further click pats again), or a slow back-and-forth stroke, on the head (round HG1-B, docs/HANG.md);
   - `poke`: a single quick click on the body/arm (not the head);
   - `tickle`: rapid back-and-forth on the torso;
   - `grab` / `release`: a limb grab starting / ending (`hold_ms` on release).
   She reacts **instantly on the page** (expression + small move, no network), and the hub may add a short spoken
   line in character, rate-limited.
3. **Sit on the screen edge.** Drag her window down so her hips reach the bottom edge of the monitor: she blends
   into a sitting pose with her hips on the edge and her legs dangling past it (off-screen). Drag her back up
   (hips > 40 px above the edge) and she stands. Walking/roaming is paused while sitting.
4. **Click vs drag stays natural.** A press that moves > 6 px within 250 ms is still a **window drag** (today's
   behaviour), wherever you press. A press held still ≥ 250 ms **on a limb** grabs the limb. Held still on the
   torso/skirt → nothing special, then a later move drags the window. `Ctrl`+press forces a limb grab immediately;
   `Shift`-drag keeps its current meaning (move her inside the window). **No Super/Meta keys anywhere.**

## Seams (exact — both children implement these literally)

### Page → desktop (`riko/viewer.py` `POST /control/<cmd>`, JSON body)

- **`/control/bbox`** (existing) gains an optional field
  `parts: {head, hand_l, hand_r, arm_l, arm_r, foot_l, foot_r, torso, hips}` → each `[x, y, w, h]` in window CSS px
  (projected screen rect of that body part, padded ~6 px), plus `hips_y` (CSS px of the hips bone) and
  `feet_y` (lowest foot). Absent fields = unknown. Desktop must ignore unknown keys.
  The `head` rect covers the VISIBLE head — chin to hair/hat top (bone + 0.62·headLen + hair/hat pad,
  half-width 0.65·headLen; client/js/touch_parts.js) — so a pat on the top of her head is a head press,
  not a window drag (the pick.js head capsule uses the same measure).
  Cadence: roam strip posts every 100 ms (walk housekeeping); NON-roam desktop mode samples at 10 Hz and
  posts only when the seam moved ≥ 2 px or once per second — the floating window needs the same
  `parts`/`hips_y` seam for limb-grab arbitration and the sit watcher, without walk state.
- **`/control/touch`** `{part, kind, x, y, hold_ms?, strokes?, hub_event?}` — `part` ∈ the names above; `kind` ∈
  `pat|poke|tickle|grab|release`. Posted once per recognised touch (page debounces: same part+kind ≤ 1 per 1.5 s,
  except `grab`/`release` which always post). `hub_event` (R2): the zone config's hub-event payload, folded in
  only when the zone's `cooldown_ms` has elapsed; the desktop truncates it to 200 chars and forwards it to the
  hub's `/api/touch`.
- **`/control/sit-state`** `{sitting: bool}` — the page's report after it finishes blending in/out.

### Desktop → page (bridge commands, existing `bridge.command.emit` → `on_command` in the page)

- `sit:<edge_y_css_px>` — the monitor's bottom edge is at this y in window CSS px (may be < window height when
  the window hangs off-screen). Page pins hips to that line and blends to the sit pose. Re-sent when it changes
  by ≥ 4 px.
- `stand` — leave the sit pose.
- `touch-mode:<off|quiet|chatty>` — page keeps instant local reactions unless `off` (then it still allows limb
  grabs but emits no touch reactions and posts no `/control/touch`).
- `press-hint:<limb|none>` — optional; not required.

### Desktop → hub

- **`POST /api/touch`** `{persona_id, part, kind, hold_ms?, sitting?, hub_event?}` →
  `{reacted: bool, actions: [...same shape as ChatResult.actions...], text: str|"" , audio_url: str|null,
    reason?: "cooldown"|"off"|"quiet"}`. `hub_event` (R2): folded into the reaction prompt the Hub LLM
  sees (`[hub event: <payload>]` appended to the touch line) and recorded in the stored note's
  `meta.touch.hub_event`; the server caps it at 200 chars.
  - The hub ALWAYS answers fast (< 50 ms) when it decides not to speak (cooldown/off/quiet) — no LLM call.
  - When it speaks, it calls the LLM with the persona prompt plus one line of context, e.g.
    `(The owner just patted your head. React in one short in-character sentence; no tool calls.)` — max 1 sentence,
    `max_tokens` small, thinking allowed per current settings, emotion/action tags parsed by the existing
    `hub/body.py` path, TTS like any reply. The reply is stored in history as an assistant message with
    `meta.touch = {part, kind}` and the trigger as a **system note** (not a fake user message), so History shows
    "(patted her head)" in grey.
  - Rate limit per persona: settings `touch.mode` (`off|quiet|chatty`, default **quiet**),
    `touch.cooldown_s` (default 45 in quiet, 15 in chatty), `touch.max_per_10min` (default 4 quiet / 12 chatty).
    `quiet` speaks only for `pat`, `tickle`, and grabs held > 3 s; `chatty` for every kind. `grab` itself never
    speaks — only its `release`.
  - Never runs while she is already speaking/thinking for this persona (returns `reacted:false, reason:"busy"`).
- The desktop plays the returned reply exactly like a chat reply (bubble, TTS, actions) and never blocks the Qt
  thread on this call.

## Ownership (round T1)

| Path | Owner |
|---|---|
| `client/index.html` (touch/grab/sit wiring, bbox `parts`, page commands), `client/js/touch.js` (new: gesture recogniser + hit-testing), `client/js/pose.js` (new: limb-grab IK driver + sit pose + blend in/out; **item 6 will reuse it**), `client/js/*.test.js` for those, `client/tools/capture_frames.py` (new scenarios `grab`, `sit`, `pat`), `client/js/motion.js` / `director.js` only for hook points | **T1-A (page)** |
| `desktop.py` (press/hold/drag arbitration in `eventFilter`, sit-edge detection, touch forwarding, tray "Touch reactions: Off/Quiet/Chatty"), `riko/viewer.py` (new `/control/touch`, `/control/sit-state`), `riko/touch_desk.py` (new: pure arbitration + edge maths), `riko/session.py` (play a touch reply), `riko/client.py`/hub client wrapper if a method is needed, `hub/touch.py` (new), `hub/server.py` (route + settings + history note), `hub/static/index.html` (Settings ▸ Touch card; History grey note), `docs/API.md`, `character_config.yaml` `desktop.touch` block, tests for all of these | **T1-B (desktop + hub)** |
| `docs/TOUCH.md`, `docs/BACKLOG.md` | reviewer only — report contract concerns, don't edit |

## Rules for both children

- **Never** start a compositor/WM/X server (Hyprland, sway, kwin, weston, cage, Xvfb, Xephyr…), never query the
  owner's live session (`hyprctl`, `swaymsg`, `qdbus`, `busctl`, `grim`); unset `HYPRLAND_INSTANCE_SIGNATURE`,
  `WAYLAND_DISPLAY`, `DISPLAY`, `SWAYSOCK`, `DBUS_SESSION_BUS_ADDRESS` for every command. Window-manager behaviour is
  tested with recorded fixtures (`tests/fixtures/hypr_real_*.json`) and fake runners; the owner does the live
  check. Headless Chromium/offscreen Qt only.
- Garment skinning (docs/BODY.md): move limbs by their **own** bones; never rotate neck/chest to fake a reach.
  Gaze uses the head bone only.
- Joint limits for every IK result (reuse `client/js/ik.js`); grabbed hand may not pass through the torso
  (clamp the target outside a torso capsule).
- Sit pose: hips pinned to the edge line, thighs roughly horizontal toward the viewer (+z), shins hanging down,
  feet relaxed; spine slightly forward; hands resting beside the hips or on the lap. It must work for VRM0 and VRM1
  (Furina = riko persona model; Nicole; Asuka).
- No new runtime network fetches (the page is vendored/offline: `tests/test_client_vendor.py` must stay green).
- Settings with secrets/write-only rules unchanged; new settings are plain values.
- Commit after each green milestone.


## Speech bubble placement (BACKLOG item 15)

The speech bubble never sits on her face. While it is shown, the page re-places it EVERY frame
(cheap: only while shown) from the LIVE rig — `placeBubble` + `BubbleTracker` in `client/js/bubble.js`
(pure, `node --test` covered), driven by `bubblePlacement()` in `client/index.html`:

- **above** (preferred, and the ONLY mode in the desktop window with the band): the bubble over her
  head, bottom edge >= 8 px above the head top (hair/hat pad included: rest-pose `bboxTop - headTop`
  is added to the live skull top), horizontally centred on the projected head and clamped inside the
  window with 8 px margins. If the text would not leave >= ~2 readable lines, the font steps down once
  (13 px) and the text scrolls inside `max-height` before the mode gives up. A CSS tail (`::after`
  triangle) points down at her.
- **body** (fallback, tight windows only — `desktop.bubble_headroom: 0`, browser tabs): over the
  chest/torso, top edge below the chin + 8 px, so eyes/mouth are never covered; `max-height` runs down
  to the hips. Tail points up at her.
- **top** (last resort): the old pinned-to-top behaviour, only when the window is too small for both.
- Head/face/torso bands are projected from normalized bones (VRM 0.x and 1.0 alike; rigs missing bones
  fall back to `rig.headTop` / `rig.chin` / bbox). Mode switches carry 0.5 s hysteresis — with the
  permanent band the mode never actually switches: it is `above` from the bubble's FIRST frame, so the
  bubble SNAPS to its spot on show and the low-pass only ever follows her head during hops/sway.
  Roam-strip mode uses the SAME placement inside whatever band the strip has (the old `--roam-x`
  bubble special case is gone; the status pill still rides `--roam-x`).
- Presses on the bubble still pass through to touch (unchanged rule above). The approval pill and the
  error bubble keep their own styles; the error bubble rides the same placement because it is `#bubble`.
- QA seam: `metrics.bubbleQA` in `window.rikoMeasure` (mode + bubble/head/face/body rects in CSS px,
  plus `headroom` and the page's own adjacent-frame `jitter` record), gated by
  `evaluate_bubble_gates()` in `client/tools/capture_frames.py` (scenario `bubble`): bubble rect never
  intersects the face band, `above` keeps >= 6 px over the head top, bubble fully inside the canvas,
  and with a band active (`headroom > 0`) EVERY shown frame must be `mode=above` and idle bubble
  movement must stay <= 2 px between adjacent frames. The `?capture` PNGs composite the real bubble
  DOM rect + the QA bands (the harness shoots the WebGL canvas, which misses DOM).

### Speech bubble headroom: the permanent band (owner decision 2026-11-13, revised)

Owner report on the first design: the grow-the-window-while-talking headroom made **her** move on
screen and the bubble jumped chest→head after the grow. Owner decision: the window is PERMANENTLY
taller — a fixed empty band above her head, present from launch, sized for the bubble. Nothing moves
when she talks: no window dispatch on show/hide, no chest-first frame, no ease-in from elsewhere.

- **Config**: `desktop.bubble_headroom` (px, default 160 — a 5–6 line bubble at the current font;
  `0` = disabled/old tight window). Clamped to `[0, 480]` by `riko/avatar_scale.py:headroom_px()`.
- **Geometry** (`riko/avatar_scale.py`): the window = her BODY frame + `headroom` px added ON TOP, at
  every size. The band is plain window pixels — it NEVER multiplies with the scale (the bubble text
  does not scale), so `body_height()`/`window_height()` split body vs total and every height cap in
  `effective_scale()`/`scaled_geometry()` takes `extra_h`: bottom-edge (feet) anchoring means the band
  only ever raises the window TOP edge — her body pixels and on-screen position are identical to the
  old tight window at the same scale. Scroll-zoom keeps the band constant in px and its monitor-fit
  cap pays for it (`HyprlandSizer(headroom=...)`), so growing her can never push the band over the
  monitor's top edge.
- **Persistence**: ONLY the scale is saved (`appstate` `avatar_scale.json`) — pixels are recomputed
  from scale + configured headroom at apply time, so the band can not drift across launches and an
  `avatar_scale.json` written before the band existed loads without her jumping by the headroom
  (round-trip covered in `tests/test_bubble_band.py`).
- **Scroll-zoom persona-switch rule** (owner bug 2026-11-13: zoom one persona, switch, switch
  back → window smaller than the saved zoom, model cropped, zoom-in blocked): the band also
  LOWERS the monitor-fit ceiling by `headroom/base_h`, so a scale saved before the band can be
  unreachable (owner monitor: 1.57 → 1.335). Therefore — persist the scale the compositor
  ACTUALLY APPLIED, never the request (the file self-heals to the clamp); stamp the persona id
  when the gesture STARTS and let the end-of-gesture fit consume the stamp, so a switch inside
  the 400 ms idle window cannot save the zoomed persona's scale under whoever is merely active
  (both live in `riko/avatar_scale.PersonaScaleDesk`, tests `tests/test_persona_scale_switch.py`).
  Outside a gesture the desktop reply is authoritative: the page ADOPTS the applied window scale
  (`adoptApplied` in `client/js/scale.js`) so model and window never diverge. On a persona event
  the page FLUSHES an in-flight gesture (fit POST + tracker reset) before loading the new VRM,
  and after loading it ALWAYS re-POSTs the new persona's saved scale — never skip on numerical
  equality, because the window may not match the page's target. Desktop-initiated switches
  retarget `scale_state["cur"]` via `note_persona`; the window follows through the re-post.
- **Switch-back must EQUAL a fresh start** (owner bug 2026-11-14: persona at 1.335 → switch away →
  back → she rendered 0.75× her fresh-start height, saved scale and window still correct, close +
  reopen fine). Three page-side layers, all fixed in `client/index.html`:
  1. old-body teardown must never throw — the vendored three-vrm build has no `VRM.dispose()`, and
     the unguarded `vrm.dispose()` made EVERY persona switch throw and `location.reload()` the page
     (call it as `vrm.dispose?.()`);
  2. `baseW/baseH` are the DESKTOP's base window — read `settings.width/height` (the `desktop:`
     section on `/settings`, which also carries `persona_id`/`avatar_version`); NEVER divide the
     current window by the saved scale: after a switch/reload the window still belongs to the
     PREVIOUS persona and the division bakes its size in (680/1.335 = 509 → 0.749× render);
  3. the rig fit (`applyFraming` → `fitMeasure`) is a property of the BODY: measure it ONCE per
     persona per page life and cache it (`fitCache`, keyed `attachedKey || INIT_FIT_KEY` from
     `/settings`) — attach-time bone sampling differs (~2 %) between the startup attach and a
     re-attach with the pose layer settled. `fitAspect` also uses the base window, never the live
     canvas. The QA seam `metrics.{fitDist,ppm,anchorY,fitQA}` + `tools/capture_frames.py
     persona_switch` (with `--personas/--switches/--fakeresize` for real async-resize-after-reply
     timing) gate switch-back against fresh at ppm/anchor equality (tests
     `client/js/persona_reload_scale.test.js`, `client/js/scale_persona.test.js`).
- **Desktop** (`desktop.py`): the band is applied ONCE at launch (initial resize and the startup
  Hyprland size rule both use `window_height(base_h, scale, headroom)`) and on every scale apply via
  `HyprlandSizer`. The whole dynamic grow mechanism is DELETED (`riko/bubble_room.py`,
  `client/js/bubble_room.js`, `POST /control/bubble-room`, `handle_bubble_room_post`,
  `HyprlandBubbleRoom`, `--room`): between bubble show and hide the desktop now receives NO request
  and dispatches NO hyprctl geometry change (unit-tested by source scan + fake-runner sizer tests).
- **Page** (`client/index.html`): reads the band from `settings.bubble_headroom` (the `/settings`
  seam carries the `desktop:` section) — or `?headroom=` for the harness; tabs/strip use 0. Her body
  + gesture envelope are framed into the BOTTOM `window − band` of the canvas (framing distances and
  the feet anchor are computed against `bodyH()`, `baseH` is body-only), so her rendered pixels match
  the old tight window exactly and the band is the empty strip above her head. The bubble lives there
  from its first frame; raised-hand gestures may of course use the band too (they always could).
- **Long replies READ FROM THE TOP, paced to her speech** (owner review 2026-11-13): text that still
  outgrows the band after the one font step-down no longer jumps the bubble to `scrollHeight` — the
  old jump showed only the LAST lines and the beginning of every long reply was forever unreadable.
  A reply taller than the fixed band starts at the TOP (first words readable), holds ~1 s, then the
  CONTENT scrolls at a constant pace inside the bubble so the LAST line is in view exactly when she
  finishes speaking. The offset is `scrollTopFor({overflowH, elapsedS, speechS, holdS})` in
  `client/js/bubble.js` (pure, unit-tested); `speechSeconds()` seeds the speech window from the
  reply's own `seconds` (~15 chars/s reading-pace fallback) and `<audio id="voice">`'s
  `durationchange` replaces the estimate with the REAL spoken audio duration as soon as it is known.
  `updateBubbleScroll()` drives it each frame — the placed bubble NEVER moves, only its content
  scrolls; text that fits (overflow within 8 px of line-height rounding) never scrolls; 14 px
  `.fade-top`/`.fade-bottom` edge hints mark hidden text. A new say REPLACING the shown bubble
  resets the adjacent-frame jitter baseline (the replacement teleport is a decision, not sway).
  QA seam `bubbleQA.scroll` = {scrollTop, over, progress, paced}; `capture_frames.py
  --scroll-progress` gates first-frame-top / middle-visible / last-frame-bottom, never backwards,
  bubble rect unchanged. `body`/`top` fallbacks exist for `headroom: 0` windows — the fallback NEVER
  resizes the window. The face-never-covered rule holds everywhere.
- **Click-through**: the band is transparent and pass-through EXCEPT over the bubble. The Qt-side mask
  (`AvatarWindow.rebuild_band_mask()`, shaped from the page's live bbox posts) is
  `riko/touch_desk.band_mask_rects(bbox, headroom, w, h)`: everything from the live body/island top
  (bbox top minus a 16 px sampling pad, raised hands and `hit_extras` bubble/ticker islands included)
  down to the window bottom is interactive; empty band above passes clicks to windows behind. The
  mask is INPUT-ONLY and lives on the QWindow via `windowHandle().setMask`, NEVER on the QWidget:
  Qt defines the window mask as "a hint to the windowing system that the application does not want
  to receive mouse or touch input outside the given region" (doc.qt.io/qt-6/qwindow.html#setMask) and
  QtWayland routes it to `wl_surface.set_input_region`, so painting is never clipped; a
  `QWidget::setMask` ALSO clips PAINTING (XShape bounding shape on X11/XWayland) and this region is
  rebuilt at ~10 Hz from bbox posts, so anything moving faster — her head during a hop, a raised
  hand, the bubble's tail/shadow just outside its island rect — would be visibly cut off for a frame
  or more. The roam STRIP owns its own geometry and clears the QWindow mask on entry (it shapes
  input itself over xcb); `leave_strip` restores the band hint immediately.
  `interactive_rects()`/`interactive_at()` keep carrying the `hit_extras` islands into the roam
  click-through mask and the press arbiter, so a press on the bubble reaches the page.
- **Sitting / clamping**: all window-top assumptions in sit-on-edge and monitor clamping anchor on her
  BODY bottom edge (feet), which the band never moves; the taller window simply never sits lower.
  Roam strip mode is untouched: its own `strip_geometry` and bubble-in-strip placement still work
  (`client/tools/roam_strip_smoke.py` stays green).
- **Harness + gates**: `client/tools/capture_frames.py --headroom N` (bubble scenario) passes
  `?headroom=` + `?fakebase=WxH` into the page (desktop runs always get a deterministic canvas) and
  gives the browser window 240 px slack so the banded canvas fits. Gates: every shown frame
  `mode=above`, face overlap 0, fully inside canvas, adjacent-frame bubble jitter <= 2 px. Body-px
  invariance across bubble states is then trivially guaranteed (no geometry request exists), and the
  A/B check against the OLD tight window is offline: capture the same persona once with
  `--headroom 0` and once with the band at the SAME frame times — every anchor row of hers must equal
  the un-banded row + band px (her bbox is identical, just higher on the canvas). Evidence:
  `docs/evidence/bubble_placement_sample.png` (hidden / 1-line / 6-line-from-top /
  scroll-start / scroll-mid / scroll-end / after-hide / old tight window on the sample rig;
  owner-model renders stay out of the repo).


## Live-issue notes (Nov 2026 grab investigation)

Owner report (Furina persona, normal desktop window, press held ~250 ms then dragged): "moving her hand
is quite tricky, and only the right hand seemed to move, I couldn't grab her left". Headless findings:

- **Proven + fixed — the speech bubble swallowed presses.** `#bubble` sits over the upper body during
  speech; while visible, any pointerdown landing on it never reached the canvas (HEAD code: 0/2 head
  grabs during a bubble, 1/1 after it hides; fixed code: 2/2 — bubble bottom measured at y=111 over a
  110 px press point, `client/tools/capture_frames.py custom_say` + `say:` touch-spec op). Presses on
  the bubble now pass through to touch (`#bubble` has no drag handler of its own, so nothing is lost).
- **Proven + fixed — far drags dead on the reach clamp.** The cursor-plane target was clamped to a
  sphere fixed to the rest anchor, so a 198 px drag moved the hand ~45 px and further pull bought
  nothing. The target is now the cursor ray ∩ reach sphere around the live shoulder
  (`clampGrabTarget` in `client/js/pose.js`, gated by `client/js/pose.test.js`): exactly under the
  cursor while reachable, always exactly reachable beyond it. Measured (sample rig, 420x680,
  `--desktop`): upward drags track the cursor within ~54 px (disp 153–160 px); downward/outward drags
  stay ~45 px because the arm is already fully extended toward the cursor — that residual is physical
  reach, not gating. Gates must state a minimum visible displacement, not only clamp correctness.
- **Proven + fixed — the capture harness re-delivered queued events.** `_due` pruned through an
  instance attr while `Handler.queue` is a class attr with a fresh handler per request, so every
  `/next` poll re-fired past events (82 duplicate `say`s kept the bubble up forever and skewed bubble
  A/Bs). `Handler.queue` is now pruned directly.
- **Unproven headlessly — a left-vs-right asymmetry.** With `character_files/sample_avatar.vrm` the
  posted part rects are symmetric (hand_l/hand_r 46x44 px, mirrored), page `hitTest` tries small parts
  first so the hand wins over `arm_l`, the desktop arbiter and hub reactions treat both sides
  identically, and synthetic grabs reach-and-hold on both hands. If the owner still cannot grab the
  left hand after the bubble fix, the remaining suspects are persona-rig-specific (Furina's rest pose
  or garment may shrink/overlap the left-hand rect in `computeParts`) or the 250 ms hold + 6 px slop
  window reading as a window drag. Next live step: `capture_frames.py grab` specs on the owner's
  Furina VRM (`--vrm`) comparing hand_l/hand_r rect sizes, or a `?debug` screenshot; if the rects
  differ, widen/precedence-fix `computeParts` for that rig rather than touching the arbiter.


## Natural limb grabs (Nov 2026, owner acceptance)

Owner report: "when you hold her limbs they bend the wrong way — pull her leg forwards and the knee
bends UP, not backwards". Grab IK previously picked the two-bone branch by nearest-to-target and hip
targets were unbounded, so knees could invert, elbows hyperextend, and a dragged foot could rip the
thigh past human range. `client/js/ik.js` (`anatomicalPole`, `solveTwoBoneIK(maxFlexDeg, pole)`) +
`client/js/pose.js` (`clampHipTarget`, `_grabLeg`) now enforce:

- **Natural bend planes.** The hinge pole is derived from the rig's own frame: knees solve toward
  character-forward, elbows toward character-backward, and the solver keeps that branch for the whole
  drag (`solveTwoBoneIK` picks the pole side, never the mirror). Signs are dotted with the rig's own
  `worldForward`, so a rig authored facing +z reads the SAME signs as one facing −z.
- **Joint ranges.** Knee flex 0–150°, elbow flex 0–145° (`maxFlexDeg`), never negative (no
  hyperextension). Hip range is capped BEFORE the solve on the IK target (`clampHipTarget`): backward
  extension ≤ 30°, outward abduction ≤ 45°; forward/up is free.
- **The hip OUTWARD direction is measured, never crossed.** It comes from the rig's own
  `leftHip − rightHip` axis (`_hipOutVec`), not `fwd × up`: VRM rigs author Left on local +x, so on a
  +z-facing rig the cross product flips and the 45° "abduction" cap silently became an ADDUCTION cap
  (found on `character_files/sample_avatar.vrm`, which faces +z while both
  owner personas face −z).
- **Reachability verdicts for legs too.** Foot grabs post the same `reachable`/`clampReason` verdict as
  hands (hip joint as root, measured `legLen` as reach), so displacement gates can tell "cursor beyond
  reach, limb at the clamp point" from "limb ignored the cursor".
- **Gates** (`capture_frames.py grab`, per frame while grabbed; acceptance table `grab_table.py` names
  each vector from measured world deltas, since screen axes swap meaning between facings): knee in
  front of its hip-foot line (`kneeFwdM ≥ 0` once flex > 10°), elbow on the anatomical side
  (`elbowFwdM ≤ 0` once flex > 10°), flex ranges above, `hipExtBackDeg ≤ 30`, `hipAbdDeg ≤ 45`, and
  visible displacement ≥ 60 % of the cursor distance (reachable) or ≥ 40 px landed on the clamp point
  (clamped). Vector coverage per rig: feet sideways-out / inward (G0 frontal), feet forward /
  forward-up / backward (G90 side, both up-diagonals dragged because screen ±x swap per facing);
  hands up / across-chest / low-out (G0) and forward / behind (G90).
- **"Foot forward-up" must show the KNEE RISING**: knee world y above its rest y (from
  `bodyQA.legRest`) while flexing up/forward — a pulled foot that only straightens the leg failed this.
- **Test-vector note:** a hanging arm is ALREADY at full downward extension, so a "hand straight-down"
  drag shows 15–19 px displacement under any ≥ 40 px clamp gate — that is correct physics, not a bug;
  do not loosen the gate for it, use reachable/behind vectors instead.

### Live-config re-fix (Nov 13, after the owner still saw bad grabs with all of the above shipped)

The headless acceptance above passed while the LIVE app (bubble band 160 px, Jahoda zoom 1.335,
561x1068 window, idle motion running, press on the rendered foot) still produced: knee bending
backwards, a leg that "didn't bend at all", and a leg that TWISTED with the mouse path. Four causes,
each now gated:

- **Character forward was NOT the scene quaternion.** On the live Jahoda rig the scene `+z` is not
  her facing, so knee poles, hip caps AND the self-grading `kneeFwdM` gate were all mirrored together
  (the gate graded itself against the wrong axis and passed). `_rigFrame()` now uses a forward
  vector MEASURED from rig landmarks at attach (toes − hips, eyes fallback; `measureFrontWorld`),
  with the scene quaternion only as a last-resort fallback; `metrics.forwardSrc` reports which.
- **Twist was undefined, not controlled.** Grab rotations were per-frame minimal arcs against the
  bone's CURRENT world quaternion; that leaves bone roll undefined, so it drifted with the cursor
  path (parallel transport = the reported "leg twists depending on mouse movement"). Bone
  orientations are now ABSOLUTE twist-locked frames recomputed each frame from the attach-time rest
  frames + hinge pole (`quatFromFrames`/`twistAngleDeg`), so the pose is a pure function of the
  cursor: max measured `twistDeg` = 0° across 24 grabbed frames incl. a full circular mouse path
  (`client/js/pose_grab_twist.test.js` sweeps the path analytically; a rolled kneecap test proves
  the metric is non-vacuous).
- **Past-horizontal raises folded heel-to-butt.** `anatomicalPole` bulged the knee along
  forward-perp everywhere; once the hip→foot line points above the hip, forward-perp points DOWN, so
  the raised foot forced the knee under the hip line (the "knee bends up, not backwards" complaint
  at full reach) or stalled at the 150° flex cap ("didn't bend at all"). Above the hip plane the
  pole now bulges UP-and-forward (`up·forwardness + forward·height`): a real knee raise with the
  shin hanging under it, continuous with the bridge below the hip plane.
- **Screen-up ≠ ray-up.** A straight-UP screen drag rays slightly BEHIND the hip (grab-plane
  perspective), which reads as a backwards knee. `screenUpLegRaiseBias` in `ik.js` pushes rising
  foot targets forward (onset knee height, capped so hip flexion ≤ 100°): screen-up = forward leg
  raise, per the owner's rule.

Harness now reproduces the LIVE framing: `capture_frames.py grab --desktop --headroom 160 --size
561x1068 --scale 1.335 --vrm <persona>` (the `--scale` op serves `settings.avatar_scale` so scale.js
glides to the owner zoom and FAKE_DESK sizes the window exactly like the live desktop), plus a
`cir` touch-op (press → established UP-drag → elliptical loop → park) for circular-path evidence.
Gate refinements in the same commit: raised-knee exemption on `kneeFwdM` (a knee at hip height
bulges UP, not forward — never flag it as inverted), `bone-twist ≤ 25°` per frame, down-drag floor
exemption on the displacement gate, and hip-abduction read with +5° slack (the 45° cap is on the
hip→target direction; the thigh line may lean slightly further out with the knee bulge).

Acceptance (front camera = owner view, plus 90° check views; all kneeFwd > 0, zero inverted frames,
max twist 0°): A) foot dragged straight UP on screen → forward leg raise, knee forward and raised,
shin hangs under the knee; B) profile view, foot dragged horizontally toward her front → leg swings
forward from the hip, straight-ish while low, knee stays forward; plus circular path and hand
up/out/down (elbowFwd ≤ 0 everywhere). Per rig: Jahoda/Furina/sample 8/8 frames PASS each
(`~/.hermes/cache/scratch/grab_live/sheet_<rig>.png`; sample-only evidence in
`docs/evidence/grab_live_sample_sheet.png`).

## Sit on top of a window (BACKLOG item 7 follow-on, round T2 — 2026-11-18)

Status: **contract written 2026-11-18** (owner: "work on items 6, 7 and 9 overnight"; the follow-on scope — the
plan's "the same could work later for sitting on top of a window" — was the recommended option of a question
that timed out: default, owner skipped). Hyprland only, like the existing sit-on-edge; other desktops keep the
monitor-edge behaviour unchanged.

### What the owner gets

- Drag her so her hips come down onto the **top edge of another window** (e.g. the lower half of a vertical
  split, a floating terminal): she sits on it with her legs dangling over that window's title/content, exactly
  like sitting on the screen bottom. Lift her up (hips > `stand_gap` above) → she stands.
- Drag her **down through** the edge (hips more than `drop_through` = 60 px below the window top while still
  dragging) → she stands and slips off; the next edge below (another window or the monitor bottom) applies.
- If the window she sits on **closes, moves, resizes its top edge by ≥ `republish`, is minimised/goes to another
  workspace, or becomes fullscreen**, she stands up (no automatic window moves). Checked by a slow read-only
  poll (`sit_window_poll_s`, default 2 s) only while she sits on a window; never continuously otherwise.

### Rules

- **Edge candidates** (pure function in `riko/touch_desk.py`, fixture-tested): from ONE `hyprctl -j clients` +
  `-j monitors` read (the existing reader — no second hyprctl call per tick): the monitor's usable bottom (as
  today) plus the top edge of every OTHER client that is mapped, not hidden, on the active workspace of HER
  monitor (or pinned), not fullscreen, whose horizontal span overlaps her hips' x (the bbox `parts.hips` centre
  in screen px) by ≥ `sit_window_min_overlap` (default 40 px) on each side of the hips centre — i.e. the hips
  centre sits at least 40 px inside the window's left/right edges — and whose top edge lies inside her monitor's
  usable rect. Convert to window CSS px like `edge_y_from_hypr` (scale divided).
- **Pick** (revised 2026-11-19 after the owner's live test — see "Live fix" below): a window edge is a sit
  candidate while her hips are inside its **landing band** `[edge − sit_delta, edge + drop_through)`, or when
  the hips CROSSED the edge downward since the previous tick (previous hips above `edge − sit_delta`, current
  hips below it — the 4 Hz tick can't be relied on to catch the hips inside an 8 px band). Among candidates pick
  the edge nearest her hips; the monitor bottom is always the last candidate. A window that overlaps HER window entirely (she is in front
  of a maximised/tiled window) still counts — that's the normal tiled layout.
- **Geometry only:** window titles/classes are never logged, sent to the hub or shown; the tool log stays
  untouched. Works with desktop awareness off (it reads no titles), and `desktop.touch.sit_on_windows`
  (default **true**) turns it off.
- Reuse `SitWatcher` semantics and the existing page commands (`sit:<edge_y_css>` / `stand`) — **no page
  changes**. The page already pins hips to the line; the edge may now be anywhere in the window, not only near
  the bottom.
- The watcher still arms only during/after drags (3 s windows, as today) plus the slow poll while seated on a
  window. Zero hyprctl dispatches: this feature only READS.
- Verified with recorded fixtures (`tests/fixtures/hypr_real_*.json` shapes, extended with a split layout and
  a floating window) + fake runners + offscreen Qt only — never the live session. The owner does the live check.

### Ownership (round T2)

`riko/touch_desk.py`, `desktop.py` (SitEdgeMonitor), `character_config.yaml` `desktop.touch` keys
(`sit_on_windows`, `drop_through`, `sit_window_poll_s`, `sit_window_min_overlap`), `tests/test_touch_*`,
`tests/fixtures/hypr_*`, README touch section → **T2-sit** child. Nothing in `client/**` or `hub/**`.

### Live fix (owner report 2026-11-19)

Owner: "she started sitting, as it seemed like she was near the top edge of a window. I moved her, and now she
will not sit back down on that window." Cause in the first contract's own rule: an edge only counted while it was
at or below `hips − sit_delta`, i.e. the hips had to be caught by a 4 Hz tick within 8 px ABOVE the edge; a drag
that carries the hips past the edge between two ticks never sits, so the first sit was luck. Plus the "slipped
edge stays gone until a new drag window" rule must not outlive the drag that slipped (any release = a new
window). Required: crossing detection + landing band as above, slipped edges re-enabled on release, and a drag
replay test with REALISTIC hips traces (hips samples 250 ms apart moving 40–200 px per tick across the edge,
both directions, several speeds) proving: sits on every downward crossing, never on an upward pass, re-sits on
the same window after standing/slipping/re-dragging, and today's monitor-edge behaviour unchanged.



## Upper chest & lower waist touch zones + hover cursor (rounds TZ1 + TZ2 — 2026-12-11)

Status: **TZ1 approved by Opus 5.5 (`claude-opus-5-5` via Anthropic) 2026-12-11 — ready to merge to
`main`** (gates: pytest full run green, node js 499/499, browser-ext 59/59).
**TZ2 boundary shift approved by Opus 5.5 2026-12-11**: the band boundaries moved from the
implicit thirds (1/3, 2/3) to the exported constants `LOWER_WAIST_END = 0.3` /
`UPPER_CHEST_START = 0.7`, and the torso axis was extended to reach bust and groin (below).

### What the owner gets

1. **Two new touch zones** split out of the torso band: `upper_chest` (the top 30% of the
   torso axis, `t > UPPER_CHEST_START = 0.7` — the bust) and `lower_waist` (the bottom 30%,
   `t < LOWER_WAIST_END = 0.3` — the groin). TZ2 moved these boundaries off the implicit
   thirds (1/3, 2/3) onto the exported constants and extended the torso axis so the zones
   actually land on bust and groin: the axis now runs from `upperChest` (chest/neck fallbacks)
   down to `spine`/`hips` extended ~0.06 m below (into the groin), instead of stopping at the
   chest and spine bones. The **middle torso (`torso`) keeps today's behaviour exactly**:
   still-hold is `hold` (nothing special), a later move drags the window, rapid strokes tickle.
   Note: the middle-torso drag area is now the middle 40% of the extended torso axis (owners
   who previously dragged from the upper chest or lower waist now land in those touch zones
   instead).
2. **Configurable reactions** per zone — nothing hardcoded: `desktop.touch.zones.<zone>` in
   `character_config.yaml` (and shown in `character_config.local.example.yaml`) with:
   - `expression`: blendshape/expression name flashed on touch (`none` = off)
   - `animation`: `pose.react()` name played on touch (`none` = off)
   - `prompt`: optional text sent through the existing `/say` user-message path when set
     (`none` = off; zero network fetch when off)
   - `speak`: bool (accepts `true`/`on`/`yes` strings too) — when true, posts `/control/touch`
     to the hub for an in-character spoken reaction; when false, no `/control/touch` post is
     sent for that zone.
   - `enabled` (R2): master switch — `false`/`off`/`no`/inert spellings make the zone fire
     NOTHING (no expression, animation, prompt, speak or hub_event post). Absent = enabled.
   - `hub_event` (R2): optional payload string posted to the hub as `hub_event` on
     `/control/touch` (the point of the post when `speak` is false — a hub_event alone DOES
     post). Debounced per zone by `cooldown_ms`.
   - `cooldown_ms` (R2): per-zone hub_event debounce in ms; default 2000 when absent or
     invalid. Repeated touches on the same zone never spam the Hub within the window.
     Note: `_touchGate`'s 1.5 s per-part+kind floor overrides any `cooldown_ms` below
     1500 for repeats of the same kind — the page never posts faster than that anyway.
   **All default to `none`/`false`** — unconfigured zones are completely inert (no generic poke
   flinch, no hub post, no `/say` fetch).
3. **Hover cursor**: when `touchMode !== 'off'` (and outside `ANDROID`/`ROAM`), `pointermove`
   over `head`, `upper_chest` or `lower_waist` sets the canvas cursor to `pointer`
   (`CURSOR_HAND`, keeping tap zones distinct from drags); over the middle `torso`/`hips` to
   `move` (`CURSOR_DRAG`); during an active grab to `grabbing` (`CURSOR_GRAB`, set immediately
   in `startGrab` and cleared in `endGrab`/`hangRelease`/`pointercancel`/`blur`/`pointerleave`);
   and resets to `''` (default) when leaving interactive zones. Cursor words are constants in
   `client/js/touch.js`, never inline strings.

### Seams

- `client/js/touch.js`: `PART_PRIORITY` gains `upper_chest` and `lower_waist` (order:
  `…, head, upper_chest, lower_waist, hips, torso` — `upper_chest` and `lower_waist` sit on
  the `spine→chest` axis above the pelvis so they don't lose to `hips` overlap on hover while
  pelvis below `spine` still hits `hips`; `parts.hips` rect and `hips_y` seam are untouched).
  Pure exports: `torsoBandAt(t)` (TZ2: boundaries are the exported constants
  `LOWER_WAIST_END = 0.3` / `UPPER_CHEST_START = 0.7`, fractions of the torso capsule axis
  with t=0 at the hip end and t=1 at the chest end), `isZonePart(part)`,
  `zoneReaction(zonesCfg, part, kind)`
  (normalises string values via `trim().toLowerCase()`, rejects `''/'none'/'off'/'false'/'null'`),
  `hoverCursorFor(part, grabbing)`, and `CURSOR_HAND`/`CURSOR_DRAG`/`CURSOR_GRAB`.
- `client/js/pick.js`: the torso capsule stays ONE capsule (TZ2: `spine`→`upperChest`/`chest`/
  `neck`, with `hips` fallback if no `spine`; the hip-side end extended ~0.06 m below the bone
  origin via `aExt`, world −Y — the SAME extension `computeParts()` applies to its rect axis,
  so the capsule reaches the groin); `pickRay` attaches `band: torsoBandAt(t)` on torso
  capsule hits at the 0.3/0.7 boundaries (`part` stays `'torso'`; `pointerdown` and
  `window.rikoPick` both remap it).
- `client/index.html`: `computeParts()` builds the three stacked torso rects (`upper_chest`,
  `torso`, `lower_waist`) from the SAME extended axis as `pick.js` (TZ2: `upperChest` top
  endpoint, `spine`/`hips` bottom endpoint extended ~0.06 m below; hips fallback when no
  spine) split at the 0.3/0.7 constants — with the screen-y inversion fixed (screen y grows
  downward, so `upper_chest` is the TOP rect) — so hover rects and press rays agree;
  `parts.hips` is unchanged. `pointerdown` and
  `window.rikoPick` apply the same band remap. `pointerup` gates `postTouch` for zone parts on
  `zoneReaction(...).speak` (never unconditionally posting for inert zones, never double-posting);
  R2 widened that gate to `enabled && (speak || hub_event-due)` — see the R2 section below.
  `reactTo` handles zone parts FIRST via `zoneReaction` and returns — never falling through to
  the generic poke flinch. `pointermove` throttles hover cursor updates to rAF and skips when
  `touchMode === 'off'`.
- Config: `desktop.touch.zones` rides the existing `/settings` seam wholesale
  (`riko/viewer.py:_desktop_settings` passes `desktop:` through; tested with the merged config
  loader). Both `desktop.py` (`touch_control_cmd`) and `hub/server.py` (`post_touch`) accept
  arbitrary part names with no whitelist. `parts.torso` has no other runtime consumers
  (`pose.torso` is a separate 3D capsule; `touch_desk` reads `LIMB_PARTS` and `bbox['y']`).

### Rules

- Middle-torso drag/hold/tickle behaviour is regression-gated: existing `touch.test.js`,
  `touch_parts.test.js`, `pick.test.js`, `tests/test_touch_desk.py`,
  `tests/test_desktop_touch_glue.py` must stay green UNCHANGED in assertions.
- `parts.hips` rect and `hips_y` seam unchanged (sit watcher depends on them).
- No network fetch when zones are inert (`prompt: none`, `speak: false`).
- YAML reads bare `on`/`off` as bools — loaders accept bool and string.
- Commit after each green chunk on `feat/touch-zones-cursor`.

### Ownership (round TZ1)

| Path | Owner |
|---|---|
| `character_config.yaml`, `character_config.local.example.yaml`, `tests/test_touch_zone_config.py` | TZ1-fix-cfg child |
| `client/js/touch.js`, `client/js/pick.js`, `client/index.html`, `client/js/touch.test.js`, `client/js/pick.test.js` | TZ1-fix-client child |
| `docs/TOUCH.md`, merge gates | reviewer only |

## R2: configurable reaction hooks — review fixes (round R2, 2026-12-11)

Chunk 1 (`1298170`) shipped `enabled` / `hub_event` / `cooldown_ms` in the zone config;
Opus 5.5's review found five gaps, all fixed on `r2/fix`:

1. **`hub_event` never reached the Hub.** `desktop.py` `touch_control_cmd` read only
   `kind`/`part`/`hold_ms` and dropped the payload. It now reads `hub_event` from the
   POST body, normalises it to `str(...)[:200]` (or None when absent/empty) and passes it
   through `forward_touch` to the hub client's `touch()` — as a fourth argument only when
   present, so the pre-R2 3-arg forward wire format is untouched for every other post. The
   hub client receives it only when its signature accepts `hub_event` (an older hub client
   drops it silently instead of raising). `tests/test_desktop_touch_glue.py` asserts the
   payload survives `touch_control_cmd` (including truncation and non-string coercion).
   **Hub chunk (this commit):** `HubClient.touch` now takes `hub_event=None` and puts it in
   the `/api/touch` POST body; `/api/touch` reads it (200-char cap), appends
   `[hub event: <payload>]` to the reaction prompt via `hub/touch.reaction_prompt` and
   records it in the stored note's `meta.touch.hub_event` — the payload is now plumbed
   end-to-end, page zone config → Hub LLM.
2. **Double-post.** `pointerup` posted when `zr.speak`, and `reactTo` posted AGAIN when
   `hub_event` was set. The fetch is removed from `reactTo`; `pointerup` is now the single
   post site. The zone reaction is resolved ONCE in `pointerup` and passed to `reactTo`,
   which only plays the local reaction (expression/animation/prompt).
3. **`enabled: false` did not suppress the speak post.** `pointerup` now computes `zr`
   once and gates on `zr.enabled && (zr.speak || hubDue)` — a disabled zone posts nothing.
   **Explicit decision:** `hub_event` alone (with `speak: false`) DOES trigger a post —
   the hub event is the point of the post; the post carries `hub_event` in its extra
   payload and still goes through `postTouch`, so `_touchGate` (part+kind ≤ 1 per 1.5 s)
   and the `touchMode === 'off'` check keep applying.
4. **Cooldown logic unit-tested.** The per-zone debounce moved out of `index.html` into
   the pure helper `zoneHubDue(lastMap, part, now, cooldownMs)` in `client/js/touch.js`:
   returns true when the zone's hub_event may fire now and stamps `now` into the map;
   false inside the window; invalid `cooldownMs` falls back to 2000 ms. Tested in
   `touch.test.js` (first touch, inside window, window edge, cooldown 0, invalid values).
   **Stamp fix (this commit):** the stamp is consumed at check time, so a post swallowed
   by `touchMode === 'off'` or the `_touchGate` debounce would burn the zone's cooldown
   for nothing. `postTouch` now returns a bool and `pointerup` restores the previous
   stamp via `zoneHubRestore` when the post never went out — the stamp only stands when
   the post actually went out.
5. **Docs.** The `/control/touch` and `/api/touch` seam payload lists above now carry
   `hub_event?`, and the zone field list carries `enabled` / `hub_event` / `cooldown_ms`.

Ownership for this fix: `client/js/touch.js`, `client/index.html`, `client/js/touch.test.js`,
`desktop.py`, `tests/test_desktop_touch_glue.py`, `docs/TOUCH.md`. The hub-side acceptance
of `hub_event` in `/api/touch` (hub client, `hub/touch.py`, `hub/server.py`) landed in the
same commit: `hub_event` is now plumbed end-to-end — `HubClient.touch(hub_event=...)` →
POST body → `/api/touch` → reaction prompt + note meta. `forward_touch` keeps the
signature shim so an older hub client still drops the payload silently instead of raising.

**Chunk 2 — Wayland QRegion mask edge padding (round R2, 2026-12-11).** The band
mask's input region padded only its TOP edge (`BAND_TOP_PAD = 16`); on Hyprland the
`wl_surface.set_input_region` hand-cursor hover could register with 1-frame clipping
at the mask edge between the ~10 Hz bbox rebuilds. The fix grows the `hit_extras`
islands (speech bubble, ticker button) by `BAND_SIDE_PAD = 8` px left/right,
`BAND_ISLAND_TOP_PAD = 8` px up and `BAND_BOTTOM_PAD = 8` px down, clamped to the
window bounds. The main band rect needs no slack: it is full-width and
bottom-flush, so her sides and bottom are never mask edges, and its top — the one
edge that tracks her silhouette — already carries `BAND_TOP_PAD`.
`interactive_at` is aligned with the padded island rects (same three pads), so a
press in the 8 px ring around the bubble is treated as interactive (page), not as
an off-limb window drag. `desktop.py:rebuild_band_mask` needs no change: it unions
whatever rects the pure helper returns into the QWindow mask. Tests:
`tests/test_bubble_band.py` (padding applied, clamped) + `tests/test_touch_desk.py`
(`interactive_at` ring).

### R3 hub notes (superseded by R4)

R3 shipped per-zone VERBATIM replies (`touch.zone_replies`, stored and
spoken as-is with no LLM call); R4 replaced them with per-zone feelings
the model reacts from — see "R4 zone feelings" below.

### R4 zone feelings

Per-zone FEELINGS the model reacts from — "make it more natural and model
driven; let it decide the response based on the emotions/feelings set for
each area".

**Settings shape.** `touch.zone_feelings` is an object with exactly the two
zone keys `upper_chest` and `lower_waist`, each a string (default `""` =
off). PUT `/api/settings` validates exactly like R3's `zone_replies` did:
the value must be an object, unknown keys are a 422, values must be
strings, control characters are stripped and the value trimmed on save,
more than 300 characters is a 422 (never truncated), partial updates merge
per key, and `""` clears that zone. `GET /api/settings` reports
`touch.zone_feelings` plus a per-zone `touch_source.zone_feelings`
(`saved`/`default`). A PUT carrying `touch.zone_replies` is a 422 with
"touch.zone_replies was replaced by touch.zone_feelings"; any stored R3
leftover is dropped on the next touch PUT and ignored on read. The hub
page's Touch card carries the two feeling inputs; a field changed to blank
sends `""` so the hub clears it, and Save stays disabled until the
settings loaded.

**Zone rule** (`/api/touch`, part in the zone parts AND kind in
pat/poke/tickle):

| condition | behaviour |
| --- | --- |
| non-blank feeling | the one-sentence LLM reaction turn, gate run with `force_speak=True` — speaks regardless of `speak` (true/false/absent); the feeling is quoted into the reaction prompt |
| no feeling, `speak: true` | the existing one-sentence LLM reaction turn |
| no feeling, `speak: false` | fast silent answer: reason `silent_kind`, note row, no LLM |
| `speak` absent | pre-R3 behaviour, unchanged |

The reply rides the normal `parse_emotion`/`parse_actions`/`speech_text`
pipeline (reason/detail `llm`); both the note row and the assistant row
carry `meta.touch.zone_feeling = true` — the feeling TEXT itself is never
stored in meta. Non-zone parts, the other kinds and `hub_event` (R2, still
folds into the prompt and note meta) are unaffected.

**Cooldown is shared, mode off wins.** Zone reactions count as spoken
touch reactions and ride the same `cooldown_s` / `max_per_10min` window as
every other touch reaction; mode off, cooldown, limit and busy still beat
the forced speech. *(Superseded by R5 below: the zone lane now carries its
own shorter cooldown set; mode off and busy still win in both lanes.)*

**Behaviour change: zone taps now wait for the LLM.** The verbatim path is
gone, so a zone tap with a feeling set blocks on the model turn and can
come back silent (`llm_error`) instead of always answering.

**Every touch LLM turn now gets the emotion-tag rule and the action
list** (deliberate behaviour change): the touch system message is
persona prompt + `_emotion.PROMPT_RULE` (when the persona has emotes on) +
the touch system line, and with a connected body client ONE system message
after the history carries `_body.body_prompt(...)` with kept moves as
`custom_actions` and drafts as `draft_actions` — the same split chat's
volatile block makes — while `parse_actions` still receives every playable
name.
The touch prefix guarantee is "touch prefix identical across touch turns
with/without a feeling" (the touch system message never shared chat's
prompt cache, so bytes only need to be stable across touch turns).

### R5 zone cooldown (round R5, 2026-12-11)

**Live evidence:** most zone taps answered `cooldown` because
`touch.cooldown_s` (45 s default) and `max_per_10min` (4) are shared by
every spoken touch on any part — one head pat held the chest and waist
zones back for 45 s. The zones now run in their own cooldown lane.

**Lane choice** uses `zone_feel_flag`, not part alone: a tap is in the
ZONE lane only when its part is in `ZONE_PARTS` (upper_chest,
lower_waist), its kind is in `ZONE_KINDS` (pat/poke/tickle) AND the zone
has a non-blank saved feeling. Both zones SHARE the one zone lane. Hold /
grab / release on a zone, blank-feeling zone taps and R3 `speak:true`
taps stay in the GENERAL lane. `_touch.gate`'s signature and order
(mode -> cooldown -> limit -> busy) are unchanged; the server passes the
lane's values for `cooldown_s`, `last_spoken_iso`, `spoken_in_window` and
`max_per_10min`. Contract reasons are unchanged (`cooldown` / `limit`).
Every note row and touch meta row records `"lane": "zone"|"general"`.

**Settings** `touch.zone_cooldown_s` (number 0-3600, stored float) and
`touch.zone_max_per_10min` (int 0-100) validate exactly like
`cooldown_s` / `max_per_10min`; a 422 leaves the stored touch settings
untouched. Defaults: `zone_cooldown_s` 10.0 and `zone_max_per_10min` 20
in BOTH branches of `_touch.defaults_for` — the SAME in every mode — so
`SETTINGS_DEFAULTS` / `TOUCH_SETTINGS_DEFAULTS` pick them up,
`touch_source` reports them via the existing flat loop and
`{"touch": true}` reset restores both. `zone_max_per_10min` 0 means the
zone lane never speaks. The hub page's Touch card carries the two inputs
(`tchzcool` / `tchzmax`) in the zone feelings row, loaded/sent exactly
like `tchcool` / `tchmax` (blank = skip).

**The lanes do not feed each other:** a zone reply counts toward the zone
lane only (`meta.touch.zone_feeling` marks it), a general reply toward
the general lane only. A zone tap speaks while the general cooldown is
active and vice versa; the general limit being exhausted does not hold a
zone tap, and the zone limit being exhausted does not hold a pat. Mode
off and busy win in BOTH lanes (gate order unchanged).

**Time-bounded window fix:** `store.spoken_touch_times(persona, *,
lane="general", since_iso=None)` replaces the old newest-60-rows scan
(including silent rows, which could push a spoken row out of view and
silently expire the cooldown). The scan is bounded in SQL by
`created_at >= since_iso`; the server passes since = now -
max(RATE_WINDOW_S, that lane's cooldown_s). Lane "general" excludes rows
with `meta.touch.zone_feeling` true, lane "zone" returns only those;
`since_iso=None` means no bound (still correct). Default call
`spoken_touch_times(pid)` = general lane.

### R3 client notes (round R3, 2026-12-11)

**Zone presses no longer drag the window; enabled zone taps always post.**
Owner report: tapping upper_chest/lower_waist "sometimes a pointerdown line
appears, sometimes it drags" and she never responds. Root cause: the page
does post parts.upper_chest / parts.lower_waist via /control/bbox
(computeParts splits the torso rect into three edge-adjacent bands), but
riko/touch_desk.py's LIMB_PARTS allowlist never grew them, so limb_rects()/
interactive_at() were always False over the bands and desktop.py consumed
every zone press as startSystemMove; the page's post was additionally gated
on `speak || hub_event`, so default zones never posted either.

1. **Arbitration rule — LIMB_PARTS vs interactive zones.** touch_desk.py now
   has `ZONE_PARTS = {upper_chest, lower_waist}` with `zone_rects()`/
   `zone_at()`; `interactive_at()` accepts those rects, so a zone press
   DEFERs exactly like a limb press. Zones are deliberately NOT in
   LIMB_PARTS / limb_at() (other callers treat limbs as grabbable) and
   torso/hips stay out, so the middle torso keeps its instant-drag feel.
   Zone rects are tested with exact containment (no band slack): the bands
   share their edges at the rounded y1/y2 boundaries, so slack would
   swallow the torso drag band.
2. **DEFER/drag escalation is intended.** A zone press that moves > MOVE_PX
   (6 px) within HOLD_MS (250 ms) still escalates to startSystemMove —
   zones are press targets, not drag anchors. A still hold >= 250 ms on a
   zone ends as the page's press-end kind 'hold' (zones are not in
   GRABBABLE): no grab, no post; the desk arbiter goes GRABBED and the
   release is 'none'.
3. **The speak flag wire.** pointerup resolves the zone reaction once and
   posts through the pure helper `zonePostExtras` (client/js/touch.js): an
   ENABLED zone always posts carrying speak (zoneReaction(...).speak, bool);
   a DISABLED zone never posts; hub_event folds into the extra payload only
   when zoneHubDue is true (zoneHubRestore for swallowed posts is kept);
   _touchGate and the touchMode check still apply. The kind is the
   recogniser's ev.kind (a zone tap reads 'poke') — nothing forces it.
   desktop.py touch_control_cmd reads speak as a bool for zone parts only
   (absent = pre-R3 wire form), forward_touch_call passes it with the same
   signature-inspection shim as hub_event, and HubClient.touch(speak=None)
   puts it in the /api/touch body only when not None. Whether she answers
   is the hub's call: its Settings → Touch zone feeling or
   speak:true — speak no longer gates the post itself.

### R6 lower waist pick (round R6, 2026-12-11)

**A groin tap now resolves to lower_waist on the page, agreeing with the
desk arbiter.** Owner report: clicking the groin let the desk press through
(riko/touch_desk.py interactive_at/zone_at accepted the posted lower_waist
rect) but the hub logged 'poke hips' — on the page the capsule raycast won
over the rects and the nearest collider there is the pelvis sphere /
upper-leg capsules (part 'hips' in client/js/pick.js), so resolvePickPart
returned 'hips' and the lower_waist zone never fired.

**The rule (resolvePickPart in client/js/touch.js):**

- a limb ray (part in GRABBABLE: head/hands/arms/feet) passes through
  unchanged — the capsule decides;
- a 'torso' or 'hips' ray hit whose point lies inside a zone rect
  (inZoneRect — inclusive [x, x+w] x [y, y+h] containment on the posted
  upper_chest/lower_waist rects, the same test the desk's zone_at runs)
  acts on that zone;
- otherwise today's behaviour: the torso axial band remap (TZ1/TZ2 — a
  band outside every zone rect stays that band), else the ray part; no
  ray -> the 2D hitTest.

When both zone rects contain the point, upper_chest wins (the
deterministic order matches ZONE_PARTS/PART_PRIORITY). _grabAnchor still
anchors only when the ray part equals the resolved part, so a
zone-overridden press carries no grab anchor.

**Why:** the desk arbitrates the press on the POSTED rects (zone_at), so
the page's pick must agree with them; otherwise the capsules shadow the
zones at the groin and the two sides disagree about the same press.

**Hover stays rect-based:** the hover cursor still comes from hitTest +
hoverCursorFor (unchanged) — only the press resolution gained the zone
override.

**Caveat — not an exact guarantee:** the desk checks the LAST POSTED bbox
seam while the page checks a fresh computeParts() at press time; the two
rect sets can disagree by about a frame at band edges (a press right at a
band boundary may pass the desk's test and resolve to a different zone, or
vice versa, when she moves between the post and the press).

### R7 zone names (round R7, 2026-12-11)

**Editable display names for the two touch zones.** The internal ids
`upper_chest` / `lower_waist` stay the contract everywhere — the page
posts them, the desk arbitrates them, the logs and history store them —
only the NAME the model is told (and the hub page shows) is editable.

**Settings shape.** `touch.zone_names` is an object with exactly the two
zone keys, each a string (default `""` = the built-in name). PUT
`/api/settings` validates exactly like `zone_feelings`: object of known
zones only (unknown key 422), strings only, cleaned with
`_touch.clean_zone_name` (each control-char run becomes a single space,
whitespace collapses, trim), length checked AFTER cleaning — more than
`ZONE_NAME_MAX` (40) chars is a 422, never truncated; partial updates
merge per key; `""` clears that zone back to the built-in name.
`GET /api/settings` re-cleans on read and reports per-zone
`touch_source.zone_names` (`saved`/`default`); `{"touch": true}` reset
restores the blanks. The hub page's Touch card carries the two name
inputs (`tchnup` / `tchnlow`, maxlength 40, placeholder = the built-in
name) above the feeling inputs; the feeling labels (`tchlup` / `tchllow`)
read '<Name> feeling' (capitalised, built-in fallback) and follow the
name input live via textContent.

**Where the name goes.** `/api/touch` computes
`part_label = _touch.zone_label(part, cfg['zone_names'])` ONLY when the
part is in `ZONE_PARTS`, for EVERY kind that reaches the LLM — including
a chatty-mode hold/release on a zone — and passes it to
`reaction_prompt(..., part_label=...)`, which re-cleans it and renders
`(the <label> specifically)` in the per-turn touch USER line, unquoted,
keeping 'the'. `part_label=None` (non-zone parts, or no name) keeps the
prompt byte-identical to the pre-R7 form. The label never rides the
system prompt: the touch system message is byte-identical with and
without a custom name.

**Meta rule.** Both the note row and the assistant row record
`meta.touch.part_label` = the CLEANED custom name, only when a custom
name was applied (gated rows — cooldown, silent — included); absent when
the name is blank. The name text otherwise never leaves the settings.

**Unchanged by design.** The grey history note (`note_text`) never
mentioned the part and still does not. `hub_event` payloads are
client-configured (character_config.yaml zone fields) and may carry the
old wording — out of scope for this round.
