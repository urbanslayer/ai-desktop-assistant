# Dancing to music (round D1)

Status: **D1 DONE 2026-11-24** (merged f62cf77; 6 moves gated on sample, Jahoda and Furina; owner live test pending). Owner request: "when music is playing, the
avatar should dance along; small movements are fine; a set of pre-created default movements is fine."

## Owner decisions (2026-11-24)

1. **When:** she dances only while music plays on HER OWN desktop player: the Spotify Connect device
   named by `desktop.music.device_name` (default `"Riko"`, the Soloist player you hear from the PC).
   Music on the phone, an Echo or any other device does not make her dance.
2. **Tempo:** preset moves at a FIXED tempo (configurable BPM). No beat detection in D1. Listening to
   the player's audio stream for tempo/beat sync is backlog (docs/BACKLOG.md "Dancing to music", tier 2).
3. **While she talks or listens:** she keeps dancing, but smaller (a gentle sway), and goes back to the
   full dance when the turn ends.

## Behaviour

- **Starts** within ~1 s of the page learning that the Riko device is playing (the page already gets
  `music:state` within ~1 s via the Soloist fast path; phone-started playback on the Riko device within
  the hub idle watch). **Stops** (fades out over ~1 s, back to her normal idle) on pause, stop, track
  ended with nothing next, playback moving to another device, the toggle turning off, or the hub
  reporting nothing playing. Track changes do not stop the dance.
- **Small movements.** It is a groove, not a show: feet stay planted (no travel, no jumps), she stays
  inside her window at every frame, and her face is never hidden by her hands.
- **Preset moves** (at least 5), rotated so it doesn't look like one loop: e.g.
  1. `sway` — weight shift side to side on the beat (hips roll/side shift, opposite head tilt);
  2. `bob` — knees bounce on every beat (small hips dip, legs bend via the planted-feet leg IK);
  3. `shoulder_bounce` — shoulders/upper arms pop alternately, hands loose at the sides;
  4. `hip_twist` — small hips yaw left/right on the half-bar with the arms swinging opposite;
  5. `arm_pump` — forearms bent, small alternating pumps at waist height, light bob;
  6. (optional) `head_nod` — head nods on the beat with a slow sway (also the "gentle" base).
  A move lasts a whole number of bars (default 8 bars = 32 beats at 4/4), then crossfades over one beat
  into the next. Order is shuffled without immediate repeats; the first move after start is `sway` or
  `bob` (easy entry).
- **Fixed tempo:** `desktop.music.dance_bpm` (default 112, clamped 70-160). All moves are functions of
  beat phase, so changing BPM only changes speed.
- **Intensity:** 1.0 while `idle`; ~0.35 ("gentle sway", arms nearly still, only sway/head nod
  components) while `listening`, `hearing`, `thinking` or `speaking`; back to 1.0 on `idle`. Intensity
  changes ease over ~0.5 s, never jump.
- **Precedence (dance yields, never fights):** a one-shot or looped gesture (wave, think, talk
  gestures, reply `[act:…]` actions), a self-made keyframe animation or generated VRMA clip, a limb
  grab, sitting on a screen edge, and a roam walk all own the body; the dance fades to 0 under them
  (~0.3 s) and back in afterwards. While dancing, the director's autonomous idle gestures (stretch /
  look_around / fidget / hair_touch) and roam walks don't start (dancing IS her idle activity); asked-for
  and forced actions still play immediately, exactly as today. Gaze/blink/breath keep running.
- **Toggle:** `desktop.music.dance: true` (default on). The tray Music menu gets a "Dance to music"
  checkbox that overrides the config once clicked, persisted in the appstate like the other tray
  toggles (`RIKO_APP_STATE_DIR` override; tests never read the owner's file).

## Seams

- **Desktop decides "should she dance"** (one place for the device rule): `riko/music/dance.py` (pure)
  `should_dance(snap, enabled, device_name) -> bool` = enabled AND `snap.playing` AND
  `snap.device` equals `device_name` (case-insensitive, trimmed). Reuse/mirror
  `riko/music/mpris.py qualifies(..., mode="riko", ...)` semantics; never compare persona names.
- **Live bug D1.1 (2026-11-24, owner: "playing a track via Riko, she does nothing"):** the hub's
  `now_playing` snapshot ALWAYS had `device: ""` — `track_snapshot()` reads `cp["device"]`, but
  Spotify's `GET /me/player/currently-playing` has no `device` object (only `GET /me/player` does).
  Live `GET /api/spotify/now-playing` while Soloist played on "Riko": `playing: true, device: ""`. So
  `should_dance` was never true, and MPRIS mode `riko` has the same latent bug. Both suites were green
  because every fake snapshot carried a device name the real API never sent. This contract rule was
  written without checking the real payload; fixed rule:
  - **Hub (D1.1-hub):** the snapshot comes from `GET /me/player` (same `is_playing`/`item`/
    `progress_ms`/`context` fields PLUS `device {id, name, is_active, type, ...}`; 204/empty = nothing
    playing), so `device` is the real active device name. Scope `user-read-playback-state` is already
    granted. Fakes/fixtures use the `/me/player` shape, and a test asserts the snapshot's `device`
    comes from it.
  - **Desktop (D1.1-desktop):** "her player is playing" = snapshot `playing` AND (snapshot `device`
    matches `device_name` OR, when the snapshot has no device, the LOCAL Soloist feed says Soloist is
    the active device — the same signal ducking uses). A snapshot naming ANOTHER device never dances.
    The Soloist feed's active-state changes also re-evaluate the verdict (playback moving to/from the
    PC). MPRIS `qualifies(mode="riko")` gets the same local fallback.
