# Dancing to music (round D1)

> **Round MA6a (docs/MUSIC_ASSISTANT.md "MA6"):** "her own player" is the
> PC's Music Assistant player (MA4 source, `source: "music_assistant"` naming
> the registered player, playing). The retired Soloist/spotifyd "Riko" player
> and its local-active witness are gone: a Spotify snapshot never starts the
> groove (`riko/music/dance.py should_dance(snap, enabled, ma_player)`).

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

- **Round MA4 source (docs/MUSIC_ASSISTANT.md "Round MA4"):** the PC's OWN Music Assistant player
  (the MA desktop companion) is a second now-playing source. The desktop asks the HUB
  (`GET /api/music-assistant/client-player`) for that player's state; the companion's MPRIS is never
  used, because it mirrors whatever queue the companion controls (the Show's too). The session gets a
  snapshot with `source: "music_assistant"` while that player plays or is paused with a title.
  `should_dance(..., ma_player=<registered name>)` dances to it only while it PLAYS and names that
  player, never with the Spotify device rule. It wins over Spotify for ticker + dance while playing
  (or paused while Spotify isn't playing). The ticker button then controls it via the hub's MA control
  route.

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

## Round D2: livelier arms, more sway, one-knee bends (owner feedback 2026-11-24)

Status: **D2 DONE 2026-11-24** (merged fb4dd7b; owner live test pending). Accepted deviations: hand lateral distance is per-rig (up to ~2.6 head-widths on long-armed rigs, judged visually); Jahoda toe drift 1.59 cm vs 1.5 cm; `arm_wave` dropped (second whole-arm move = backlog).

Owner, after the first live test (she dances): "her arms are too static; she should move her arms slightly
as well and move side to side more instead of just up and down, and occasionally only bend one knee. Arm
move can be slow up and down of her lower arms, or larger movements occasionally with her whole arm. Open
hands, fingers spread, lower arms up, bent at elbows and moving side to side so her hands are almost level
with the lower part of her head." Reference: a YouTube clip (t=481-494 s) of a hologram character dancing;
reviewer's frame analysis below (frames kept in the reviewer's scratch dir only, never in the repo).

### Reference move: `hands_up_sway` (from the clip, measured by eye on 1/6 s frames)
- Upper arms out ~40-50 deg from the torso (in the frontal plane, slightly forward), elbows bent ~90-100 deg,
  forearms pointing up and a little outward; hands OPEN, palms forward, fingers spread, at chin / lower-face
  height, about 1-1.5 head-widths out to the side of the head (never in front of the face).
- Both hands travel side to side TOGETHER with the body sway (same direction), ~0.5 head-width each way,
  one side per beat pair (~0.8-1 s per side at the clip's tempo); small wrist/forearm wiggle on the beat.
- Hips sway clearly side to side under it with a weight shift: the weight goes onto one leg (straight) while
  the other knee bends forward/inward (one-knee bend), then it swaps. Head tilts slightly toward the weighted
  side.

### Changes
1. **Arms never static.** Every move gets a slow forearm motion: elbows bend up/down (lower arms rise and
   fall, ~0.3-0.5 rad elbow travel), alternating or together, at half or quarter tempo. Gentle mode
   (talking/listening) keeps a small version (≤ 40 % of full).
2. **Occasional big arm moves.** `hands_up_sway` (above) is a new preset and comes up regularly: about
   every 2nd-3rd move slot, never twice in a row. `hands_up_sway` is THE D2 whole-arm move; a second
   whole-arm move (something like `arm_wave`: arms out to the sides at shoulder height, slow wave through
   the elbows/wrists, or alternating arm raise to head height) is backlog — the first `arm_wave` attempt
   never read distinct from `hands_up_sway` on the real rigs (arms went straight up overhead), so it is
   out of the rotation. Big arm moves are full intensity only; in gentle mode they fall
   back to the forearm motion.
3. **More side to side.** Side sway is the main motion, up/down is secondary: hips side shift up to
   ±0.06 m (was ±0.03), with hips roll following the weight shift and the head counter-tilting a little.
   Every move has some side-to-side component.
4. **One-knee bends.** Occasionally (several times per move slot, and always in `hands_up_sway`) only ONE
   knee bends: weight on the other, straight leg, the bent knee goes forward (anatomical bend, knee in
   front of the hip-ankle line), that hip drops slightly (pelvis roll), the foot stays planted (toe drift
   ≤ 1.5 cm; a heel lift up to 3 cm on the bent leg is allowed). Alternate sides.
5. **Open hands, fingers spread** during raised-arm moves, via finger bones where the rig has them
   (proximal/intermediate/distal, thumb): spread = small abduction + straight fingers, relaxed slight curl
   otherwise. Null-guard: rigs without finger bones just skip it (`sample_avatar.vrm` has no weighted
   finger bones; check Jahoda and Furina and report which have them).

### D2 limits (replace the D1 values where they differ)
- hips side shift `|hipsX|` ≤ 0.06 m; hips roll ≤ 0.15 rad; hipsY -0.05..0.
- arms are gated by WHAT THEY DO, measured in the world on each rig (no per-rig sign constants; VRM 0.x arm
  signs are mirrored vs the sample): in `hands_up_sway` at the pose extremes, each hand's height lies between
  the shoulder and the eyes (target: chin / mouth level ±0.5 head-height), its lateral distance from the head
  centre is 1-2 head-widths, elbow bend 70-120 deg, the forearm points upward (hand above elbow), and the
  hand never enters the face box (head bbox in screen space + 10 % margin). Hands never cross the body
  midline, never go behind the torso, never pass through the torso capsule; hand-to-hand gap ≥ 1 head-width.
- every move: elbow travel visible (≥ 0.25 rad peak-to-peak per bar at full intensity); hands/head/feet
  inside the canvas with ≥ 5 % margin in every frame (raised hands included, at the owner's default
  framing and 420x680).
- one-knee bend: bent knee flex 15-45 deg, other knee ≤ 8 deg; knee forward of its hip-ankle line along
  character forward (measured from rig landmarks).
- unchanged: neck never rotated; head yaw ≤ 0.25 rad, pitch -0.15..0.2, roll ≤ 0.15; spine+chest ≤ 8 deg;
  return to rest within 1.5 s of off; gentle ≤ 40 % of full; dance yields to gestures/grab/sit/walk/keyframes.

### Round D2 ownership (one client-side child)
`client/js/dance.js`, its tests, `client/index.html` (dance stage only), `client/tools/capture_frames.py` +
`client/tools/dance_sheet.py`. No desktop or hub change.

### D2.1 live fix: palms face out, thumbs toward the head (owner report 2026-11-24)
Status: **DONE 2026-11-25** (merged 3762c5b; owner live test pending). Furina full-sway toe drift 1.7-1.8 cm in 3 frames, accepted.
Owner, live on Jahoda: "she does put her arms up, but they are the wrong way round, her thumbs should be
facing in, towards her head, for her palms to be facing out." In `hands_up_sway` the hands are rotated about
the forearm the wrong way: the backs of the hands face the viewer and the thumbs point away from the head.
Target (as in the reference clip): palms face FORWARD (toward the viewer / character forward), fingers up,
and each thumb points toward the head (medially).
- Fix by twisting about the forearm axis (lowerArm roll and/or hand roll, split so no single bone twists
  more than ~90 deg, with garment skinning in mind), derived from each rig's rest hand geometry (palm normal from
  the finger roots, thumb side from the thumb root), never per-rig or VRM0/VRM1 sign constants.
- Gates per raised frame on every rig: palm normal · character forward ≥ 0.6 (forward from toes/eyes
  landmarks); the thumb root lies on the head side of the hand (its lateral offset from the middle-finger
  root points toward the body midline); forearm twist from rest ≤ 120 deg per bone; existing D2 arm/finger
  gates unchanged. Gentle mode blends the same twist by the arm weight.

## Round D3: constant, fluid movement (owner live report 2026-11-25)

Status: **D3 merged 2026-11-25 (29bd8ea)**: lower/upper split, stuck one-shot gesture fix, live `GET /dance-state`. Open: the owner's live straight-arm T-pose + snap at persona scale 1.335 (not reproduced headless yet).

Owner, live on Jahoda after D2.1: "dancing is not as fluid. She brings her arms forwards occasionally but
isn't moving anything else, so she just stops and then only slightly bends her knees, very little hip
wriggle. It should be constant movement, just different moves, although her hips/legs should always move.
She has so far not put her hands up at all."

Reviewer's evidence: a headless unpinned 2-minute run on Jahoda (idle status, scheduler free) DOES show
hands_up_sway at ~41 s and ~92 s with full weight and busy=0. So the live app differs from the harness:
the live page is most likely sitting in gentle mode (status != idle, which excludes hands_up_sway and
shrinks everything to 0.35) and/or flipping `busy` (which fades the whole dance to 0, "she just stops").
The live page state can't be read from outside today.

### Changes
1. **Live diagnosis (first).** The page reports a compact dance summary on change (on/off, status,
   intensity target, weight, move, and the busy REASON: gesture name / keyframe / vrma / grab / sit /
   walk / touch reaction) to the desktop, which prints `[dance] page: ...` lines and keeps the latest one
   readable at a loopback GET on the existing viewer server (e.g. `GET /dance-state` on 127.0.0.1:8080),
   so the reviewer can read the live state. Find and fix whatever keeps the live page out of idle/full or
   busy (e.g. a status that never returns to idle, a lingering pose keyframe/reaction keeping
   `pose.active` true, director gestures flagged busy). Regression test for the cause.
2. **Hips and legs never stop.** Every move, every intensity, and under every arm-only owner (talk/idle
   gestures, emotion one-shots, asked-for actions that don't key the legs) keeps the lower-body groove:
   hip side sway ≥ ±0.035 m and a knee bounce or one-knee bend every beat or two. Only owners that
   really own the legs (walk, grab of a leg, sit, keyframe/VRMA clips that key hips or legs) fade the
   lower body. Arm-only owners fade only the dance ARMS.
3. **Gentle mode = calmer arms, not a stopped body.** While she talks/listens the arms drop to the gentle
   ride and whole-arm moves pause, but hips/legs stay ≥ 70 % of full.
4. **No dead spots between moves.** Crossfades blend two grooves that are both moving (no dip in hip
   travel during a move change); measured: hip side travel per bar never drops below 60 % of the move's
   own level, including across move changes.
5. **Hands up shows up.** At idle, hands_up_sway appears within the first ~30 s of a song and then every
   2nd-3rd move (unchanged cadence), and also gets offered after gentle periods end.

### D3 gates
- 10-minute sim through idle/speaking/listening/talk-gesture/idle-gesture/asked-for wave cycles: hip side
  travel ≥ 0.035 m per bar in EVERY bar where music is on and no leg owner is active; knee flex varies
  ≥ 8 deg per bar; arms-only owners leave the lower-body weight at 1 (idle) / ≥ 0.7 (gentle).
- Unpinned headless capture on Jahoda for 2 minutes with a reply (speaking) at ~20 s and an idle gesture
  forced at ~60 s: per-frame `[dance-gate]` shows lower-body motion every bar, and hands_up_sway within 30 s.
- Existing D1/D2/D2.1 limits unchanged.

## Round D4: relaxed bent arms + no texture swim on raised arms (owner live report 2026-11-25)

Status: **D4 merged 2026-11-26 (efc8d84)**: base arm layer renders (pump bug: hips landmark never measured page-side), segment-locked forearm twist on twist bones, Jahoda forearm flip gone (roll step <= 0.21 deg/frame). Open -> D4.1: hands_up_sway transfer-bounce head drop (3.6 cm one-beat dip, per-frame step up to 3.4 cm on Jahoda) and Furina's one-frame ~50 deg roll at twist-lock acquisition (+ hand remainder 201 deg).

Owner, live on Jahoda after D3 ("dancing already seems better"); live `GET /dance-state` confirmed idle,
full weight, busy empty, moves rotating and hands_up_sway twice a minute:
1. "When she has her hands raised up beside her head, when she twists them slightly, the textures [on
   her arms] move." Reviewer's reading: not a renderer bug but skinning. The D2.1 palm twist rolls the
   lowerArm/hand bones up to ~90 deg each, and the roll changes frame to frame with the sway, so sleeve
   and gauntlet vertices weighted to those bones slide and wring visibly.
2. "When her hands aren't up it still feels stiff. They should be less straight all the time, more just
   bent at her elbows, fists closed or just a partial fist and moving up and down slightly, but not in
   sync: when her left is up, the right is down, but only a bit, so not above her chest and only just to
   her waist."

### Changes
1. **Base arm layer for every move except hands_up_sway** (and in gentle mode): elbows always bent
   (~70-100 deg flex), upper arms close to the body (slightly out and forward), forearms roughly
   horizontal to angled up. Hands make a relaxed partial fist (finger curl ~50-70 % of a full fist,
   thumb resting). Forearms pump up and down in ANTI-PHASE (left up while right down) on the beat or
   half beat, small: the hand's height stays between the waist (top of the hips) and the lower chest,
   never above the chest. The existing per-move arm extras (shoulder_bounce, arm_pump) ride on top of
   this base within the same band. Transitions into and out of hands_up_sway blend from/to this pose
   (no snap to straight arms).
2. **No texture swim:** the palm-forward result stays, but the twist must be STEADY and small on the
   forearm: put as much of the rotation as possible into the upper arm (humeral rotation) and the hand,
   cap the lowerArm roll from rest at ~35 deg, use the rig's twist bones if it has any, and hold the twist
   constant through a hands_up_sway segment (computed from the move's mean pose, not re-solved per frame
   from the swaying arm). Gate: lowerArm roll from rest ≤ 35 deg and frame-to-frame roll change ≤ 1.5 deg
   at 60 fps during hands_up_sway; palm·forward ≥ 0.5 (relaxed from 0.6 for this; say so).

### D4 gates (all rigs: sample, Jahoda, Furina)
- Non-raised moves: elbow flex 70-110 deg every frame; hand height between the hips' top and the
  chest; L/R forearm motion anti-phase (correlation of the two hands' heights ≤ -0.5 per bar);
  finger curl ≥ 40 % on every finger that exists.
- hands_up_sway: D2/D2.1 position gates unchanged; the twist gates above.

### D4.1 follow-up
Status: **DONE 2026-11-26 (merged b06654a)**. Furina hand twist remainder 193-199 deg vs the 195 gate is borderline run-to-run (reported, not loosened).
- hands_up_sway: the head must not drop in one or two frames. Ease the transfer bounce over a full beat
  (or reduce it) so the per-frame head step at 60 Hz stays <= max(3x median, 0.6 cm), keeping the D2 head
  travel floor (>= 2 %) through sway rather than the dip.
- Twist-lock acquisition: blend the locked twist in over >= 0.25 s (never a one-frame jump); gate the
  roll step <= 1.5 deg/frame INCLUDING the acquisition frames, on all rigs (Furina showed ~50 deg once).

### D4.2: palms out, thumbs toward the head again (owner live report 2026-11-26)
Status: **DONE 2026-11-26 (merged 7fe16fe)**: continuous slewed tracker; palm·fwd min 0.92/0.87/0.87 (jahoda/furina/sample), thumb medial every held frame, roll <= 35, step <= 1.2 deg/frame. Open: gentle `sway` head-jump 1.4-1.6 cm/frame (pre-existing groove bob, same on b06654a).
Owner after D4/D4.1: "this works well, but has reintroduced the bug where her hands are not orientated
correctly, they are the wrong way round, her thumbs should be inside - closer to her head, or a side on,
which looks odd. The rest looks great."
- In hands_up_sway the D2.1 result is binding again: palm faces forward (palm·forward >= 0.6 once the
  blend-in is done) AND the thumb is on the head side (medial), on every rig and in gentle mode, for the
  whole held segment (not just at its middle).
- Keep everything D4/D4.1 bought: forearm roll from rest <= 35 deg, roll step <= 1.5 deg/frame including
  acquisition, lock blend >= 0.25 s, no head jumps. The palm flip rotation goes into upper-arm (humeral)
  roll, twist bones and the hand; choose the solution by the thumb-medial + palm-forward target, never by
  the smallest rotation (the smallest one is the backwards hand).
- Gates must test the orientation in the RENDERED page (capture), not only the module: palm·forward,
  thumb side (signed, toward the head), per frame across the held segment, plus "side-on" (|palm·forward|
  < 0.5 after the blend) = FAIL.

- **Reviewer decision (2026-11-26), design:** replace the D4 segment lock + D4.2 weld/re-aim/EMA machinery
  with a **continuous tracker**. Each frame compute the target hand roll about the forearm axis that gives
  palm forward + thumb medial (a unique orientation: the thumb side comes from the rig's rest geometry
  measured once at attach, never a per-frame sign/coin-flip choice), unwrap it to the equivalent nearest the
  current state (so it can never jump by 180), and move the current roll toward it at a time-based slew
  (<= 72 deg/s, i.e. <= 1.2 deg/frame at 60 Hz, frame-rate independent). Distribute: humeral roll and twist
  bones first, forearm <= 35 deg from rest, the hand takes the rest. Blend in/out with the arm weight. No lock,
  no re-aim, no EMA, no self-calibrated signs.

## Not in D1 (backlog)

- Tier 2: beat/tempo sync by listening to the player's own PipeWire stream (identify by Soloist's
  process binary/PID, never `application.name`), BPM + beat phase fed into `dance.js`.
- Letting her mention or choose the dance ("want me to dance?"), a hub prompt line about it.
- Dancing to music on other devices.
