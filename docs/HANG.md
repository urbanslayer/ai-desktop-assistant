# Hang from the hand + single-click headpat (round HG1)

Status: **owner-requested 2026-12-10, round HG1 dispatched** (HG1-A hang, HG1-B headpat, in parallel).

## What the owner gets

1. **Hang from her hand.** Hold her hand (or forearm) until the grab engages (the normal ~250 ms still
   hold), then pull the cursor away past her arm's reach: she lets herself be lifted. The window now
   follows the cursor exactly like a body drag does today, and she **hangs from the held hand**: arm
   straight up over her head, body hanging plumb under the hand, free arm and legs dangling, and she
   **swings like a pendulum** when you move her sideways (lags behind, overshoots, settles). Release the
   button: she drops back onto her feet in the window (small landing dip) and the sit-edge watcher runs as
   after any drag, so dropping her onto a window/monitor edge sits her like today.
2. **Single-click headpat.** One click on her head is a pat (today it needs two taps or a stroke).

## Owner decisions

- Hang only from arm grabs (`hand_l/hand_r/arm_l/arm_r`); legs/head grabs never lift her.
- The pull-away threshold must not fire during normal in-reach grabs: cursor beyond the arm's clamp
  by > `HANG_PULL_PX` (start 70 px, scaled with avatar scale) for >= 100 ms.
- The window drag itself is the compositor's (`startSystemMove`, same feel as a body drag). No per-frame
  hyprctl dispatches (Hyprland stability rule). At most ONE window shift at hang start (gesture boundary).
- `?ik=analytic`, normal grabs, body drags, sit, pat/poke/tickle otherwise unchanged.
- Android/phone builds: no hang (no window).

## Design (HG1-A)

### Page (`client/js/hang.js` new, pure; `pose.js` hook; `index.html` wiring)

- **Trigger** (pure `hangShouldStart(state)`): active arm grab, raw cursor beyond the reach-clamped target
  by > threshold for >= 100 ms. Page then: ends the limb grab internally (no grab-release reaction),
  computes the **pivot** = window-local px where the held hand will be in the hang pose, and asks the
  desktop to start hanging, passing the pivot and the current cursor (window-local px).
- **Pose** (procedural, every frame from the rest pose, clamped offsets, never accumulated):
  held arm raised overhead (straight, elbow flex <= 15 deg, shoulder bone elevated), whole body rotated in
  the screen plane about the held hand by the pendulum angle so the centre of mass hangs below the hand,
  torso slight side bend toward the held arm, head tilts up/toward the hand (no neck/chest shear beyond
  the existing caps: owner's garments skin to neck/upperChest), free arm hangs relaxed, legs hang with
  small knee flex and toes down, secondary lag on legs/free arm (spring). Expression: surprised for
  ~1 s, then flustered/happy (existing `motion.applyEmotion` names only).
  Blend in 0.25 s from the grab pose, out 0.35 s on release + landing dip.
- **Placement**: the model root is translated/rotated inside the window so the pivot stays at a fixed
  window-local px for the whole hang (the hand never drifts from the cursor). Restore the normal framing
  exactly on exit (feet anchor, scale, camera untouched).
- **Pendulum** (pure, fixed-step 120 Hz, deterministic): `θ'' = −(g/L)·sin θ − c·θ' − a_x·cos θ / L`,
  L = hand→hips distance in metres, a_x = horizontal window acceleration (px→m via the current px/m),
  damping so a single flick settles within ~2.5 s, |θ| <= 40 deg. Vertical acceleration adds a small
  stretch/bob only. Input: window position samples pushed by the desktop
  (`window.rikoHangMove(x, y, tMs)`, screen px), smoothed (no derivative spikes from a single sample).

### Desktop (`desktop.py`, `riko/touch_desk.py` pure parts, `riko/viewer.py` route)

- New page→desktop seam `POST /control/hang {state:'start', pivot:[x,y], cursor:[x,y]}` (follow the
  existing `/control/*` → desktop bridge pattern, e.g. `/control/avatar-scale`).
- On `start` while the left button is still held (`PressArbiter` in GRABBED): shift the window ONCE so
  `pivot` lands under the cursor (a single geometry change via the existing sizer/move path), then
  `startSystemMove()`; arbiter state → HANGING. While HANGING, forward window moves (Qt `moveEvent`
  or a 60 Hz `win.pos()` poll, reads only) to the page via `runJavaScript('rikoHangMove(...)')`,
  coalesced to <= 60 Hz.
- End: button release / end of the system move (whatever the existing body-drag path already detects)
  → `rikoHangEnd()` to the page, arbiter IDLE, arm the sit watcher exactly like the drag release path.
  Safety: page ends the hang by itself if no move sample arrives for 1.5 s and `pointerup` was seen, and
  on any `pointerdown`.

## Design (HG1-B)

`TouchRecogniser.tap('head')` returns `{kind:'pat'}` immediately on the first tap; further taps inside
TAP_GAP_MS keep patting (each one re-triggers the visual reaction) while `/control/touch` stays debounced
as today (same part+kind <= 1 per 1.5 s). Head still-hold >= 250 ms is still a head grab. Visual: the
existing `headTilt` lean + happy; add a short eyes-closed happy squint if the expression set has one.

## Acceptance (reviewer re-runs)

- Node: new `hang.test.js` (trigger thresholds incl. "in-reach grab never hangs", pendulum determinism,
  settle time, |θ| clamp, pose: hand at the pivot within 1 px-equivalent, centre of mass below the hand
  at θ=0 within 2 cm, elbow flex <= 15 deg, rest restore exact after exit, VRM1 + VRM0-mirrored + sparse
  rigs), touch recogniser tests updated; `pose_grab_anat.test.js` + `motion.js` unchanged unless a hook
  is unavoidable (then justify).
- Python: pure arbiter/geometry tests in `tests/test_touch_desk.py`; route test for `/control/hang`.
- Headless capture scenario `hang` (`capture_frames.py`): grab hand, pull away, inject synthetic window
  move samples (sideways flick), frames at hang start / mid-swing / settled / after release; zero console
  errors. Live desktop check is the owner's.
- Full node + full pytest green.

## Ownership

| Files | Owner |
|---|---|
| `client/js/hang.js`, `hang.test.js`, `pose.js` hang hook, `index.html` hang wiring, `client/tools/capture_frames.py` `hang` scenario, `desktop.py`, `riko/touch_desk.py`, `riko/viewer.py`, `tests/` for these | HG1-A |
| `client/js/touch.js`, `touch.test.js`, `index.html` `reactTo` pat branch only | HG1-B |
| this doc, `docs/TOUCH.md` status lines | reviewer |