- **Desktop → page command:** `dance:state {"on": bool, "bpm": int}`, emitted
  - on every `_emit_music_state` (the reconciled snapshot, all paths: Soloist fast path, hub event,
    seed), only when the value changed;
  - on toggle change;
  - once when the page reports ready (page opened mid-song), alongside the existing music seed.
  The desktop's command handling/forwarding must pass the new `dance:` prefix to the page (test that
  the desktop actually emits the page command, not only that the page handles it).
- **Page:** `client/js/dance.js` — PURE (no three.js, no DOM), node-testable:
  - `danceState()`, `setOn(state, on, bpm, now)`, `setStatus(state, status, now)`,
    `setBusy(state, busy, now)` (gesture/keyframe/grab/sit/walk owns the body),
    `sample(state, now) -> { weight, move, beat, offsets }` where `offsets` are small rotation
    offsets (radians, per bone name: hips, spine, head, left/right upperArm/lowerArm) plus `hipsY`
    (metres, ≤ 0) and `hipsX` (metres) — composed by the page as clamped quaternion offsets on top of the
    rest pose, the same way motion.js does breath/sway (never `+=` per frame).
  - `index.html` wiring: parse `dance:state`, feed director status + busy flags, apply `offsets` in
    the pose stage before `vrm.update()`, and drive any hips dip through the existing planted-feet leg
    IK (`client/js/legs.js`; docs/SELF_ANIMATION.md "Hops bend the legs") so knees bend instead of the
    body sinking straight-legged.
  - Director: while dancing, suppress autonomous idle gestures and roam starts; forced/asked-for
    actions unchanged. Keep the director pure.

## Limits (gates)

Relative to the rest pose, every frame, both intensities:
- `neck` never rotated; head yaw ≤ 0.25 rad, pitch within -0.15..0.2, roll ≤ 0.12 (inside the motion.js
  head limits); spine/chest ≤ 8° total (garments on VRM 0.x rigs shear on neck/chest rotation, so the
  torso motion comes from the hips); hips yaw ≤ 0.25 rad, roll ≤ 0.12 rad.
- hips dip `hipsY` within -0.04..0 m, side shift `|hipsX|` ≤ 0.03 m; feet stay planted: each foot's
  world position drifts ≤ 1.5 cm from its pre-dance position (measured on the rig).
- upper arms ≤ 0.6 rad from rest, forearm bend ≤ 1.6 rad; hand NDC inside the canvas with ≥ 5 %
  margin; head top and feet inside the canvas in every captured frame.
- no accumulation: after 10 simulated minutes at 60 fps cycling idle → speaking → idle → busy → off,
  every bone returns to rest (± 1e-4 rad) within 1.5 s of `on:false`.
- visible but small: at intensity 1.0 the head moves ≥ 2 % of standing height peak-to-peak over a bar
  (it must READ as dancing), and gentle mode ≤ 40 % of the full-mode head travel.

## Round D1 ownership (one client-side child)

| Files | Owner |
|---|---|
| `client/js/dance.js`, `client/js/dance.test.js`, `client/index.html` (dance wiring only), `client/js/director.js` (+ tests), `client/tools/capture_frames.py` (`dance` scenario) | D1 |
| `riko/music/dance.py`, `riko/session.py` (emit), `desktop.py` (tray item + command forwarding), `riko/appstate.py` use, `character_config.yaml` (`desktop.music.dance`, `dance_bpm`), `tests/test_dance*.py`, `tests/conftest.py` (only if a new state override is needed) | D1 |
| `docs/DANCE.md` | reviewer (child reports contract concerns instead of editing) |
| `hub/**` | untouched (no hub change in D1) |

## Not in D1 (backlog)

- Tier 2: beat/tempo sync by listening to the player's own PipeWire stream (identify by Soloist's
  process binary/PID, never `application.name`), BPM + beat phase fed into `dance.js`.
- Letting her mention or choose the dance ("want me to dance?"), a hub prompt line about it.
- Dancing to music on other devices.
