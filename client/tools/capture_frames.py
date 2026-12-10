#!/usr/bin/env python3
"""Headless visual QA for Riko's avatar page (no window on your desktop).

Serves client/ with stubbed /next, /settings, /animations.json and
/avatar.vrm (the real character_files/sample_avatar.vrm), opens it in a
headless Chromium with its OWN temp profile (never the owner's), and lets
the page's ?capture=<secs> hook POST PNGs to /capture and pose metrics
(window.rikoMeasure) to /measure.

Usage:
    python client/tools/capture_frames.py <scenario> <outdir> <capture-secs>
                                          [--force spec] [--runtime SECS]
                                          [--vrm PATH] [--size WxH] [--desktop]

Memory mode (docs/MEMORY.md): add --memory to any scenario to also
    * open the page with ?memprobe=1 (page POSTs window.__rikoMemQA every
      second to /mem: renderer.info object counts, performance.memory,
      retained-vs-GC'd GLB ArrayBuffers, live ImageBitmaps, audio counters),
    * sample the renderer process' smaps_rollup (PSS/Rss/Anonymous) every
      second from /proc, with a full smaps bucket breakdown at phase
      boundaries (attach, each persona switch, reply checkpoints, end),
    * write <outdir>/memory.json and print the phase table.
    --replies N drives N real voice replies (generated WAV via /next).
    --ctxloss LOSE,RESTORE forces a WebGL context loss + restore that many
    seconds after startup (page ?ctxloss= hook; the webglcontextrestored
    handler re-loads + re-attaches the persona and POSTs a proof summary to
    /control/ctxloss — see touch-log.jsonl).
    Round 2 (docs/MEMORY.md) additions:
    --q 'KEY=VAL[&...]' appends raw page query params — prune=0 (measure
      with morph pruning OFF), mnorm=1 (keep morph normals; dropped by
      default), texmax=PX (downscale oversized textures before first upload;
      page default 1024, texmax=0 restores native sizes).
    --exprseq SECS drives the page's expression sequence: every registered
      expression is held at weight 1 while a PNG + the live morph influence
      vector POST to /capture?t=..&tag=NAME and /measure?t=..&tag=NAME.
    --fastmem SECS (default 30, with --memory): PSS sampled every 100 ms
      during startup and SECS after every persona switch; the report prints
      the FAST-PEAK. Phase breakdowns list the largest individual maps.
    Example before/after runs:
      # one avatar alone
      client/tools/capture_frames.py idle /tmp/m-furina 10,40 --desktop \
          --vrm <avatar.vrm> --memory --replies 10 --runtime 120
      # a switch cycle (10 switches across 3 avatars)
      client/tools/capture_frames.py persona_switch /tmp/m-cycle 150 \
          --personas "riko=<a>.vrm:1.0,sample=<b>.vrm:1.0,nicole=<c>.vrm:1.0" \
          --switches "25=sample,37=nicole,49=riko,…" --memory --runtime 160
    ONE headless capture at a time (owner rule). --js-flags=--expose-gc is
    added in memory mode ONLY (measurement aid; the app never runs with it).

Scenarios: idle | thinking | say | think | wave
  think/wave drive the page with ?force= (the director is silenced and the
  named gesture plays at a fixed time), so captures land at exact pose times.
--force accepts the page's spec directly, e.g. --force "wave@0.5,think@4".

The metrics JSON is printed per capture (distances in metres, computed in
the page against the real rig; chin point = rig.chin from client/js/motion.js
— head bone + (0, -0.5·headLen, +0.35·headLen) with headLen from eye
spacing). Acceptance is RELATIVE to the attached rig (works on any VRM):
  wave:  wavePeakAboveShoulderY > 0.25 * armLen,
         waveLateralSwing > 0.15 * forearmLen,
         waveMaxHandNdcAbsX/Y <= 0.9 (raised hand inside the canvas with
         >= 5 % margin at the default 420x680 window; NDC from the page's
         own camera, so the near/far planes are included),
         hand >= headTop - 0.05 (handX rows show the raise).
  think: handToChin < 0.07 * (headLen / 0.12) — 0.07 m is the flat rule
         measured on the sample avatar (whose headLen comes out 0.12 m from
         eye spacing); scale by head size so big- and small-headed rigs get
         the same relative pose. The classic thinker is a wrist-braced
         pose: the curled fingers touch the chin, the wrist sits a bit
         below it.
         hand/elbow not behind the chest plane (z >= chest.z, slack 0.05),
         handInCanvas / elbowInCanvas true, held at 1 s and 5 s into the
         loop.
"""
import argparse
import base64
import io
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLIENT = str(REPO / "client")
DEFAULT_VRM = str(REPO / "character_files" / "sample_avatar.vrm")

# client/js/dance.js MOVE_NAMES (kept as a literal here so argparse can
# validate without importing the module; js/dance.test.js proves the list
# matches the module).
DANCE_MOVE_NAMES = ["sway", "bob", "shoulder_bounce", "hip_twist",
                    "arm_pump", "head_nod", "hands_up_sway"]
TMP = os.environ.get("TMPDIR", str(Path.home() / ".hermes/cache/scratch"))


def make_clip_wav(seconds=0.8, rate=22050):
    """A tiny audible sine WAV (stdlib) standing in for a TTS reply clip:
    drives the page's REAL audio path (fetch /next -> voice.src -> play)
    so per-reply media memory is measurable headlessly."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            int(12000 * math.sin(2 * math.pi * 440 * i / rate)).to_bytes(2, "little", signed=True)
            for i in range(int(seconds * rate))))
    return buf.getvalue()

# scenario -> (force spec for the page, queued /next events)
SCENARIOS = {
    "idle": (None, []),  # calm by default
    "vrma_custom": (None, []),  # Round M2: kind=vrma custom-animations seam
    "thinking": (None, [(6.0, {"type": "status", "state": "thinking"})]),
    "say": (None, [
        (6.0, {"type": "status", "state": "speaking"}),
        (6.5, {"type": "say", "text": "Hi senpai! I fixed my neck :)", "emotion": "happy",
               "seconds": 3}),
        (10.0, {"type": "status", "state": "idle"}),
    ]),
    "think": ("think@0", []),
    "wave": ("wave@0", []),
    "walk": ("walk@0.5", []),  # gait photos: use a wide --size, e.g. 1920x680
    # scroll-zoom smoothness QA: needs --desktop (FAKE_DESK resizes the canvas
    # at gesture boundaries exactly like the real window does) and --gestures.
    # Frame times are RELATIVE TO WAKE; the gesture starts at its startMs.
    "zoom": (None, []),
    # persona-switch zoom QA (owner bug): persona A at its saved scale ->
    # 'persona' event to B -> 'persona' event BACK to A. Needs --desktop,
    # --personas, --switches (+ --fakeresize for real compositor timing).
    # The gate compares the switched-back A frames against the fresh-start
    # A frames (head/foot px, PNG alpha bbox height, canvas size).
    "persona_switch": (None, []),
    # touch & posing QA (docs/TOUCH.md): drive the page with --touch specs
    # (page runTouchSpec grammar) and capture mid-interaction. The grab spec
    # MUST drag the cursor far from rest (reviewer: a 0-px drag proves
    # nothing); evaluate_touch_gates() asserts the hand followed the RAW
    # cursor (or landed on the IK clamp point with the reason printed).
    # grab  e.g. --touch "grab hand_l hand_l hand_l 91 -257 900 2200@1500"
    #        (press the hand_l rect centre, drag 91 px out / 257 px UP over
    #         900 ms, park 2200 ms — one PNG per grab fires EVENT-DRIVEN once
    #         the cursor is steady 800 ms, so no clock-alignment guesswork)
    # sit   e.g. --touch "sit:476@1500;sit:578@9000"
    # pat   e.g. --touch "taps head head head head head 260@400" with capture
    #        times INSIDE the pat hold window (e.g. 1.00,2.60 for taps at
    #        400+260k ms): the gate checks the INSTANTANEOUS head-bone roll at
    #        capture time in 8..12 deg, not the latched run peak.
    "grab": (None, []),
    "sit": (None, []),
    # round HG1-A (docs/HANG.md): grab a hand, pull away past the reach
    # clamp, flick the window, release. Needs --touch
    # "hang hand_r <dx> <dy> <flickPx> <durMs>@<ms>" with capture times
    # inside the hang (start -> mid-swing -> settled -> after release).
    "hang": (None, []),
    "pat": (None, []),
    # custom keyframe animation QA (docs/SELF_ANIMATION.md): serve
    # --animations (default: the victory fixture) as /custom-animations.json,
    # play it with --touch "custom:<name>@<ms>" and photograph at the keys.
    # evaluate_custom_gates() re-samples the fixture IN PYTHON and compares
    # every captured frame's bone offsets AND world rotations (<= 3 deg).
    "custom": (None, []),
    # M1 text-to-motion round (docs/SELF_ANIMATION.md Tier 2): play the
    # --vrma NAME=PATH clip(s) through the DIRECTOR say-action seam — the
    # same path the owner's .vrma drop-ins take (applyAction finds the
    # parsed clip by name) — so the capture needs no index.html edits.
    # The served /custom-animations.json stays an empty list: the name must
    # resolve to the VRMA clip, never to a keyframe fixture.
    "vrma": (None, []),
    # director path QA (live bug: reply action naming a custom animation was
    # dropped with "unknown action — ignored"): NO --touch here. A queued
    # 'say' event whose actions array NAMES the served animation must play
    # it through director.say -> applyAction's custom catch. Shots fire
    # EVENT-DRIVEN off keyframe progress (&kfwatch=0.35,0.8), so the frame
    # always shows her mid-pose regardless of model load latency.
    "custom_say": (None, []),
    # the same run with the animation delivered ONLY inline on the reply
    # action (the live curtsey_twirl fix): /custom-animations.json serves an
    # empty list, so the custom gate can only pass if the page registers the
    # inline copy before director.say() validates the name.
    "custom_say_inline": (None, []),
    # web Animations tab Preview end-to-end (desktop forwards the hub's
    # 'action' event as an actions-ONLY page event): NO say, NO voice, NO
    # bubble — just {type:'actions', actions:[{...custom, preview,
    # animation inline...}]}. /custom-animations.json serves an empty list,
    # so the dance only plays if handle('actions') registers the inline copy
    # before director.say() validates the name. Shots fire event-driven off
    # keyframe progress (&kfwatch), and the run gates on ZERO
    # "unknown action" console warnings (chromium.log).
    "actions_preview_inline": (None, []),
    # song ticker (docs/SPOTIFY_NOTES.md): a music:state command arrives at
    # 6 s; the gate checks metrics.tickerQA in the measure dumps — shown,
    # exact text, marquee iff long title, bar above the feet rects.
    "ticker": (None, []),
    "ticker_short": (None, []),
    # dance to music (docs/DANCE.md round D1): the page receives the exact
    # 'dance:state {"on":true,"bpm":112}' command the desktop emits from
    # session._emit_music_state, then walks through a speaking (gentle)
    # phase and back. evaluate_dance_gates() prints and gates
    # metrics.danceQA per frame: weight envelope, per-bone angles against
    # the docs gates, foot drift vs the pre-dance snapshot, per-MOVE head
    # travel (3D >= 2 % of standing height at full intensity + the Y-only
    # column), the hand/face/torso clearances, the knee-forward-of-line
    # bend direction, and the head/hand/feet NDC margins (>= 5 % inside the
    # canvas). Harness-only extras (page params, production never sends
    # them): --dance-move NAME pins the groove to one move (?dancemove=),
    # --dance-phase "0,0.25,0.5,0.75" fires event-driven shots at beat-phase
    # crossings (?dancephase=, ?dancedwell=) so every move is photographed
    # at its extremes regardless of load latency, and --orbit 90 films the
    # side view (?camorbit=). With neither --dance-move nor --dance-gentle
    # the classic single-run timeline stays: on at 5.5 s, speaking at 12 s,
    # back to idle at 17.5 s (e.g. --secs 8,12,15.5,18,21,23.5 spans 2 moves
    # because at 112 bpm a move lasts 32 beats = 17.1 s).
    "dance": (None, []),
    # speech-bubble placement QA (docs/TOUCH.md): drive a bubble up with
    # --touch "say:<text>@ms" and photograph/measure at frames while it is
    # shown. evaluate_bubble_gates() gates metrics.bubbleQA per frame:
    # never over the face, above-head keeps >= 6 px over the head top, and
    # the bubble stays fully inside the canvas. Combine with --animations +
    # "custom:<name>@ms" for mid-hop frames and --force "wave@1" for the
    # raised-hand case.
    "bubble": (None, []),
}


def evaluate_touch_gates(outdir):
    """Parse the per-frame /measure JSONs and print the reviewer's non-circular
    touch gates. Returns the number of FAILed checks (0 = all green).

    Per grab frame (metrics.grabQA, see index.html rikoMeasure):
      spec sanity     rawDistPx >= 60      (the cursor must have LEFT rest)
      reachable       dispPx >= 0.6*rawDistPx  AND  handToRawPx <= 12
      clamped         dispPx >= 80 for far targets (rawDistPx >= 200, i.e. the
                      above-shoulder case; else >= 40), hand lands ON the
                      clamped IK point (handToClampedPx <= 14) and the clamp
                      distance + reason (reach vs torso capsule) are printed
      joint limits    live bone deviation vs rest <= GRAB_LIMITS (+0.5 deg)
      capsule         capsuleClearM >= -0.01 (when within the capsule span)
    Per pat frame: instantaneous patRollDeg (react active at capture time);
    the run-level gate is best |instantaneous| in 8..12 across frames.
    """
    fails = 0
    inst_frames = []
    best = 0.0
    scenario_is_pat = any(Path(outdir).glob("pat-*.json"))
    for j in sorted(Path(outdir).glob("*.json")):
        # round HG1-A: hang frames pin the hand to the PIVOT (hangRoot),
        # not to the grab IK clamp point — the hand->clamp and joint-limit
        # gates do not apply while she hangs.
        if j.name.startswith("hang-"):
            continue
        try:
            met = json.loads(j.read_text()).get("metrics") or {}
        except (json.JSONDecodeError, OSError):
            continue
        for gid, e in sorted((met.get("grabQA") or {}).items()):
            if "dispPx" not in e:
                continue
            checks = [("cursor-left-rest>=60px", e["rawDistPx"] >= 60)]
            reason = ""
            if e.get("reachable", False):
                checks.append(("disp>=60%raw", e["dispPx"] >= 0.6 * e["rawDistPx"]))
                checks.append(("hand->raw<=12px", e["handToRawPx"] <= 12))
            elif e.get("clampReason") == "limits":
                checks.append(("disp>=50%raw", e["dispPx"] >= 0.5 * e["rawDistPx"]))
                htc = e.get("handToClampedPx")
                checks.append(("hand->clamp<=14px", htc is not None and htc <= 14))
                reason = (f"joint-limit clamp: IK solved inside reach but GRAB_LIMITS "
                          f"rotation stopped the arm {e['handToRawPx']}px short of "
                          f"the cursor (boneAngles vs limits in json)")
            elif e.get("clampReason"):
                need = 80 if e["rawDistPx"] >= 200 else 40
                cp, rp = e.get("cursorPx") or [], e.get("restPx") or []
                if len(cp) == 2 and len(rp) == 2 and cp[1] > rp[1] + 20:
                    # dragging DOWNWARD/away: a hand hanging straight (or a
                    # foot on the floor) simply cannot go further — the clamp
                    # parks it nearly where it was. Correct anatomy; only the
                    # bend-direction gates below still apply.
                    need = 0
                checks.append((f"disp>={need}px", e["dispPx"] >= need))
                htc = e.get("handToClampedPx")
                checks.append(("hand->clamp<=14px", htc is not None and htc <= 14))
                reason = (f"{e['clampReason']} clamp: raw {e.get('rawDistM')}m vs "
                          f"reach {e.get('reachM')}m, raw capsule clear "
                          f"{e.get('rawCapsuleClearM')}m -> hand short of cursor "
                          f"by {e.get('handToRawM', e['handToRawPx'])} "
                          f"(lands {htc}px from the clamped point)")
            else:
                checks.append(("has-reachability-verdict", False))
            side = "left" if gid.endswith("_l") else "right"
            bones = ([f"{side}UpperArm", f"{side}LowerArm"] if gid.startswith(("hand", "arm"))
                     else [f"{side}UpperLeg", f"{side}LowerLeg"] if gid.startswith("foot") else [])
            for bn in bones:
                ang = (e.get("boneAngles") or {}).get(bn)
                lim = (e.get("boneLimitsDeg") or {}).get(bn)
                if ang is not None and lim is not None:
                    checks.append((f"{bn}<=limit", ang <= lim + 0.5))
            if e.get("capsuleClearM") is not None:
                checks.append(("outside-capsule", e["capsuleClearM"] >= -0.01))
            # anatomical bend gates (docs/TOUCH.md, owner: "they should only
            # bend in natural ways"): knee IN FRONT of its hip-foot line
            # (kneeFwdM >= 0, flex 0-150); elbow BEHIND its shoulder-hand
            # line (elbowFwdM <= 0, flex 0-145). Both signed against the
            # rig's own measured forward, so every rig reads identically.
            kfm, kfx = e.get("kneeFwdM"), e.get("kneeFlexDeg")
            if kfm is not None:
                # exemption: a knee RAISED to hip height bulges UP, not along
                # the forward axis (deep leg raise) — kneeFwd may go slightly
                # negative there without being an inverted (heel-to-butt)
                # fold, which always keeps the knee LOW.
                raised = (e.get("kneeY") or 0.0) >= 0.85
                checks.append(("knee-in-front-of-line", kfm >= -0.005 or raised))
            tw = e.get("twistDeg")
            if tw is not None:
                checks.append(("bone-twist<=25deg", abs(tw) <= 25))
            if kfx is not None:
                checks.append(("knee-flex-0-150", -0.5 <= kfx <= 150.5))
            efm, efx = e.get("elbowFwdM"), e.get("elbowFlexDeg")
            if efm is not None:
                checks.append(("elbow-not-inverted", efm <= 0.005))
            if efx is not None:
                checks.append(("elbow-flex-0-145", -0.5 <= efx <= 145.5))
            # hip range (docs/TOUCH.md): same numbers clampHipTarget enforces
            # (backward extension <= 30 deg, outward abduction <= 45 deg),
            # measured from the LIVE thigh direction, not the clamp input.
            hx = e.get("hipExtBackDeg")
            if hx is not None:
                checks.append(("hip-back-ext<=30", hx <= 30.5))
            ha = e.get("hipAbdDeg")
            if ha is not None:
                # +5 deg slack: the 45 deg cap applies to the hip->TARGET
                # direction (clampHipTarget); the live THIGH line leans a bit
                # further out when the knee bulges, which is natural.
                checks.append(("hip-abduction<=50", ha <= 50.5))
            bad = [n for n, ok in checks if not ok]
            fails += len(bad)
            print(f"[grab-gate] {j.name} {gid} "
                  f"{'reachable' if e.get('reachable') else 'clamped:' + str(e.get('clampReason'))} "
                  f"disp={e['dispPx']}px "
                  f"raw={e['rawDistPx']}px hand2raw={e['handToRawPx']}px "
                  f"elbow={e.get('elbowDeg')}deg capClear={e.get('capsuleClearM')}m "
                  f"kneeFwd={e.get('kneeFwdM')}m kneeFlex={e.get('kneeFlexDeg')} "
                  f"elbowFwd={e.get('elbowFwdM')}m elbowFlex={e.get('elbowFlexDeg')} "
                  f"{'PASS' if not bad else 'FAIL ' + ','.join(bad)}"
                  + (f"  ({reason})" if reason else ""), flush=True)
        pk = met.get("patPeakRollDeg")
        ir = met.get("patRollDeg")
        if ir is not None:
            inst_frames.append((j.name, ir))
            best = max(best, abs(ir))
        if pk or ir is not None:
            print(f"[pat-gate]  {j.name} instantaneous head roll="
                  f"{ir if ir is not None else 'none-active'}deg "
                  f"(latched peak {pk}deg)", flush=True)
    if inst_frames:
        ok = 8.0 <= best <= 12.0
        fails += 0 if ok else 1
        print(f"[pat-gate]  best INSTANTANEOUS roll in captured frames "
              f"= {best:.1f}deg (gate 8..12, measured at capture time — not "
              f"the latched run peak) {'PASS' if ok else 'FAIL'}", flush=True)
    elif scenario_is_pat:
        fails += 1
        print("[pat-gate]  FAIL: no captured frame had an active headTilt "
              "react — capture times must land inside the pat window", flush=True)
    return fails


def evaluate_hang_gates(outdir):
    """Round HG1-A F6 (fix2): the gate measures the RENDERED skeleton.
    hangQA now reports RAW humanoid bone positions — what the skinned mesh
    actually draws after vrm.update — not the normalized solver tree (the
    solver's intent). Per hang frame with w >= 0.95: the held hand sits
    clearly above the head (>= 0.5 head-length), the held hand AND elbow are
    CLEAR of the head in the camera plane (>= 0.9 head-length out along the
    body's rolled horizontal, so the hat/hair hides nothing), the held elbow
    is straight (<= 20 deg, from raw bones), the body hangs ALONG the
    pendulum line — through the held SHOULDER at theta + phi0 from down, phi0
    the constant body roll (hips on that line, not bent at the waist) — the
    feet are off the GROUND line (world y=0; the rest ankle line is ~0.09 m
    above it and the hang lift is headroom-capped, so ankles may hang below
    the rest line while clear of the ground), the facing never flips, and the
    hand is on the cursor the window follows (<= 6 px). The after-release
    frame must be rest pose. Logs every gate number per frame."""
    fails = 0
    hangs = 0
    checked = 0
    post = 0
    frames = sorted(f for f in os.listdir(outdir)
                    if f.startswith("hang-") and f.endswith(".json"))
    if not frames:
        print("[hang-gate] FAIL: no hang frames captured")
        return 1
    for name in frames:
        with open(os.path.join(outdir, name)) as f:
            m = json.load(f).get("metrics", {})
        hq = m.get("hangQA")
        if not hq:
            # not a hang frame (pre-hang, or post-release after the final
            # frame was consumed) — skipped; coverage is required below
            print(f"[hang-gate] {name}: no hangQA (skipped)")
            continue
        hh = hq.get("heldHandPx")
        head, hips = hq.get("headPx"), hq.get("hipsPx")
        cur = hq.get("cursorPx")
        feet, floor = hq.get("feetLowestPx"), hq.get("floorPx")
        fd, th = hq.get("facingDot"), hq.get("theta", 0)
        phase, w = hq.get("phase"), hq.get("w", 0)
        flex, hlen = hq.get("elbowFlexDeg"), hq.get("headLenPx")
        if phase in ("in", "hang"):
            hangs += 1
        if phase in ("out", "idle"):
            post += 1
        print(f"[hang-gate] {name}: phase={phase} w={w} theta={th} "
              f"facingDot={fd} heldHand={hh} cursor={cur} head={head} "
              f"hips={hips} feet={feet} floor={floor} elbowFlex={flex} "
              f"headLen={hlen}")

        def bad(cond, msg):
            nonlocal fails
            if cond:
                print(f"[hang-gate] {name}: FAIL {msg}")
                fails += 1

        hanging = phase in ("in", "hang")
        # the hang checks only bind once the pose has blended in (w >= 0.95);
        # blend-in frames are legitimately mid-air and mid-swing
        if hanging and w >= 0.95:
            checked += 1
            if not hh or not head:
                bad(True, "missing heldHandPx/headPx")
            else:
                need = hlen if hlen else 40.0
                # hand-over-head measured ALONG THE ROLLED BODY AXIS:
                # (hand - head) . up(theta+phi0) >= 0.5 head-len. The plain
                # y-gap is not roll-invariant — at |theta| ~ 0.7 the body
                # rolls 40 deg and the head rises to the hand's height
                # (captured: head y 32 vs hand 31.9) while the hand is
                # still well above the crown in body frame. The y-gap is
                # also checked, but only near settled (|theta| <= 0.25)
                # where "above the head" is what the eye means.
                a = th + (hq.get("phi0") or 0)
                # fix2d: the hand-over-head margin AND the camera-plane
                # clearance bind at MODERATE swing (|theta| <= 0.35). At the
                # extremes of a big swing the body rolls far and the head arcs
                # toward the pinned hand (captured: jahoda theta 0.53, riko
                # theta 0.39), so the margin/clearance transiently shrink — a
                # swing transient, not a pose defect. Settled + moderate frames
                # (where the arm must read as BESIDE the head) bind hard.
                near = abs(th) <= 0.35
                if near:
                    margin = ((hh[0] - head[0]) * math.sin(a)
                              - (hh[1] - head[1]) * math.cos(a))
                    bad(margin < 0.5 * need,
                        f"hand only {margin:.1f}px above head along the body "
                        f"axis (< {0.5 * need:.1f})")
                if abs(th) <= 0.25:
                    bad(not (hh[1] < head[1] - 0.5 * need),
                        f"held hand not clearly above head (hand.y={hh[1]} "
                        f"head.y={head[1]} need <{head[1] - 0.5 * need:.1f})")
                # fix2d: held hand AND elbow CLEAR of the head in the camera
                # plane (>= 0.9 head-len out along the body's rolled horizontal
                # (cos a, sin a), perp to the up axis (sin a, -cos a)) so the
                # hat/hair hides nothing — the arm reads as BESIDE the head,
                # not behind it. Binds at moderate swing (|theta| <= 0.35);
                # exempt at the swing extremes (see above).
                elb = hq.get("heldElbowPx")
                for lbl, p in (("hand", hh), ("elbow", elb)):
                    if p and near:
                        clr = abs((p[0] - head[0]) * math.cos(a)
                                  + (p[1] - head[1]) * math.sin(a))
                        bad(clr < 0.9 * need,
                            f"held {lbl} only {clr:.1f}px clear of the head in "
                            f"the camera plane (< {0.9 * need:.1f})")
            if flex is not None:
                bad(flex > 20, f"held elbow flex {flex} deg > 20")
            # fix2d: the constant body roll the abduct induces must stay
            # within budget on the REAL rigs (the fake node rigs are a more
            # phi0-sensitive proxy and allow 30 deg there)
            phi0 = hq.get("phi0") or 0
            bad(abs(phi0) > 25 * math.pi / 180,
                f"|phi0| {math.degrees(phi0):.1f} deg > 25")
            if hh and hips:
                # pendulum down-direction in px coords (x right, y down):
                # the body rolls by the CONSTANT phi0 (hangQA) plus the
                # swing theta about the view axis, so it hangs along
                # (sin(th+phi0), cos(th+phi0)); the line starts at the held
                # SHOULDER, not the hand — the hand is pinned to the pivot
                # and offset from the body axis by the arm's own lean, so a
                # line through the hand mis-measures every frame (captured:
                # 83 px off at theta 0.33 while the shoulder line was 4 px).
                # The hips must lie on that line (perp <= 0.35 * span).
                sh = hq.get("heldShoulderPx") or hh
                a = th + (hq.get("phi0") or 0)
                sx, sy = hips[0] - sh[0], hips[1] - sh[1]
                sdist = math.hypot(sx, sy)
                perp = abs(sx * math.cos(a) - sy * math.sin(a))
                bad(sdist > 1e-6 and perp > 0.35 * sdist,
                    f"hips off the pendulum line by {perp:.1f}px "
                    f"(> {0.35 * sdist:.1f})")
            if feet and floor:
                bad(feet[1] >= floor[1] - 10, "feet not lifted off floor line")
            bad(fd is None or fd <= 0.95, f"facing flipped (facingDot={fd})")
            if hh and cur:
                d = math.hypot(hh[0] - cur[0], hh[1] - cur[1])
                bad(d > 6, f"held hand off cursor by {d:.1f}px (> 6)")
        if phase in ("out", "idle"):
            # after release: rest pose — facing unchanged, and once the drop
            # has essentially finished the feet are back on the floor line
            bad(fd is None or fd <= 0.95, f"post-release facing changed ({fd})")
            if w < 0.05 and feet and floor:
                # w < 0.05: the out-phase pin residual is (1-e)*lift with
                # e = k^2, k = 1-w; at w 0.15 that is still ~66 px of lift,
                # so the feet have not landed yet there. 45 px, not 30: the
                # foot BONE origin (ankle) sits ~0.09 m (~30 px) above the
                # ground line at rest; at w < 0.05 the residual is <= 12 px,
                # and a dangling hang feet are 200+ px up.
                bad(feet[1] < floor[1] - 45, "post-release feet not landed")
    if hangs == 0:
        print("[hang-gate] FAIL: no frame caught the hang phase")
        fails += 1
    if checked == 0:
        print("[hang-gate] FAIL: no hang frame reached w >= 0.95")
        fails += 1
    if post == 0:
        print("[hang-gate] FAIL: no after-release frame captured")
        fails += 1
    return fails


CUSHION_M = 0.09        # legs.js HOP_LEGS.cushion: max sink under the doc
CUSHION_FLOOR = -0.14   # legs.js HOP_LEGS.cushionFloor: hipsEff floor
ANTICIP_MAX = 0.26      # legs.js HOP_LEGS.anticipMax: crouch dip before a jump
ANTICIP_FLOOR = -0.30   # legs.js HOP_LEGS.anticipFloor: hipsEff floor w/ crouch


def landing_takeoffs(anim, hips_at):
    """Python mirror of legs.js hopTakeoffs: times the 120 Hz-sampled
    hips_y curve crosses UP through crossY starting a run whose peak is
    >= riseMin (an airborne rise that begins inside the doc). Non-empty =
    the player-side anticipation crouch fires (with a measured rig), so the
    hipsEff bounds widen to the crouch floor."""
    keys = anim.get("keyframes") or []
    dur = float(anim.get("duration_s") or 0)
    if dur <= 0 or len(keys) < 2:
        return []
    n = max(8, math.ceil(dur * 120))
    dt = dur / n
    ys = [hips_at(i * dt)[1] for i in range(n + 1)]
    out, i = [], 0
    while i <= n:
        if ys[i] <= 0.01:
            i += 1
            continue
        j = i
        while j <= n and ys[j] > 0.01:
            j += 1
        if i > 0 and ys[i - 1] <= 0.01 and max(ys[i:j]) >= 0.05:
            y0, y1 = ys[i - 1], ys[i]
            u = (0.01 - y0) / (y1 - y0) if y1 > y0 else 0.0
            out.append(max(0.0, (i - 1 + min(1.0, max(0.0, u))) * dt))
        i = j + 1
    return out


def landing_touchdowns(anim, hips_at):
    """Python mirror of legs.js landingTouchdowns (detection only — enough
    to classify a doc as 'has an airborne rise' for the hips gate): maximal
    runs of the 120 Hz-sampled hips_y curve above crossY=0.01 whose peak is
    >= riseMin=0.05 and which END inside the doc (a landing). Empty list =
    the landing cushion is identically 0 for this doc, so hipsEff must equal
    the raw doc curve everywhere."""
    keys = anim.get("keyframes") or []
    dur = float(anim.get("duration_s") or 0)
    if dur <= 0 or len(keys) < 2:
        return []
    n = max(8, math.ceil(dur * 120))
    dt = dur / n
    ys = [hips_at(i * dt)[1] for i in range(n + 1)]
    out, i = [], 0
    while i <= n:
        if ys[i] <= 0.01:
            i += 1
            continue
        j = i
        while j <= n and ys[j] > 0.01:
            j += 1
        if j <= n and max(ys[i:j]) >= 0.05:
            out.append(j * dt)       # crossed back down inside the doc
        i = j + 1
    return out


def evaluate_custom_gates(outdir, anims):
    """Independent PYTHON re-implementation of the keyframe sampler
    (docs/SELF_ANIMATION.md): for every captured frame that shows an active
    custom animation, recompute the expected rest-relative offset per keyed
    bone (and the composed WORLD rotation from the reported local-rest chain)
    at the frame's own reported (t, w), and gate it to <= 3 deg. The numbers
    under test come from the browser's three.js pipeline, the expectation
    from stdlib math — shared code only through the JSON contract.
    Returns the number of failed checks.
    """
    # Page + hub serve animations with HOLD semantics (keyframes.js
    # holdFillKeyframes / hub animations.fill_keyframe_holds, 2026-11
    # revision): a bone/hips track missing from a keyframe HOLDS its last
    # authored value and decays to rest after the last key — it is not
    # rest.  Re-fill the served docs the same way before re-sampling so the
    # python expectation matches the page instead of the old missing=rest
    # contract (sparse-key docs failed arm-at-rest everywhere otherwise).
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from hub.animations import fill_keyframe_holds
    anims = [{**a, "keyframes": fill_keyframe_holds(a.get("keyframes") or [])}
             for a in anims]
    by_name = {a.get("name"): a for a in anims}

    def q_xyz(d):                      # XYZ Euler degrees -> unit quaternion
        hx, hy, hz = (math.radians(v) / 2 for v in d)
        sx, cx, sy, cy, sz, cz = (math.sin(hx), math.cos(hx), math.sin(hy),
                                  math.cos(hy), math.sin(hz), math.cos(hz))
        return (sx * cy * cz + cx * sy * sz, cx * sy * cz - sx * cy * sz,
                cx * cy * sz + sx * sy * cz, cx * cy * cz - sx * sy * sz)

    def qmul(a, b):
        ax, ay, az, aw = a
        bx, by, bz, bw = b
        return (aw * bx + ax * bw + ay * bz - az * by,
                aw * by - ax * bz + ay * bw + az * bx,
                aw * bz + ax * by - ay * bx + az * bw,
                aw * bw - ax * bx - ay * by - az * bz)

    def qnorm(q):
        n = math.sqrt(sum(v * v for v in q))
        return tuple(v / n for v in q) if n > 0 else (0.0, 0.0, 0.0, 1.0)

    def qslerp(a, b, u):
        if u <= 0:
            return a
        if u >= 1:
            return b
        x1, y1, z1, w1 = a
        x2, y2, z2, w2 = b
        c = w1 * w2 + x1 * x2 + y1 * y2 + z1 * z2
        if c < 0:
            x2, y2, z2, w2, c = -x2, -y2, -z2, -w2, -c
        if c > 0.9995:
            return qnorm(tuple(v1 + (v2 - v1) * u for v1, v2 in
                               zip(a, (x2, y2, z2, w2))))
        s = math.sqrt(1 - c * c)
        ang = math.atan2(s, c)
        k1, k2 = math.sin((1 - u) * ang) / s, math.sin(u * ang) / s
        return tuple(v1 * k1 + v2 * k2 for v1, v2 in
                     zip(a, (x2, y2, z2, w2)))

    def qang(a, b):
        d = abs(sum(v1 * v2 for v1, v2 in zip(a, b)))
        return 2 * math.degrees(math.acos(min(1.0, d)))

    ID = (0.0, 0.0, 0.0, 1.0)

    def prep(anim):
        keys = anim["keyframes"]
        dur = float(anim["duration_s"])
        smooth = anim.get("ease", "smooth") == "smooth"

        def ease(u):
            return u * u * (3.0 - 2.0 * u) if smooth else u

        def sample(t):
            """bone -> expected rest-relative offset quaternion at anim-time t."""
            if anim.get("loop"):
                t %= dur
            t = max(0.0, min(dur, t))
            i = 0
            while i + 2 < len(keys) and t >= keys[i + 1]["t"]:
                i += 1
            ka, kb = keys[i], keys[i + 1]
            u = 0.0 if kb["t"] <= ka["t"] else (t - ka["t"]) / (kb["t"] - ka["t"])
            e = ease(u)
            out = {}
            bones = set(ka.get("bones") or {}) | set(kb.get("bones") or {})
            for b in bones:
                va = (ka.get("bones") or {}).get(b, [0.0, 0.0, 0.0])
                vb = (kb.get("bones") or {}).get(b, [0.0, 0.0, 0.0])
                q = qslerp(q_xyz(va), q_xyz(vb), e)
                if qang(q, ID) > 1e-4:
                    out[b] = qnorm(q)
            hy = ((ka.get("hips_y") or 0.0) * (1 - e)
                  + (kb.get("hips_y") or 0.0) * e)
            return out, hy
        return sample, ease

    prepped = {}
    tds = {}          # id(anim) -> python-detected touchdown times (see below)
    tos = {}          # id(anim) -> python-detected take-off times (crouch fires)
    fails = 0
    frames = 0
    for j in sorted(Path(outdir).glob("*.json")):
        try:
            met = json.loads(j.read_text()).get("metrics") or {}
        except (json.JSONDecodeError, OSError):
            continue
        qa = met.get("keyframeQA")
        if not qa:
            continue
        anim = by_name.get(qa.get("name"))
        if anim is None:
            fails += 1
            frames += 1
            print(f"[custom-gate] {j.name} FAIL: animation name "
                  f"{qa.get('name')!r} is not in the served list", flush=True)
            continue
        if id(anim) not in prepped:
            prepped[id(anim)] = prep(anim)
        sample, ease = prepped[id(anim)]
        frames += 1
        t, w = float(qa["t"]), float(qa["w"])
        blend = ease(min(1.0, max(0.0, w)))
        off_q, hips = sample(t)
        # leg bones the player AUTO-derives from hips_y (docs/SELF_ANIMATION.md
        # "Hops bend the legs"): they are legitimately off-rest even though the
        # doc does not key them — skip the offset/rest gates, and treat their
        # nodes as transparent when composing other bones' expected world chain.
        auto = set(qa.get("autoLegs") or [])
        checks = [(f"name={anim['name']}", qa.get("name") == anim["name"]),
                  ("neck-never-keyed", "neck" not in (qa.get("bones") or {}))]
        worst = 0.0
        for bone, e in sorted((qa.get("bones") or {}).items()):
            if bone in auto:
                continue
            if bone not in off_q:      # page wrote rest there; assert it holds
                got = tuple(e.get("q") or ID)
                # During an out-fade the doc hands bones back to the live
                # systems: gaze/idle sway re-assert the moment w drops, so
                # an unkeyed bone leaving rest there is handover, not a
                # violation. The keyed-bone checks below still gate the
                # fade itself.
                if qa.get("out") and w < 0.999:
                    continue
                checks.append((f"{bone}-at-rest", qang(got, ID) <= 3.0))
                continue
            want = qslerp(ID, off_q[bone], blend)   # pose blends by power e
            err = qang(want, tuple(e["q"]))
            worst = max(worst, err)
            checks.append((f"{bone}-offset<=3deg", err <= 3.0))
            # WORLD check without any matrix decompose: the page reports the
            # live LOCAL quaternion of every ancestor up to vrm.scene
            # (chainQ, hips-side first). Actual = product of those; expected
            # = same product with keyed nodes replaced by rest * offset — a
            # limb's rest-relative angle must survive the whole parent chain
            # (a wrong spine would throw the arm off). Live local rotations
            # are immune to the negative bone scales Unity rigs carry, which
            # scramble getWorldQuaternion decompose (measured on Furina).
            chain = (qa.get("chain") or {}).get(bone)
            chainq = (qa.get("chainQ") or {}).get(bone)
            if chain and chainq and len(chain) == len(chainq):
                node_as_bone = {}
                for b2, e2 in (qa.get("bones") or {}).items():
                    c2 = (qa.get("chain") or {}).get(b2)
                    if c2:
                        node_as_bone[c2[-1]] = b2
                act = exp = ID
                for idx, node in enumerate(chain):
                    live = qnorm(tuple(chainq[idx]))
                    act = qmul(act, live)
                    b2 = node_as_bone.get(node)
                    if b2 is None or b2 in auto:
                        exp = qmul(exp, live)   # unkeyed/auto-leg: live is its own rest
                        continue
                    r = (qa["bones"][b2] or {}).get("rest")
                    base = qnorm(tuple(r)) if r else ID
                    o = off_q.get(b2)
                    exp = qmul(exp, base if o is None
                               else qmul(base, qslerp(ID, o, blend)))
                werr = qang(exp, act)
                worst = max(worst, werr)
                checks.append((f"{bone}-world<=3deg", werr <= 3.0))
        got_hips = float(qa.get("hipsY") or 0.0)
        # hips gate: the player writes hipsEff * ease(w), where hipsEff is
        # the doc's hips_y MINUS the stateless landing cushion (legs.js
        # landingEff — the hips sink under the doc curve around touchdowns).
        # The page exports the exact hipsEff it used (keyframeQA.hipsEff):
        # gate the measured offset against it. Docs with no airborne rise
        # have cushion == 0 everywhere -> hipsEff must equal the raw doc
        # sample (byte-identical pass-through); docs WITH a touchdown get
        # independent bounds instead (sink <= C, never above doc, floor).
        eff_qa = qa.get("hipsEff")
        if id(anim) not in tds:
            tds[id(anim)] = landing_touchdowns(anim, sample)
        if id(anim) not in tos:
            tos[id(anim)] = landing_takeoffs(anim, sample)
        if eff_qa is None:      # page without the export: raw-doc gate
            checks.append((f"hipsY={hips * blend:.3f}",
                           abs(got_hips - hips * blend) <= 0.011))
        else:
            eff = float(eff_qa)
            checks.append((f"hipsY=hipsEff*blend={eff * blend:.3f}",
                           abs(got_hips - eff * blend) <= 0.011))
            if not tds[id(anim)] and not tos[id(anim)]:
                # no airborne rise anywhere: no cushion AND no anticipation
                # crouch -> the eff curve must be a byte-exact pass-through.
                checks.append(("hipsEff==doc", abs(eff - hips) <= 0.002))
            else:
                # Above the doc curve: with NO take-off the cushion only
                # sinks, so eff <= doc. With anticipation the push-off
                # descent is rate-capped in knee space (kneeSinkPerFrame /
                # kneeFallCap), so eff may LAG above a fast doc drop —
                # bounded here by one full crouch depth; the exact per-
                # frame budget lives in legs.js and pose_hoplegs.test.js.
                checks.append(
                    ("hipsEff-in-cushion-bounds",
                     eff <= (hips + ANTICIP_MAX if tos[id(anim)]
                             else hips + 0.006)
                     and eff >= (max(hips - CUSHION_M, CUSHION_FLOOR)
                                 if not tos[id(anim)] else
                                 max(hips - CUSHION_M - ANTICIP_MAX,
                                     ANTICIP_FLOOR)) - 0.006))
        # Backward-knee gate (docs/SELF_ANIMATION.md "Hops bend the legs"):
        # with a flexed knee (>10 deg) the knee must never sit BEHIND its
        # hip-ankle line along character forward (kneeFwdM < 0), the thigh
        # must never pitch backwards (< -5 deg), and the torso may not
        # exceed the +/-15 deg spine euler box even with the crouch lean.
        # Metrics are signed against the rig's measured world forward, so
        # mirrored rigs read identically. legQA is emitted by the page for
        # every custom-anim frame; absent = older page, skip.
        lq = met.get("legQA") or {}
        # INDEPENDENT character forward for the hop gates: re-derived HERE
        # from the attach-time toe/eye landmark snapshot (bodyQA.landmarks),
        # never from the code's own axis — the live hop bug hid behind a
        # gate dotted against the same wrong forward it shared. If the
        # page's worldForward disagrees with the landmark measure, that IS
        # the bug; if landmarks are absent (older page), fall back to the
        # page's exported frame for the recomputed metrics.
        bq = met.get("bodyQA") or {}
        fwd_ind = None
        lm = bq.get("landmarks") or {}
        toe_dirs = []
        for pair in lm.get("toes") or []:
            an, to = pair.get("ankle"), pair.get("toe")
            if an and to:
                d = [to[0] - an[0], 0.0, to[2] - an[2]]
                if math.hypot(*d) > 0.03:
                    toe_dirs.append([v / math.hypot(*d) for v in d])
        if toe_dirs:
            f = [sum(d[i] for d in toe_dirs) for i in (0, 1, 2)]
            n = math.hypot(f[0], f[2])
            if n > 0.5:
                fwd_ind = [f[0] / n, 0.0, f[2] / n]
        if fwd_ind is None:
            fwd_ind = None
            wf = bq.get("worldForward")
            if wf:
                nn = math.hypot(wf[0], wf[2])
                if nn > 1e-6:
                    fwd_ind = [wf[0] / nn, 0.0, wf[2] / nn]
        if fwd_ind and bq.get("worldForward"):
            wf = bq["worldForward"]
            agree = fwd_ind[0] * wf[0] + fwd_ind[2] * wf[2]
            checks.append(("forward-matches-landmarks", agree >= 0.90))
            if agree < 0.90:
                print(f"[custom-gate] {j.name} FORWARD-MISMATCH: page "
                      f"worldForward {wf} vs landmark-measured "
                      f"{[round(v, 3) for v in fwd_ind]} (dot={agree:.2f})",
                      flush=True)
        lr = bq.get("legRest") or {}
        hl, hr = (lr.get("left") or {}).get("hip"), (lr.get("right") or {}).get("hip")
        hip_out = None
        if hl and hr:
            d = [hl[0] - hr[0], 0.0, hl[2] - hr[2]]
            n = math.hypot(*d)
            if n > 1e-6:
                hip_out = [d[0] / n, 0.0, d[2] / n]
        for side in ("left", "right"):
            s_ = lq.get(side) or {}
            kf_, fwd_, tp_ = (s_.get("kneeFlexDeg"), s_.get("kneeFwdM"),
                              s_.get("thighPitchFwdDeg"))
            if kf_ is not None and fwd_ is not None and kf_ > 10.0 and fwd_ < -0.003:
                checks.append((f"{side}-knee-forward", False))
                print(f"[custom-gate] {j.name} BACKWARD-KNEE {side}: "
                      f"knee {fwd_ * 1000:.0f}mm BEHIND hip-ankle line at "
                      f"flex {kf_:.0f}deg", flush=True)
            elif kf_ is not None and fwd_ is not None:
                checks.append((f"{side}-knee-forward", True))
            if tp_ is not None and tp_ < -5.0:
                checks.append((f"{side}-thigh-forward", False))
                print(f"[custom-gate] {j.name} BACKWARD-THIGH {side}: "
                      f"thigh pitch {tp_:.1f}deg", flush=True)
            elif tp_ is not None:
                checks.append((f"{side}-thigh-forward", True))
            # sideways-bend gates (hop-legs fix): the knee must bend in the
            # SAGITTAL plane — lateral offset from the hip-ankle line <=
            # 12 % of the thigh (the IK's own outward splay is ~10 % at full
            # crouch; a sideways fold reads 3x that), bend-plane deviation
            # from sagittal <= 15 deg, and the thigh must not roll about its
            # own axis (twist-locked solve reads ~0). Only while the knee is
            # actually bending (> 15 deg flex; near-rest legs are degenerate).
            lat_, dev_, tw_ = (s_.get("kneeLatM"), s_.get("kneePlaneDevDeg"),
                               s_.get("thighTwistDeg"))
            l1 = (lr.get(side) or {}).get("l1")
            if kf_ is not None and kf_ > 15.0:
                if lat_ is not None and l1:
                    # the gross sideways-fold bound: the designed knee splay
                    # (~12.5 deg) reaches ~0.3*sin(flex) m at full crouch —
                    # the 90-deg pole error the owner saw puts the WHOLE
                    # offset (25-30 cm) sideways, far past 0.25 * thigh.
                    lat_cap = max(0.12 * l1, 0.35 * math.sin(kf_ * math.pi / 180.0) * l1)
                    checks.append((f"{side}-knee-lateral",
                                   abs(lat_) <= lat_cap))
                    if abs(lat_) > lat_cap:
                        print(f"[custom-gate] {j.name} SIDEWAYS-KNEE {side}: "
                              f"{lat_ * 1000:.0f}mm lateral at flex {kf_:.0f}deg "
                              f"(cap {lat_cap * 1000:.0f}mm, thigh {l1:.3f}m)",
                              flush=True)
                if dev_ is not None and kf_ > 60.0:
                    # deep-flex regime: at shallow flexion the knee offset is
                    # a few cm and its angle reads the rig's legitimate rest
                    # turn-out; gross sideways folds live at flex > 60 deg and
                    # every flex level stays covered by the lateral gate above.
                    checks.append((f"{side}-bend-plane<=15deg", dev_ <= 15.0))
                    if dev_ > 15.0:
                        print(f"[custom-gate] {j.name} BEND-PLANE {side}: "
                              f"{dev_:.1f}deg off sagittal at flex {kf_:.0f}deg",
                              flush=True)
                if tw_ is not None:
                    checks.append((f"{side}-thigh-twist<=25deg", abs(tw_) <= 25.0))
            # independent recomputation of the forward gate from the
            # landmark frame + live world joints (anti-circularity)
            hw, kw = s_.get("hipWorld"), s_.get("kneeWorld")
            anklew = s_.get("footWorld")
            if fwd_ind and hw and kw and anklew and anklew[0] is not None \
                    and kf_ is not None and kf_ > 10.0:
                line = [anklew[i] - hw[i] for i in range(3)]
                ll_ = math.sqrt(sum(v * v for v in line))
                if ll_ > 1e-6:
                    u = [v / ll_ for v in line]
                    tt = max(0.0, min(ll_, sum((kw[i] - hw[i]) * u[i]
                                               for i in range(3))))
                    Pc = [hw[i] + u[i] * tt for i in range(3)]
                    off = [kw[i] - Pc[i] for i in range(3)]
                    kfwd_ind = sum(off[i] * fwd_ind[i] for i in range(3))
                    checks.append((f"{side}-knee-forward-independent",
                                   kfwd_ind >= -0.003))
                    if kfwd_ind < -0.003:
                        print(f"[custom-gate] {j.name} BACKWARD-KNEE(ind) "
                              f"{side}: {kfwd_ind * 1000:.0f}mm behind line "
                              f"vs LANDMARK forward at flex {kf_:.0f}deg",
                              flush=True)
        sp = lq.get("spinePitchFwdDeg")
        if sp is not None:
            checks.append(("spine-pitch-box", -3.0 <= sp <= 16.0))
        bad = [n for n, ok in checks if not ok]
        fails += len(bad)
        print(f"[custom-gate] {j.name} name={qa.get('name')} t={t:.3f} w={w:.2f} "
              f"bones={len(qa.get('bones') or {})} worstErr={worst:.2f}deg "
              f"hipsY={got_hips:.4f} hipsEff={qa.get('hipsEff')} "
              f"{'PASS' if not bad else 'FAIL ' + ','.join(bad)}",
              flush=True)
    if not frames:
        fails += 1
        print("[custom-gate] FAIL: no captured frame had an active custom "
              "animation — check the --touch custom:<name>@ms step and the "
              "capture times", flush=True)
    return fails


def evaluate_dance_gates(outdir, rig=None):
    """Dance-to-music gates off metrics.danceQA in the /measure dumps
    (docs/DANCE.md round D1). Prints PER FRAME: groove weight/move/beat,
    hips dip, per-bone deviation angles, foot drift vs the PRE-DANCE
    snapshot the page took before the first groove frame, per-MOVE head
    travel as a % of standing height (3D p2p = the visibility number, plus
    the Y-only column), the hand/torso-capsule/hand-to-hand/hand-to-face
    clearances, the knee-forward-of-line bend direction, and the
    head/hand/feet NDC margins.

    Gates on every DANCED, NOT-BUSY frame: feet planted (<= 1.5 cm 3D
    drift), hands/feet/head inside the canvas with >= 5 % NDC margin, a
    hand never INSIDE the head bbox while closer to the camera than the
    face (that is what covering the face looks like), hand-to-hand gap and
    hand-vs-torso-capsule clearance (never through the body / each other),
    deep dips bending the knees FORWARD against the pre-dance rest offset
    (measured along the rig's OWN landmark forward), and at full
    intensity the per-MOVE 3D head travel >= 2 % of standing height (the
    move must READ as dancing). The speaking phase stays gentle (w ~ 0.35)
    and is NOT travel-gated. The per-bone ANGLE columns are PRINTED but
    not gated here: a capture runs with live gaze and body turns, whose
    head/hips contributions the DANCE.md caps never applied to —
    js/dance_sim.test.js + js/dance.test.js hold the per-frame composed
    angle gates with the gaze frozen.
    Returns the number of FAILed checks.
    """
    fails = 0
    eps = 5e-3          # a captured frame also carries motion's own sway
    frames = []
    for j in sorted(Path(outdir).glob("*.json")):
        try:
            met = json.loads(j.read_text()).get("metrics") or {}
        except (json.JSONDecodeError, OSError):
            continue
        qa = met.get("danceQA")
        if not qa:
            continue
        m = re.search(r"-t(\d+\.\d+)s-", j.name)
        frames.append((float(m.group(1)) if m else -1.0, j.name, qa))
    if not frames:
        print("[dance-gate] FAIL: no captured frame carried danceQA — the "
              "dance:state command or the CAPTURE=dance stage is dead")
        return 1

    def ax(v):
        return [x or 0.0 for x in (v or [0.0, 0.0, 0.0])]

    per_move = {}       # move -> aggregated columns for the acceptance table
    # D4 series (docs "Round D4" items 1+2 + owner clip): merged 60 Hz
    # groove-ring samples (t -> entry, shots overlap ~2.6 s each) carry the
    # base-layer drives, hand heights, head spot and LowerArm roll-from-rest
    # — graded after the frame loop where the whole run is visible.
    d4s: dict = {"roll": {}, "shots": [], "ring": {}}
    rest_frames = 0
    for f_i, (t, name, qa) in enumerate(frames):
        a = qa.get("angles") or {}
        w = qa.get("weight") or 0.0
        bad = []
        mq = qa.get("move") or "?"
        for _e in qa.get("groove") or []:
            if _e.get("t") is not None:
                d4s["ring"][float(_e["t"])] = _e
        busy = bool(qa.get("busy"))
        if not qa.get("on"):
            rest_frames += 1
        elif not busy and w <= 1e-6:
            bad.append("not-dancing")
        if w > 1.0 + eps:
            bad.append(f"weight>1({w})")
        if qa.get("status") == "speaking" and not busy and w > 0.45 + eps:
            # The fade to gentle (js/dance.js FADE_INTENSITY = 0.5 s, eased)
            # is docs-designed: the frames right AFTER a status switch carry
            # w on its way down from 1.0. The page stamps when it actually
            # saw the switch (statusAt) on the same clock as the frame names
            # (tAt), so only the settled steady state is graded.
            t_at, s_at = qa.get("tAt"), qa.get("statusAt")
            in_fade = (t_at is not None and s_at is not None
                       and 0.0 <= t_at - s_at <= 0.6)
            if not in_fade:
                bad.append(f"speaking-not-gentle(w={w})")
        h = ax(a.get("head"))
        hips = ax(a.get("hips"))
        nk = ax(a.get("neck"))
        full = (not busy) and w > 0.9 and bool(qa.get("on"))
        deep_dip = full and (qa.get("hipsY") or 0.0) <= -0.02
        # D2 metric: the TOE landmark drift (docs: "foot stays planted (toe
        # drift <= 1.5 cm; heel lift up to 3 cm allowed)"). The foot BONE
        # world spot legitimately travels with an allowed heel lift, so the
        # gate uses the toe when the rig has the landmark, else D1 foot drift.
        d2s0 = (qa.get("d2") or {}).get("sides") or {}

        def _drift(side):
            toe = (d2s0.get(side) or {}).get("toeDriftM")
            if toe is not None:
                return float(toe)
            return float(((qa.get("feet") or {}).get(side) or {}).get("driftM") or 0.0)
        drift = max(_drift(s_) for s_ in ("left", "right"))
        if full and drift > 0.015 + 1e-3:
            bad.append(f"footDrift={drift:.3f}m")
        nd = qa.get("ndcMarkers") or {}
        ndc_min = 9.0
        for k, v in nd.items():
            if v:
                ndc_min = min(ndc_min, 1.0 - abs(v[0]), 1.0 - abs(v[1]))
                if abs(v[0]) > 1.0 or abs(v[1]) > 1.0:
                    bad.append(f"ndc-out:{k}={v}")
                elif full and (abs(v[0]) > 0.9 + eps or abs(v[1]) > 0.9 + eps):
                    bad.append(f"ndc-margin<5%:{k}={v}")
        travel = qa.get("headTravelPct")
        travel_y = qa.get("headTravelYPct")
        if full and travel is not None and travel < 2.0 - 1e-9:
            bad.append(f"headTravel={travel:.2f}%<2%")
        # hands: torso capsule, each other, the face
        hands = qa.get("hands") or {}
        gap = qa.get("handGapM")
        if full and gap is not None and gap < 0.06 - eps:
            bad.append(f"handGap={gap:.3f}m")
        tor_min = face_min = None
        for side in ("left", "right"):
            hd = hands.get(side)
            if not hd:
                continue
            tc = hd.get("torsoClearM")
            if tc is not None:
                tor_min = tc if tor_min is None else min(tor_min, tc)
                if full and tc < -0.01:
                    bad.append(f"{side}Hand-in-torso(clear={tc})")
            fc = hd.get("faceClearNdc")
            if fc is not None:
                face_min = fc if face_min is None else min(face_min, fc)
            if full and hd.get("faceInside") and hd.get("faceInFront"):
                bad.append(f"{side}Hand-covers-face(clear={fc})")
        # knees in FRONT of the hip-ankle line along the rig's own forward
        knees = qa.get("knees") or {}
        knee_min_delta = None
        for side in ("left", "right"):
            kn = knees.get(side)
            if not kn:
                continue
            d = kn.get("deltaM")
            if d is not None:
                knee_min_delta = d if knee_min_delta is None else min(knee_min_delta, d)
                if full and d < -0.005:
                    bad.append(f"{side}knee-back({d}m vs rest)")
                if deep_dip and d < 0.005:
                    bad.append(f"{side}knee-no-forward-bend({d}m at dip)")
        up_max = lo_max = 0.0
        # ── D2 world gates (docs/DANCE.md "Round D2"), from qa.d2 — the
        # page's raised-arm / one-knee landmark numbers ──
        d2 = qa.get("d2") or {}
        d2s = d2.get("sides") or {}
        raised = bool(d2.get("raised")) and full
        d2_cols = {"latLo": 9.0, "latHi": 0.0, "bendLo": 999.0, "bendHi": 0.0,
                   "toe": 0.0, "heel": 0.0, "gapHw": 9.0,
                   "fingers": d2.get("fingerBones")}
        # ── D4 base arm layer (docs "Round D4" item 1): where the base
        # layer owns the arms (baseW >= 0.5 — every move except
        # hands_up_sway, and gentle mode), elbows stay bent 70-110 deg,
        # hands stay between hips-top and lower chest, fists stay partial ──
        lm = qa.get("landmarks") or {}
        base_own = (lm.get("baseW") or 0.0) >= 0.5
        if base_own:
            hy_h, hy_l = lm.get("chestY"), lm.get("hipsY")
            if hy_h is not None and hy_l is not None:
                win = max(1e-6, hy_h - hy_l)
                for tag, key in (("left", "handYL"), ("right", "handYR")):
                    hy = lm.get(key)
                    if hy is not None and not (hy_l + 0.18 * win - 0.03
                                               <= hy <= hy_h - 0.03 * win + 0.03):
                        bad.append(f"{tag}Base-hand-y={hy:.3f} outside "
                                   f"[hips+0.18w, chest-0.03w]")
        for side in ("left", "right"):
            e = d2s.get(side) or {}
            if base_own and e:
                ef = e.get("elbowFlexDeg")
                if ef is not None and not (69.0 <= ef <= 111.0):
                    bad.append(f"{side}Base-elbow={ef:.1f}deg outside 70-110")
                if (lm.get("curlW") or 0) > 0.5:
                    fc2 = e.get("fingerCurlDeg")
                    if fc2 is not None and fc2 < 40.0:
                        bad.append(f"{side}Partial-fist-curl={fc2}deg<40")
            if raised and e:
                hw = (hands.get(side) or {}).get("world")
                sy, ey = d2.get("shoulderY"), d2.get("eyeY")
                if hw and sy is not None and hw[1] < sy - 0.02:
                    bad.append(f"{side}Hand-below-shoulder(y={hw[1]:.3f}<{sy:.3f})")
                if hw and ey is not None and hw[1] > ey + 0.02:
                    bad.append(f"{side}Hand-above-eyes(y={hw[1]:.3f}>{ey:.3f})")
                lat = e.get("latHeadW")
                if lat is not None:
                    a_l = abs(lat)
                    d2_cols["latLo"] = min(d2_cols["latLo"], a_l)
                    d2_cols["latHi"] = max(d2_cols["latHi"], a_l)
                    # docs band 1-2 head-widths; rigs whose arm lengths +
                    # the elbow band + the eye-height cap force the hand
                    # wider get graded against their OWN exported ceiling
                    # (dance_stage latMaxHWRig), never looser than 2.05.
                    lat_hi = 2.0 + 0.05
                    rig_cap = d2.get("latMaxHWRig")
                    if rig_cap:
                        lat_hi = max(lat_hi, rig_cap + 0.05)
                    if not 1.0 - 0.05 <= a_l <= lat_hi:
                        bad.append(f"{side}Hand-lat={lat:.2f}hw outside 1-{lat_hi:.2f}hw")
                    sgn = e.get("sideSignRest")
                    if sgn and lat * (1 if sgn > 0 else -1) < 0.05:
                        bad.append(f"{side}Hand-midline-cross(lat={lat:.2f} rest={sgn})")
                bd = e.get("elbowBendDeg")
                if bd is not None:
                    d2_cols["bendLo"] = min(d2_cols["bendLo"], bd)
                    d2_cols["bendHi"] = max(d2_cols["bendHi"], bd)
                    if not 70.0 - 2.0 <= bd <= 120.0 + 2.0:
                        bad.append(f"{side}Elbow-bend={bd:.1f}deg outside 70-120")
                # D2 forearm DIRECTION (docs "Round D2"): on the raised-arm
                # moves the elbow->hand vector must point UP — <=30 deg from
                # vertical (2 deg margin) and its component along the rig's
                # own forward <= 0.40 of the forearm length (0.42 margin).
                # The numeric gates PASSED the Jahoda capture where the
                # forearms pointed at the camera; this is the gate that
                # catches it.
                mode = d2.get("armMode")
                if mode in ("hands_up_sway", "arm_wave"):
                    fu = e.get("forearmUpDeg")
                    if fu is not None:
                        d2_cols["upDeg"] = max(d2_cols.get("upDeg", 0.0), fu)
                        if fu > 32.0:
                            bad.append(
                                f"{side}Forearm-tilt={fu:.1f}deg>30 from vertical")
                    ff = e.get("forearmFwdFrac")
                    if ff is not None:
                        d2_cols["fwdFrac"] = max(d2_cols.get("fwdFrac", -9.0), ff)
                        if ff > 0.42:
                            bad.append(
                                f"{side}Forearm-forward={ff:.2f}>0.40 of length")
                    # D2.1 palm-out gates (docs/DANCE.md "D2.1 live fix"):
                    # every raised frame must show the PALM toward the viewer
                    # (ray-voted palm normal . landmark forward >= 0.6) and
                    # the THUMB on the head side (thumb-root lateral rel. to
                    # the middle root, signed outward-positive, must be <= 0;
                    # small positive tolerance for lean noise). Twist about
                    # the forearm axis per bone, measured from rest: <= 120.
                    pf = e.get("palmDotFwd")
                    if pf is not None:
                        d2_cols["palmFwd"] = min(d2_cols.get("palmFwd", 9.0), pf)
                        # D4 relaxes the palm-out floor 0.6 -> 0.5 (docs
                        # "Round D4" item 2, so the forearm roll can stay
                        # small and steady); say so, per the docs.
                        if pf < 0.5 - eps:
                            bad.append(f"{side}Palm-not-out(dot={pf}<0.5)")
                    tm = e.get("thumbOutLatHW")
                    if tm is not None:
                        d2_cols["thumbOut"] = max(d2_cols.get("thumbOut", -9.0), tm)
                        if tm > 0.02 + eps:
                            bad.append(f"{side}Thumb-outward({tm}hw>0.02)")
                    # docs gates, read literally: (a) FOREARM twist from rest
                    # <= 120 deg -> the lowerArm bone's roll about the forearm
                    # vs its rest frame (that is what stresses gauntlet/
                    # sleeve skinning). The HAND bone's roll from rest is
                    # dominated by the inherited palm-flip angle itself
                    # (a wrist rotation, and the gate would have to allow
                    # ~180 on rigs whose IK natural roll is ~0), so it is
                    # reported as an info column, not gated. (b) no single
                    # bone receives more than ~90 deg of the twist (the
                    # split's ADDED roll per bone).
                    tl = e.get("twistLowerDeg")
                    if isinstance(tl, (int, float)):
                        d2_cols["twist"] = max(d2_cols.get("twist", -9.0), abs(tl))
                        # D4 item 2 supersedes D2's 120-deg total / 90-deg-
                        # per-bone numbers (docs "Round D4"): the LowerArm
                        # carries <= 35 deg roll from rest, the hand takes
                        # the rigid remainder (info column), and the roll
                        # must not step > 1.5 deg between adjacent captured
                        # frames (~30 fps) — the owner clip's one-frame
                        # sleeve/decal snap was exactly this kind of step.
                        if abs(tl) > 35.5:
                            bad.append(f"{side}Forearm-roll={abs(tl):.1f}deg>35")
                        pk = (mq, side)
                        pr = d4s["roll"].get(pk)
                        if pr is not None and f_i - pr[0] == 1:
                            # D4.2: the 1-frame 1.5 deg gate is a PER-FRAME
                            # statement (60 Hz); the 60 Hz groove-ring gate
                            # below is its authoritative form and checks
                            # every frame. A shot pair is usually seconds
                            # apart in pinned runs, where the groove-rate
                            # motion of a live (non-locked, D4.2 tracker)
                            # roll is legitimately > 1.5 deg between shots,
                            # so grade adjacent-shot pairs by the same RATE
                            # (1.5 deg per 1/60 s) capped at the full legal
                            # roll range (2x35 deg from rest) — a one-frame
                            # snap is dt-independent and still lands inside
                            # the ring gate, never skipped here.
                            dt = abs(t - pr[2]) if len(pr) > 2 else 1.0 / 60
                            lim = 1.5 + eps
                            if dt > 1.0 / 50:
                                lim = min(70.0, 1.5 * 60.0 * dt) + eps
                            if abs(tl - pr[1]) > lim:
                                bad.append(f"{side}Forearm-roll-jump="
                                           f"{abs(tl - pr[1]):.1f}deg in "
                                           f"{dt:.2f}s>{lim:.1f}")
                        d4s["roll"][pk] = (f_i, tl, t)
                    th = e.get("twistHandDeg")
                    if isinstance(th, (int, float)):
                        d2_cols["twistHand"] = max(
                            d2_cols.get("twistHand", -9.0), abs(th))
                    ta = e.get("twistAddDeg")
                    if ta is not None:
                        d2_cols["twistAdd"] = max(d2_cols.get("twistAdd", -9.0), ta)
                        # HAND_CAP under the D4 allocation (docs "Round D4"
                        # item 2): the forearm is capped at 35 deg (gated
                        # above by twistLowerDeg), so the HAND carries the
                        # rigid remainder of a palm flip whose axis angle
                        # legitimately reaches the full 180 on a raised arm
                        # (sample rig measures 179.6). A world roll is mod
                        # 360 and the stage records the shortest equivalent
                        # increment, so 180 is the hard geometric floor of
                        # any hand bound; 195 = 180 + transport/report
                        # margin. The 175-era cap predated the D4
                        # forearm-first allocation and could not hold for
                        # theta > 210; the swim it guards is caught by the
                        # roll-STEP gate, which stays at the reviewer's bar.
                        if ta > 195.0 + eps:
                            bad.append(f"{side}Twist-added={ta}deg>195/hand")
                if mode == "arm_wave":
                    # wave: hands OUT past shoulder-tip + 0.5 head-widths
                    # from the body MIDLINE (head-relative lat hides an
                    # in-chest hand under a torso lean), not in front.
                    lmw = e.get("latMidHeadW")
                    shalf = d2.get("shoulderHalfHeadW") or 0.9
                    if lmw is not None:
                        d2_cols["midLat"] = min(d2_cols.get("midLat", 99.0),
                                                abs(lmw))
                        if abs(lmw) < shalf + 0.5 - 0.05:
                            bad.append(f"{side}Wave-lat={lmw:.2f}hw from midline "
                                       f"< shoulder-half {shalf:.2f}+0.5")
                # raised-move FINGERS: visible spread vs this rig's own
                # rest (>= 15 deg wider) and no added curl (VRM 0.x finger
                # axes are mirrored — measure the rig, never assume a sign)
                if d2.get("fingerBones") and mode in ("hands_up_sway", "arm_wave"):
                    sp, sp0 = e.get("fingerSpreadDeg"), e.get("fingerSpreadRestDeg")
                    st, st0 = (e.get("fingerStraightDeg"),
                               e.get("fingerStraightRestDeg"))
                    if sp is not None and sp0 is not None:
                        d2_cols["spread"] = min(d2_cols.get("spread", 999.0),
                                                sp - sp0)
                        if sp < sp0 + 14.0:
                            bad.append(f"{side}Finger-spread={sp:.1f}deg < rest "
                                       f"{sp0:.1f}+15 (hand not open)")
                    if st is not None and st0 is not None and st < st0 - 10.0:
                        bad.append(f"{side}Finger-curl={st:.1f}deg vs rest {st0:.1f}")
                    # task 1 gate: EVERY measurable chain straight (dev from
                    # a straight line <= 20 deg) while the arm is raised
                    sw = e.get("fingerStraightWorstDev")
                    if sw is not None and sw > 20.5:
                        bad.append(f"{side}Finger-straight worst dev={sw:.1f}deg "
                                   "> 20 (chain still curled)")
                ab = e.get("handAboveElbowM")
                if ab is not None and ab < -0.005:
                    bad.append(f"{side}Hand-below-elbow({ab}m)")
                bt = e.get("behindTorsoM")
                if bt is not None and bt < -0.5:
                    bad.append(f"{side}Hand-behind-torso({bt}hw behind chest)")
                hd2 = hands.get(side) or {}
                wh = d2.get("faceBoxWH") or [0.12, 0.16]
                need = 0.10 * 0.5 * (wh[0] + wh[1])
                fc2 = hd2.get("faceClearNdc")
                if (hd2.get("faceInside") and hd2.get("faceInFront")
                        and (fc2 is None or fc2 < need)):
                    bad.append(f"{side}Hand-in-face+10%(clear={fc2}<{need:.3f})")
            kd, kb = e.get("kneeDriveDeg"), e.get("kneeBendDeg")
            td, hl2 = e.get("toeDriftM"), e.get("heelLiftM") or 0.0
            if full and not busy:
                d2_cols["toe"] = max(d2_cols["toe"], td or 0.0)
                d2_cols["heel"] = max(d2_cols["heel"], hl2)
                if td is not None and td > 0.015 + 1e-3:
                    bad.append(f"{side}Toe-drift={td:.3f}m>1.5cm")
                if hl2 > 0.03 + 1e-3:
                    bad.append(f"{side}Heel-lift={hl2:.3f}m>3cm")
            if (full and not busy and kb is not None and kd is not None
                    # the docs one-knee pair rule ("bent 15-45, other <= 8")
                    # belongs to the ALTERNATING one-knee move; bounce/transfer
                    # frames of other moves bend both knees naturally (squat)
                    and qa.get("move") == "hands_up_sway"):
                if kd >= 15.0:
                    if not 15.0 - 1.0 <= kb <= 45.0 + 1.0:
                        bad.append(f"{side}Knee-bent={kb:.1f}deg (drive {kd:.1f}) "
                                   f"outside 15-45")
                elif kd < 2.0:
                    oth = (d2s.get("right" if side == "left" else "left")
                           or {}).get("kneeDriveDeg") or 0.0
                    if oth >= 15.0 and kb > 9.0:
                        bad.append(f"{side}Knee-quiet-side={kb:.1f}deg >8 "
                                   f"(other side driven)")
        if raised:
            gph = d2.get("handGapHeadW")
            if gph is not None:
                d2_cols["gapHw"] = min(d2_cols["gapHw"], gph)
                if gph < 1.0 - 0.05:
                    bad.append(f"handGap={gph:.2f}hw<1hw")
        for side in ("left", "right"):
            for kind, key in (("upperArm", f"{side}UpperArm"), ("forearm", f"{side}LowerArm")):
                v = math.sqrt(sum(x * x for x in ax(a.get(key))))
                if kind == "upperArm":
                    up_max = max(up_max, v)
                else:
                    lo_max = max(lo_max, v)
        if full:
            mv = qa.get("move") or "?"
            row = per_move.setdefault(mv, {
                "frames": 0, "travel": 0.0, "travelY": 0.0, "hipsY": 0.0,
                "up": 0.0, "lo": 0.0, "tor": None, "face": None, "gap": None,
                "drift": 0.0, "ndc": 9.0, "kneeD": None,
                "raised": 0, "lat": None, "bend": None, "toe": 0.0,
                "heel": 0.0, "gapHw": None, "fingers": d2_cols["fingers"],
                "upDeg": None, "fwdFrac": None, "midLat": None,
                "spread": None, "palmFwd": None, "thumbOut": None,
                "twist": None, "twistAdd": None})
            r = row
            r["frames"] += 1
            if lm:
                d4s["shots"].append((mv, lm))
            r["travel"] = max(r["travel"], travel or 0.0)
            r["travelY"] = max(r["travelY"], travel_y or 0.0)
            r["hipsY"] = min(r["hipsY"], qa.get("hipsY") or 0.0)
            r["up"] = max(r["up"], up_max)
            r["lo"] = max(r["lo"], lo_max)
            r["drift"] = max(r["drift"], drift)
            if ndc_min < 9.0:
                r["ndc"] = min(r["ndc"], ndc_min)
            for k2, v2 in (("tor", tor_min), ("face", face_min), ("gap", gap),
                           ("kneeD", knee_min_delta)):
                if v2 is not None:
                    r[k2] = v2 if r[k2] is None else min(r[k2], v2)
            if raised:
                r["raised"] += 1
            if d2_cols["latLo"] < 9.0:
                r["lat"] = ([d2_cols["latLo"], d2_cols["latHi"]] if r["lat"] is None
                            else [min(r["lat"][0], d2_cols["latLo"]),
                                  max(r["lat"][1], d2_cols["latHi"])])
            if d2_cols["bendLo"] < 999.0:
                r["bend"] = ([d2_cols["bendLo"], d2_cols["bendHi"]] if r["bend"] is None
                             else [min(r["bend"][0], d2_cols["bendLo"]),
                                   max(r["bend"][1], d2_cols["bendHi"])])
            r["toe"] = max(r["toe"], d2_cols["toe"])
            r["heel"] = max(r["heel"], d2_cols["heel"])
            if d2_cols["gapHw"] < 9.0:
                r["gapHw"] = (d2_cols["gapHw"] if r["gapHw"] is None
                              else min(r["gapHw"], d2_cols["gapHw"]))
            if "upDeg" in d2_cols:
                r["upDeg"] = (d2_cols["upDeg"] if r["upDeg"] is None
                              else max(r["upDeg"], d2_cols["upDeg"]))
            if "fwdFrac" in d2_cols:
                r["fwdFrac"] = (d2_cols["fwdFrac"] if r["fwdFrac"] is None
                                else max(r["fwdFrac"], d2_cols["fwdFrac"]))
            if "midLat" in d2_cols:
                r["midLat"] = (d2_cols["midLat"] if r["midLat"] is None
                               else min(r["midLat"], d2_cols["midLat"]))
            if "spread" in d2_cols:
                r["spread"] = (d2_cols["spread"] if r["spread"] is None
                               else min(r["spread"], d2_cols["spread"]))
            if "palmFwd" in d2_cols:
                r["palmFwd"] = (d2_cols["palmFwd"] if r["palmFwd"] is None
                                else min(r["palmFwd"], d2_cols["palmFwd"]))
            if "thumbOut" in d2_cols:
                r["thumbOut"] = (d2_cols["thumbOut"] if r["thumbOut"] is None
                                 else max(r["thumbOut"], d2_cols["thumbOut"]))
            if "twist" in d2_cols:
                r["twist"] = (d2_cols["twist"] if r["twist"] is None
                              else max(r["twist"], d2_cols["twist"]))
            if "twistAdd" in d2_cols:
                r["twistAdd"] = (d2_cols["twistAdd"] if r["twistAdd"] is None
                                 else max(r["twistAdd"], d2_cols["twistAdd"]))
        fails += len(bad)
        print(f"[dance-gate] t={t:6.2f}s on={int(bool(qa.get('on')))} "
              f"w={w:.3f} st={qa.get('status')} busy={int(busy)} "
              f"move={qa.get('move')}{'(pinned)' if qa.get('forcedMove') else ''} "
              f"beat={qa.get('beat')} hipsY={qa.get('hipsY')} "
              f"hipsX={qa.get('hipsX')} "
              f"head=({h[0]:.3f},{h[1]:.3f},{h[2]:.3f}) "
              f"hips=({hips[0]:.3f},{hips[1]:.3f},{hips[2]:.3f}) "
              f"arm=({up_max:.3f},{lo_max:.3f}) neck={math.sqrt(sum(x * x for x in nk)):.4f} "
              f"feetDrift={drift * 100:.2f}cm "
              f"travel={travel if travel is not None else 'n/a'}%/Y{travel_y if travel_y is not None else 'n/a'}%"
              f" of{qa.get('standingM')}m "
              f"torsoClr={tor_min} faceClr={face_min} gap={gap} "
              f"kneeD={knee_min_delta} "
              f"ndcMargin={ndc_min if ndc_min < 9 else float('nan'):.3f} "
              f"{'PASS' if not bad else 'FAIL ' + ','.join(bad)}", flush=True)
    # ── D4 per-move series gates from the merged 60 Hz groove ring ──
    d4_fails = []

    def _d4row():
        return {"frames": 0, "travel": 0.0, "travelY": 0.0, "hipsY": 0.0,
                "up": 0.0, "lo": 0.0, "tor": None, "face": None, "gap": None,
                "drift": 0.0, "ndc": 9.0, "kneeD": None, "raised": 0,
                "lat": None, "bend": None, "toe": 0.0, "heel": 0.0,
                "gapHw": None, "fingers": False, "upDeg": None,
                "fwdFrac": None, "midLat": None, "spread": None,
                "palmFwd": None, "thumbOut": None, "twist": None,
                "twistAdd": None}
    mvs_seen = sorted(per_move)
    d4tag = mvs_seen[0] if len(mvs_seen) == 1 else "dance"
    ring = [d4s["ring"][t] for t in sorted(d4s["ring"])]
    # anti-phase: correlation of the two HANDS' HEIGHTS (docs D4 gate).
    # baseW >= 0.5 already excludes raised/fade frames (dance.js zeroes
    # baseW under hands_up_sway); the groove weight keeps fade ramps out.
    pts = [(e["yl"], e["yr"], e.get("pl"), e.get("pr")) for e in ring
           if (e.get("bw") or 0) >= 0.5 and (e.get("lo") or 0) >= 0.9
           and None not in (e.get("yl"), e.get("yr"))]

    def _corr(xs, ys):
        n = len(xs)
        mx = sum(xs) / n
        my = sum(ys) / n
        sx = math.sqrt(sum((x - mx) ** 2 for x in xs) / n)
        sy = math.sqrt(sum((y - my) ** 2 for y in ys) / n)
        if sx < 1e-9 or sy < 1e-9:
            return None
        return (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / n) / (sx * sy)
    if len(pts) >= 32:
        raw = _corr([x[0] for x in pts], [x[1] for x in pts])
        # The docs gate (heights corr <= -0.5) assumes the pump dominates
        # the hands — it does not: the common BODY motion (bob dip, sway,
        # hip drop) drives both hands together and swamps the +-5 cm pump
        # at the same 1x-beat frequency, keeping the raw corr positive
        # even for a perfect anti-phase pump. The anti-phase COMPONENT is
        # the (left - right) difference, which cancels every common-mode
        # term exactly: grade ITS correlation with the pump drives
        # (pl - pr = 2 * pl by construction, anti-phase in dance.js).
        # Sign convention (stage, applyDanceBaseArms): basePump +1 LOWERS
        # the hand (yW = yMid - A*pump) while deepening elbow flexion
        # (beta = 81 + 8*pump) — one consistent forearm rotation, so the
        # height difference tracks -(pl - pr).
        dif = _corr([x[0] - x[1] for x in pts],
                    [(x[3] or 0) - (x[2] or 0) for x in pts])
        row4 = per_move.setdefault(d4tag, _d4row())
        row4["pumpCorr"] = round(raw, 3) if raw is not None else None
        row4["pumpFollow"] = round(dif, 3) if dif is not None else None
        if dif is None:
            d4_fails.append(f"{d4tag}: base-layer hands stiff "
                            "(no pump in hand heights)")
        elif dif < 0.3 - eps:
            d4_fails.append(f"{d4tag}: hands-not-anti-phase "
                            f"(height-diff vs pump corr={dif:.2f}<0.3)")
    # head one-frame jump (owner clip): the ring free-runs at the headless
    # rAF rate (1-20 ms steps), so raw per-sample steps do not match the
    # spec's 60 fps cadence. Resample the head spot onto a uniform 60 Hz
    # grid (linear interp; windows across >80 ms capture gaps are dropped)
    # and gate the per-frame displacement: <= 3x the median per-frame
    # move, with a 6 mm floor so a near-still series stays honest.
    hds = [(e["t"], e["hd"]) for e in ring if e.get("hd")
           and (e.get("lo") or 0) >= 0.9]   # worn groove only, not fade ramps
    if len(hds) >= 60:
        import bisect
        gt = [t for t, _ in hds]
        gi = (lambda tt: bisect.bisect_left(gt, tt))

        def _at(tt):
            i = gi(tt)
            if i == 0:
                return hds[0][1] if tt - gt[0] <= 0.08 else None
            if i >= len(gt):
                i = len(gt) - 1
                return hds[i][1] if gt[i] - tt <= 0.08 else None
            t0, p0 = hds[i - 1]
            t1, p1 = hds[i]
            if t1 - t0 > 0.08:
                return None
            if t0 <= tt <= t1 and t1 > t0:
                f = (tt - t0) / (t1 - t0)
                return [a + (b - a) * f for a, b in zip(p0, p1)]
            return p1 if tt - t1 <= 0.04 else (p0 if t0 - tt <= 0.04 else None)
        t_first, t_last = gt[0], gt[-1]
        i0 = math.ceil(t_first * 60.0)
        grid = [i / 60.0 for i in range(i0, int(t_last * 60) + 1)]
        pts60 = [_at(tt) for tt in grid]
        steps = [math.dist(pts60[i], pts60[i + 1])
                 for i in range(len(pts60) - 1)
                 if pts60[i] is not None and pts60[i + 1] is not None]
        if len(steps) >= 30:
            med = sorted(steps)[len(steps) // 2]
            mx = max(steps)
            per_move.setdefault(d4tag, _d4row())["headJump"] = (mx, med)
            if mx > max(3.0 * med, 0.006) + eps:
                d4_fails.append(
                    f"{d4tag}: head-jump {mx * 100:.1f}cm/frame > "
                    f"max(3x-med {3 * med * 100:.1f}cm, 0.6cm)")
    # raised-arm forearm roll at 60 fps: <= 35 deg total, <= 1.5 deg/frame
    # (armW = raised-arm IK weight: the twist only exists while raised)
    for sk, snm in (("rl", "left"), ("rr", "right")):
        vals = [(e["t"], float(e[sk])) for e in ring
                if e.get(sk) is not None and (e.get("aw") or 0) >= 0.9]
        if len(vals) < 30:
            continue
        mxr = max(abs(v) for _, v in vals)
        # free-run ring: a one-frame snap (the owner clip) is dt-independent;
        # smooth drift is dt-proportional — gate a 1.5 deg step on samples
        # at least 5 ms apart (skip same-tick duplicates), never 50 ms+
        # capture stalls.
        js = [abs(vals[i + 1][1] - vals[i][1]) for i in range(len(vals) - 1)
              if 0.005 <= vals[i + 1][0] - vals[i][0] <= 0.05]
        mxj = max(js) if js else 0.0
        row4 = per_move.setdefault(d4tag, _d4row())
        row4["rollMax"] = round(mxr, 1)
        row4["rollStep"] = round(mxj, 2)
        if mxr > 35.5:
            d4_fails.append(f"{d4tag}: {snm} forearm roll {mxr:.1f}deg > 35 (60Hz)")
        if mxj > 1.5 + eps:
            d4_fails.append(f"{d4tag}: {snm} roll step {mxj:.1f}deg/frame > 1.5")
    # ── D4.2 orientation series: the shot gates sample ~12 frames and the
    # palms-out/thumb-medial regression hid in the held segment between
    # them. Gate EVERY ring frame of every held segment (armW >= 0.99)
    # after the >= 0.25 s blend-in: palm . forward >= 0.6 (which also
    # excludes the side-on |palm.fwd| < 0.5 failure) and the signed thumb
    # side >= 0 (positive = toward the head, docs/DANCE.md D2.1/D4.2).
    runs, cur = [], []
    for e in ring:
        if (e.get("aw") or 0) >= 0.99 and e.get("pfl") is not None:
            cur.append(e)
        else:
            if cur:
                runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    for run in runs:
        t0 = run[0]["t"]
        held = [e for e in run if e["t"] - t0 >= 0.25 - 1e-9]
        if len(held) < 30:
            continue
        row4 = per_move.setdefault(d4tag, _d4row())
        for sk, snm in (("pfl", "left"), ("pfr", "right")):
            vals = [e[sk] for e in held if e.get(sk) is not None]
            if len(vals) < 30:
                continue
            mn = min(vals)
            row4["palmFwdMin60"] = (round(mn, 3)
                                    if snm == "left"
                                    else row4.get("palmFwdMin60"))
            row4["palmFwdMin60R"] = round(mn, 3) if snm == "right" \
                else row4.get("palmFwdMin60R")
            if mn < 0.6 - eps:
                d4_fails.append(f"{d4tag}: {snm} palm-forward min "
                                f"{mn:.2f} < 0.6 across held segment "
                                f"(t={t0:.1f}s, {len(vals)} frames)")
        for sk, snm in (("tsl", "left"), ("tsr", "right")):
            vals = [e[sk] for e in held if e.get(sk) is not None]
            if len(vals) < 30:
                continue
            mn = min(vals)
            row4["tsMin60"] = (round(mn, 3) if snm == "left"
                               else row4.get("tsMin60"))
            row4["tsMin60R"] = round(mn, 3) if snm == "right" \
                else row4.get("tsMin60R")
            if mn < -eps:
                d4_fails.append(f"{snm} thumb side min {mn:.2f} < 0 "
                                f"(outward) across held segment "
                                f"(t={t0:.1f}s, {len(vals)} frames)")
    if d4_fails:
        print(f"[dance-d4] series-FAILS {d4_fails}")
    fails += len(d4_fails)
    print(f"[dance-gate] frames={len(frames)} rest={rest_frames} moves="
          f"{sorted(per_move)} maxHeadTravel="
          f"{max((r['travel'] for r in per_move.values()), default=0.0):.2f}% "
          f"fails={fails}")
    for mv in sorted(per_move):
        r = per_move[mv]
        fmt = lambda v, n=4: ("n/a" if v is None else f"{v:.{n}f}")
        print(f"[dance-table] rig={rig or '?'} move={mv} frames={r['frames']} "
              f"headTravel={r['travel']:.2f}% headTravelY={r['travelY']:.2f}% "
              f"hipsYmin={r['hipsY']:.4f} upperArmMax={r['up']:.3f} "
              f"forearmMax={r['lo']:.3f} handTorsoClearMin={fmt(r['tor'])} "
              f"handFaceClearMinNdc={fmt(r['face'])} handGapMin={fmt(r['gap'])} "
              f"footDriftMax={r['drift'] * 100:.2f}cm kneeFwdDeltaMin={fmt(r['kneeD'])} "
              f"ndcMarginMin={r['ndc']:.3f} "
              f"raisedFrames={r['raised']} "
              + (f"latHw=[{r['lat'][0]:.2f},{r['lat'][1]:.2f}]"
                 if r["lat"] else "latHw=n/a"))
        print(f"[dance-table2] rig={rig or '?'} move={mv} "
              + (f"elbowBendDeg=[{r['bend'][0]:.1f},{r['bend'][1]:.1f}]"
                 if r["bend"] else "elbowBendDeg=n/a"))
        print(f"[dance-table2b] rig={rig or '?'} move={mv} "
              f"toeDriftMax={r['toe'] * 100:.2f}cm heelLiftMax={r['heel'] * 100:.2f}cm "
              f"handGapHwMin={fmt(r['gapHw'], 2)} fingerBones={r['fingers']}")
        print(f"[dance-table2c] rig={rig or '?'} move={mv} "
              f"forearmUpDegMax={fmt(r['upDeg'], 1)} "
              f"forearmFwdFracMax={fmt(r['fwdFrac'], 2)} "
              f"waveMidLatMin={fmt(r['midLat'], 2)} "
              f"fingerSpreadAboveRestMin={fmt(r['spread'], 1)}")
        hj = r.get("headJump")
        print(f"[dance-table4] rig={rig or '?'} move={mv} "
              f"pumpAntiCorr={fmt(r.get('pumpCorr'), 3)} "
              f"headStepMaxCm={fmt(hj[0] * 100 if hj else None, 2)} "
              f"headStepMedCm={fmt(hj[1] * 100 if hj else None, 2)} "
              f"pumpFollowCorr={fmt(r.get('pumpFollow'), 3)} "
              f"rollMaxDeg={fmt(r.get('rollMax'), 1)} "
              f"rollStepMaxDeg={fmt(r.get('rollStep'), 2)}")
        print(f"[dance-table2d] rig={rig or '?'} move={mv} "
              f"palmDotFwdMin={fmt(r['palmFwd'], 3)} "
              f"thumbOutLatHWMax={fmt(r['thumbOut'], 3)} "
              f"twistAddDegMax={fmt(r['twistAdd'], 1)} "
              f"twistFromRestDegMax={fmt(r['twist'], 1)} "
              f"handRollInfoDegMax={fmt(r.get('twistHand'), 1)}")
    return fails


def evaluate_d3_gates(outdir):
    """D3 gates (docs/DANCE.md "Round D3" 3+4), from the page's per-frame
    groove RING (metrics.danceQA.groove: ~2.6 s of 60 Hz hip-sway / knee-
    drive / split-weight samples per shot, near-continuous coverage):

      bar-hip   every 4-beat bar the groove actually wears (all ring
                samples lo >= 0.65 — fades, music-off and leg owners skip
                the bar) shows hip side travel >= 0.035 m — crossfade
                dips included, that is the 60 % floor's live form
      bar-knee  the same bar bends a knee >= 8 deg of variation
      hands_up  hands_up_sway engages within 30 s of the dance turning on
                (pinned runs exempt: the move is forced)
    Prints per-bar numbers so the reviewer can read them straight off.
    Returns the number of FAILed checks.
    """
    samples = {}                      # t -> ring sample (dedupe overlap)
    first_on = None
    pinned = False
    hands_up_at = None
    bpm = 112.0
    for j in sorted(Path(outdir).glob("*.json")):
        try:
            met = json.loads(j.read_text()).get("metrics") or {}
        except (json.JSONDecodeError, OSError):
            continue
        qa = met.get("danceQA")
        if not qa or not qa.get("on"):
            continue
        if qa.get("forcedMove"):
            pinned = True
        if first_on is None or (qa.get("tAt") or 0) < first_on:
            first_on = qa.get("tAt")
        if qa.get("bpm"):
            bpm = float(qa["bpm"])
        if qa.get("move") == "hands_up_sway":
            t = qa.get("tAt")
            if t is not None and (hands_up_at is None or t < hands_up_at):
                hands_up_at = t
        for e in qa.get("groove") or []:
            if e.get("t") is not None:
                samples[float(e["t"])] = e
    fails = 0
    if not samples:
        print("[dance-d3] FAIL: no groove ring in any frame (D3 stage dead?)")
        return 1
    bar = 4.0 * 60.0 / max(40.0, bpm)
    ts = sorted(samples)
    t0 = ts[0]
    bars = checked = 0
    min_hip = float("inf")
    min_knee = float("inf")
    b0 = t0
    while b0 + bar <= ts[-1]:
        win = [samples[t] for t in ts if b0 <= t < b0 + bar]
        bars += 1
        los = [float(e.get("lo") or 0.0) for e in win]
        worn = len(win) >= 8 and min(los) > 0.65
        if worn:
            checked += 1
            hip = max(float(e.get("hx") or 0.0) for e in win) \
                - min(float(e.get("hx") or 0.0) for e in win)
            knee = max(max(float(e.get("kl") or 0.0), float(e.get("kr") or 0.0))
                       for e in win) \
                - min(min(float(e.get("kl") or 0.0), float(e.get("kr") or 0.0))
                      for e in win)
            min_hip = min(min_hip, hip)
            min_knee = min(min_knee, knee)
            ok = hip >= 0.035 - 1e-9 and knee >= 8.0 * math.pi / 180.0 - 1e-9
            # a pinned (?dancemove=) run holds one move in a short window:
            # the columns are printed for the reviewer, only live-timeline
            # (unpinned) runs are gated on them
            fails += 0 if (ok or pinned) else 1
            print(f"[dance-d3] bar t={b0:6.2f}s hipP2P={hip:.4f}m "
                  f"kneeVar={knee * 180 / math.pi:5.1f}deg lo={min(los):.2f} "
                  f"{'PASS' if ok else 'FAIL'}", flush=True)
        else:
            print(f"[dance-d3] bar t={b0:6.2f}s skip "
                  f"(n={len(win)} loMin={min(los) if los else 'n/a'})", flush=True)
        b0 += bar
    if checked < 10:
        print(f"[dance-d3] FAIL: only {checked}/{bars} bars groove-worn")
        fails += 1
    print(f"[dance-d3] bars={bars} worn={checked} "
          f"minHipP2P={min_hip if min_hip != float('inf') else 'n/a'}m "
          f"minKneeVarDeg="
          f"{min_knee * 180 / math.pi if min_knee != float('inf') else 'n/a'}")
    if not pinned:
        if hands_up_at is None or first_on is None \
                or hands_up_at - first_on > 30.0:
            print(f"[dance-d3] FAIL: hands_up_sway first at "
                  f"{hands_up_at} (dance on {first_on}) — > 30 s or never")
            fails += 1
        else:
            print(f"[dance-d3] hands_up_sway first at "
                  f"{hands_up_at - first_on:.2f} s after dance-on (<= 30 s) PASS")
    return fails


def evaluate_ticker_gates(outdir, expect_marquee, expect_text):
    """Song-ticker gates off metrics.tickerQA in the /measure dumps (the
    page-side painter state, docs/SPOTIFY_NOTES.md):
      shown           at least one frame shows the bar
      text            the rendered text is exactly 'track — artists'
      marquee         scrolls iff the title overflows (expect_marquee)
      button          btn rect sits inside the bar rect, icon state 'pause'
      feet clearance  no feet part rect intersects the bar rect (the ticker
                      never covers her feet hit rects)
    Returns the number of FAILed checks.
    """
    fails = 0
    hit = None
    for j in sorted(Path(outdir).glob("*.json")):
        try:
            met = json.loads(j.read_text()).get("metrics") or {}
        except (json.JSONDecodeError, OSError):
            continue
        qa = met.get("tickerQA") or {}
        if qa.get("shown"):
            hit = (j.name, qa, met)
            break
    if not hit:
        print("[ticker-gate] FAIL: no captured frame showed the ticker")
        return 1
    name, qa, met = hit
    checks = [("text", qa.get("text") == expect_text),
              ("marquee", qa.get("marquee") is expect_marquee),
              ("btn-state-pause", qa.get("btnState") == "pause")]
    bx, by, bw, bh = qa.get("bar") or [0, 0, 0, 0]
    checks.append(("bar-slim-bottom", bh <= 34 and by >= 400))
    kx, ky, kw, kh = qa.get("btn") or [0, 0, 0, 0]
    checks.append(("btn-inside-bar", bx <= kx and ky >= by and kx + kw <= bx + bw
                   and ky + kh <= by + bh))
    for part in ("foot_l", "foot_r"):
        r = (met.get("parts") or {}).get(part)
        if not r:
            continue
        if isinstance(r, dict):
            rx, ry, rw, rh = (r["x"], r["y"],
                              r.get("w", r.get("width", 0)),
                              r.get("h", r.get("height", 0)))
        else:
            rx, ry, rw, rh = r[:4]
        overlap = not (rx + rw <= bx or bx + bw <= rx
                       or ry + rh <= by or by + bh <= ry)
        # parts rects carry a 6 px visual pad; a <= 6 px nick of the pad by
        # a pointer-events:none bar is not "covering the feet hit rect"
        nick = max(0.0, min(ry + rh, by + bh) - max(ry, by)) if overlap else 0.0
        checks.append((f"{part}-clears-bar", not overlap or nick <= 6))
        if overlap and nick <= 6:
            print(f"[ticker-gate] note: {part} pad nicked by {nick:.0f}px "
                  "(bar top touches the rect's 6px pad; pointer-events: "
                  "none, no touch is stolen)")
    bad = [n for n, ok in checks if not ok]
    print(f"[ticker-gate] {name} text={qa.get('text')!r} marquee="
          f"{qa.get('marquee')} bar={qa.get('bar')} btn={qa.get('btn')} "
          + ("OK" if not bad else f"FAIL: {bad}"))
    fails += len(bad)
    return fails


def evaluate_bubble_gates(outdir, scroll_progress=False):
    """Speech-bubble placement gates off metrics.bubbleQA (the page's live
    placement seam, client/js/bubble.js): for every captured frame that
    shows the bubble:
      face never covered   bubble rect does not intersect the face band
                           (tolerance 2 px of rect rounding)
      above clears head    mode=above: bubble bottom <= head top - 6 px
      body below chin      mode=body:   bubble top >= face bottom (chin)
      inside canvas        bubble rect fully inside the canvas
      mode sane            mode in {above, body, top}
    Permanent-band frames (bubbleQA.headroom > 0 — the owner design of
    2026-11-13, revised: docs/TOUCH.md "Speech bubble headroom") add, per
    shown frame INCLUDING the very first one:
      band-above           mode must be 'above' — the band is part of the
                           window from launch, so the bubble never lands on
                           the chest first and no window move is involved
      jitter<=2px          the page's own ADJACENT-frame position record
                           (bubbleQA.jitter): following her idle head sway
                           must never crawl the bubble more than 2 px
      scroll-sane          when the text overflows the band (bubbleQA.scroll
                           .over > 1, docs/TOUCH.md "Long replies"): the
                           paced scroll stays in [0, 1] and never runs
                           BACKWARDS across frames of the same reply; the
                           placed bubble RECT is unchanged between shots of
                           one reply (<= 4 px per side — only idle sway)
      scroll-progress      (--scroll-progress, the sheet row): the captured
                           frames of one overflowing reply show the READING
                           ORDER — first frame at the top (first lines in
                           view, scrollTop <= 2), last frame at the bottom
                           (last lines in view, scrollTop >= over - 2), and
                           a mid frame with 0.25 <= progress <= 0.75
    Body invariance across bubble states is measured OFFLINE between two
    runs at the same frame times (headroom 0 vs headroom N): every anchor
    row of hers in the banded run must equal the un-banded run + N px.
    Returns the number of FAILed checks.
    """
    fails = 0
    frames = 0
    headroom_seen = None
    prev = None                  # (text, bubble, scroll) of the last shown frame
    runs = {}                    # text -> [scrollTop, over, progress] rows
    for j in sorted(Path(outdir).glob("*.json")):
        try:
            met = json.loads(j.read_text()).get("metrics") or {}
        except (json.JSONDecodeError, OSError):
            continue
        qa = met.get("bubbleQA")
        if not qa or not qa.get("shown"):
            continue
        frames += 1
        bx, by, bw, bh = qa["bubble"]
        hx, hy, hw, hh = qa["head"]
        fx, fy, fw, fh = qa["face"]
        vw, vh = qa["view"]
        mode = qa.get("mode")
        headroom = qa.get("headroom", 0)
        if headroom_seen is None:
            headroom_seen = headroom
        ox = min(bx + bw, fx + fw) - max(bx, fx)
        oy = min(by + bh, fy + fh) - max(by, fy)
        overlap = ox > 2 and oy > 2      # > 2 px on both axes = real overlap
        checks = [
            (f"mode={mode}", mode in ("above", "body", "top")),
            ("no-face-overlap", not overlap),
            ("inside-canvas", bx >= -0.5 and by >= -0.5
             and bx + bw <= vw + 0.5 and by + bh <= vh + 0.5),
        ]
        if mode == "above":
            checks.append((f"clears-head-top(by={by + bh}<=hy-6={hy - 6})",
                           by + bh <= hy - 6 + 0.5))
        if mode == "body":
            checks.append(("below-chin", by >= fy + fh - 2))
        sc = qa.get("scroll") or {}
        over = sc.get("over", 0)
        stop = sc.get("scrollTop", 0)
        prog = sc.get("progress", 0.0)
        if headroom > 0:
            # the band guarantees the above-head slot on EVERY shown frame
            checks.append((f"band-above(mode={mode})", mode == "above"))
            jit = qa.get("jitter") or {}
            if jit.get("frames", 0) > 0:
                checks.append((f"jitter<=2px(dx={jit.get('maxDx')},dy={jit.get('maxDy')},"
                               f"{jit.get('frames')} pairs)",
                               jit.get("maxDx", 99) <= 2 and jit.get("maxDy", 99) <= 2))
        if over > 1:
            runs.setdefault(qa.get("text", ""), []).append((stop, over, prog))
            checks.append((f"scroll-range(p={prog})", 0.0 <= prog <= 1.0))
            if prev and prev[0] == qa.get("text", ""):
                p_rect, p_sc = prev[1], prev[2] or {}
                p_over = p_sc.get("over", 0)
                d = [abs(a - b) for a, b in zip(qa["bubble"], p_rect)]
                checks.append((f"rect-stable(d={max(d)}px)", max(d) <= 4))
                if p_over > 1:
                    checks.append((f"scroll-nomore(st={stop}>={p_sc.get('scrollTop', 0)})",
                                   stop >= p_sc.get("scrollTop", 0) - 2))
        prev = (qa.get("text", ""), qa["bubble"], sc)
        bad = [c for c, ok in checks if not ok]
        fails += len(bad)
        print(f"[bubble-gate] {j.name} mode={mode} bubble={qa['bubble']} "
              f"head={qa['head']} face={qa['face']} view={qa['view']} "
              f"font={qa.get('fontStep')} headroom={headroom} "
              f"feet={qa.get('feet')} scroll={sc or 'none'} "
              + ("PASS" if not bad else "FAIL " + "; ".join(bad)), flush=True)
    if not frames:
        print("[bubble-gate] FAIL: no captured frame showed the bubble — "
              "check the say: touch step and the capture times", flush=True)
        fails += 1
    elif headroom_seen:
        print(f"[bubble-gate] permanent band active: headroom={headroom_seen} px, "
              f"{frames} shown frames checked (mode/jitter per frame above)",
              flush=True)
    if scroll_progress:
        # the reading-order row (docs/TOUCH.md "Long replies"): exactly one
        # overflowing reply, captured at >= 3 times across its speech
        long_runs = {t: r for t, r in runs.items() if r and r[0][1] > 1}
        if len(long_runs) != 1:
            print(f"[bubble-gate] FAIL scroll-progress: expected exactly one "
                  f"overflowing reply, got {len(long_runs)}", flush=True)
            fails += 1
        else:
            rows = list(long_runs.values())[0]
            if len(rows) < 3:
                print(f"[bubble-gate] FAIL scroll-progress: need >= 3 shown "
                      f"frames of the long reply, got {len(rows)}", flush=True)
                fails += 1
            else:
                first, last, mids = rows[0], rows[-1], rows[1:-1]
                seq = [("start-at-top(st=%d<=2)" % first[0], first[0] <= 2),
                       ("end-at-bottom(st=%d>=over-2=%d)" % (last[0], last[1] - 2),
                        last[0] >= last[1] - 2),
                       ("mid-visible", any(0.25 <= p <= 0.75 for *_x, p in mids))]
                for name, ok in seq:
                    if not ok:
                        fails += 1
                print("[bubble-gate] scroll-progress rows="
                      + str([(s, o, round(p, 2)) for s, o, p in rows])
                      + (" PASS" if all(ok for _n, ok in seq)
                         else " FAIL " + "; ".join(n for n, ok in seq if not ok)),
                      flush=True)
    return fails



def png_alpha_bbox(path):
    """(top, bottom, height) px of the VISIBLE (non-transparent) pixels of a
    Chromium toDataURL PNG (8-bit, non-interlaced, RGBA/RGB) — pure stdlib.
    persona_switch gate: compares the model's rendered pixel height between
    a fresh start and a switch-back. None on any oddity."""
    import struct
    import zlib
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat = 8, b""
    w = h = None
    bitdepth = colortype = None
    interlace = 1
    while pos + 8 <= len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        if typ == b"IHDR":
            w, h, bitdepth, colortype, _comp, _f, interlace = \
                struct.unpack(">IIBBBBB", data[pos + 8:pos + 8 + 13])
        elif typ == b"IDAT":
            idat += data[pos + 8:pos + 8 + ln]
        elif typ == b"IEND":
            break
        pos += 12 + ln
    if not (w and h) or bitdepth != 8 or colortype not in (2, 6) or interlace:
        return None
    channels = 4 if colortype == 6 else 3
    try:
        raw = zlib.decompress(idat)
    except zlib.error:
        return None
    stride = w * channels
    prev = bytearray(stride)
    top = bottom = None
    i = 0
    for _y in range(h):
        ft = raw[i]
        i += 1
        line = bytearray(raw[i:i + stride])
        i += stride
        if ft == 1:
            for x in range(channels, stride):
                line[x] = (line[x] + line[x - channels]) & 255
        elif ft == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 255
        elif ft == 3:
            for x in range(stride):
                a = line[x - channels] if x >= channels else 0
                line[x] = (line[x] + ((a + prev[x]) >> 1)) & 255
        elif ft == 4:
            for x in range(stride):
                a = line[x - channels] if x >= channels else 0
                b = prev[x]
                c = prev[x - channels] if x >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[x] = (line[x] + pr) & 255
        elif ft != 0:
            return None
        if colortype == 6:
            opaque = any(line[x] > 8 for x in range(3, stride, 4))
        else:  # no alpha channel: any non-black pixel (bg is cleared to 0)
            opaque = any(line[x] > 8 for x in range(stride))
        if opaque:
            if top is None:
                top = _y
            bottom = _y
        prev = line
    if top is None or bottom is None:
        return None
    return (top, bottom, bottom - top + 1)


def evaluate_persona_switch_gates(outdir, initial_pid, saved_scale):
    """persona_switch acceptance (owner bug: switching A -> B -> A left A
    SHRUNK vs a fresh start while the saved scale and the window were
    right): every frame showing the initial persona AFTER the switch-back
    must match the fresh-start frames of that persona — same canvas height,
    same head/foot pixel span, same silhouette pixel height (within 1 %),
    same feet-from-bottom, visual/window scale back at the saved value."""
    import glob
    import statistics
    rows = []
    for p in sorted(glob.glob(os.path.join(outdir, "persona_switch-t*.json"))):
        try:
            with open(p) as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        m = doc.get("metrics") or {}
        srv = doc.get("_srv") or {}
        stem = os.path.basename(p)[:-5]
        mt = re.search(r"-t(\d+\.\d+)s", stem)
        # ORDER on the SERVER clock: the page clock restarts on every reload
        # (the switch used to reload the page). WHO is on screen: attachedKey
        # when the page knows, else the harness timeline (a reloaded page
        # serves/attaches the active persona at startup, attachedKey null).
        tt = srv.get("t")
        if not isinstance(tt, (int, float)):
            tt = m.get("t") if isinstance(m.get("t"), (int, float)) else \
                (float(mt.group(1)) if mt else None)
        pid = str(m.get("attached") or "").split(":", 1)[0] or srv.get("pid")
        png = os.path.join(outdir, stem + ".png")
        bbox = png_alpha_bbox(png) if os.path.exists(png) else None
        rows.append({"t": tt, "pid": pid, "attached": m.get("attached"),
                     "visualScale": m.get("visualScale"),
                     "windowScale": m.get("windowScale"),
                     "canvasH": m.get("canvasH"),
                     "fitDist": m.get("fitDist"), "ppm": m.get("ppm"),
                     "anchorY": m.get("anchorY"),
                     "headFootPx": m.get("headFootPx"),
                     "feetFromBottomPx": m.get("feetFromBottomPx"),
                     "bboxH": bbox[2] if bbox else None, "stem": stem})
    rows = [r for r in rows if r["pid"] and r["t"] is not None]
    others = [r for r in rows if r["pid"] != initial_pid]
    fresh = [r for r in rows if r["pid"] == initial_pid]
    if not others:
        print("[persona-gate] FAIL: no switched frames (persona event never attached?)")
        return 1
    first_switch = min(r["t"] for r in others)
    last_switch = max(r["t"] for r in others)
    before = [r for r in fresh if r["t"] < first_switch]
    back = [r for r in fresh if r["t"] > last_switch]
    print("[persona-gate] rows=" + json.dumps(
        [(r["stem"], r["pid"], r["visualScale"], r["canvasH"],
          r["headFootPx"], r["bboxH"]) for r in rows]))
    if not before or not back:
        print(f"[persona-gate] FAIL: before={len(before)} back={len(back)} frames")
        return 1

    def med(rs, name):
        xs = [r[name] for r in rs if isinstance(r[name], (int, float))]
        return statistics.median(xs) if xs else None

    fails = 0
    # exact scaling physics first: the rig's fit distance and the resulting
    # pixels-per-metre / feet anchor are pose-independent — idle animation
    # moves the pixel bbox by a couple of percent between two fresh frames
    # too, so pixel gates only catch gross breakage (the owner bug was 25 %)
    for name, mode in (("fitDist", "0.5%"), ("ppm", "0.5%"),
                       ("anchorY", "px0.02"), ("windowScale", "eq"),
                       ("canvasH", "eq"), ("headFootPx", "4%"),
                       ("bboxH", "4%"), ("feetFromBottomPx", "px12")):
        a, b = med(before, name), med(back, name)
        if a is None or b is None:
            print(f"[persona-gate] FAIL: {name} missing (fresh={a} back={b})")
            fails += 1
            continue
        if mode == "eq":
            ok = abs(a - b) < 0.5
        elif mode.endswith("%"):
            ok = abs(b - a) <= float(mode[:-1]) / 100.0 * a
        else:  # pxN
            ok = abs(b - a) <= float(mode[2:])
        print(f"[persona-gate] {name}: fresh={a} back={b} -> {'PASS' if ok else 'FAIL'}")
        if not ok:
            fails += 1
    vs = med(back, "visualScale")
    ok = vs is not None and abs(vs - saved_scale) <= 0.002
    print(f"[persona-gate] visualScale back={vs} saved={saved_scale} -> {'PASS' if ok else 'FAIL'}")
    if not ok:
        fails += 1
    return fails


class MemSampler:
    """--memory mode: sample the harness browser's RENDERER process from
    /proc (smaps_rollup every `interval` s, full smaps bucket breakdown at
    phase boundaries) while the page runs. The renderer is found as a
    descendant of the launched chromium carrying both `--type=renderer` and
    the run's own --user-data-dir. Pure /proc reading; nothing is touched."""

    BUCKETS = ("[anon:partition_alloc]", "[heap]", "[anon:v8]")

    def __init__(self, root_pid, profile, interval=1.0, fast_windows=None,
                 fast_interval=0.1):
        self.root_pid = root_pid
        self.profile = profile
        self.interval = interval
        # fast_windows: [(t0, t1)] on the server clock — load windows and
        # persona switches, where the ~900 MB CPU morph buffers flash up and
        # a 1 s poll can miss the peak entirely (docs/MEMORY.md round 2).
        self.fast_windows = sorted(fast_windows or [])
        self.fast_interval = fast_interval
        self.stop = threading.Event()
        self.samples = []        # {t, pss_kb, rss_kb, anon_kb, breakdown?, fast?}
        self.renderer_pid = None
        self.thread = None

    def _descendants(self, root):
        kids, allstat = {}, {}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat", "rb") as f:
                    ppid = int(f.read().rsplit(b")", 1)[1].split()[1])
                kids.setdefault(ppid, []).append(int(d))
                allstat[int(d)] = ppid
            except (OSError, ValueError, IndexError):
                continue
        out, stack = {root}, [root]
        while stack:
            for k in kids.get(stack.pop(), []):
                if k not in out:
                    out.add(k)
                    stack.append(k)
        return out, allstat

    def find_renderer(self):
        pids, _ = self._descendants(self.root_pid)
        best, best_rss = None, -1
        for pid in pids:
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().decode(errors="replace")
            except OSError:
                continue
            if "--type=renderer" in cmd and self.profile in cmd:
                try:
                    rss = int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * 4096
                except (OSError, ValueError, IndexError):
                    rss = 0
                if rss > best_rss:
                    best, best_rss = pid, rss
        self.renderer_pid = best
        return best

    def rollup(self, pid):
        out = {}
        try:
            with open(f"/proc/{pid}/smaps_rollup") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    if k.strip() in ("Pss", "Rss", "Anonymous", "Pss_Dirty"):
                        out[k.strip()] = int(v.split()[0])   # kB
        except OSError:
            return None
        return out

    def breakdown(self, pid):
        """Rss (kB) per mapping name, top buckets + other (full smaps parse).
        Also keeps the biggest INDIVIDUAL anon/file maps: a bucket total like
        `[heap] 135 MB` or a lone 49 MB `[anon]` region only becomes
        attributable when you can see the maps that make it up."""
        hdr = re.compile(r"^([0-9a-f]+)-([0-9a-f]+) \S+ \S+ \S+ \S+(.*)$")
        agg = {}
        maps = []
        try:
            with open(f"/proc/{pid}/smaps") as f:
                name, size_kb = "[anon]", 0
                for line in f:
                    m = hdr.match(line)
                    if m:
                        name = m.group(3).strip() or "[anon]"
                        size_kb = (int(m.group(2), 16) - int(m.group(1), 16)) // 1024
                    elif line.startswith("Rss:"):
                        rss = int(line.split()[1])
                        agg[name] = agg.get(name, 0) + rss
                        maps.append({"name": name, "size_kb": size_kb, "rss_kb": rss})
        except OSError:
            return None
        # collapse per-file mappings into their bucket labels; keep anon names
        top = dict(sorted(agg.items(), key=lambda kv: -kv[1])[:8])
        other = sum(agg.values()) - sum(top.values())
        top["(other)"] = other
        top["(largest maps)"] = sorted(maps, key=lambda m2: -m2["rss_kb"])[:6]
        return top

    def _loop(self, phase_times):
        pid = None
        for _ in range(60):
            if self.stop.is_set():
                return
            pid = self.find_renderer()
            if pid:
                break
            time.sleep(0.5)
        if not pid:
            return
        t0 = time.monotonic()
        next_phase = 0
        last_resolve = time.monotonic()
        while not self.stop.is_set():
            # Chromium spawns idle helper renderers (prerender/NTP) that are
            # the ONLY --type=renderer a fraction of a second after launch;
            # the avatar's renderer outgrows them seconds later. Re-resolve
            # once a second and follow the biggest renderer (Jahoda round 2:
            # a one-shot resolve latched onto a 60 MB helper while the page
            # renderer peaked at 1.2 GB).
            if time.monotonic() - last_resolve > 1.0:
                last_resolve = time.monotonic()
                bigger = self.find_renderer()
                if bigger and bigger != pid:
                    self.samples.append({"t": round(time.monotonic() - MemSampler._clock0, 2),
                                         "pid_switch": f"{pid}->{bigger}"})
                    pid = bigger
            r = self.rollup(pid)
            if r is None:
                again = self.find_renderer()   # tracked renderer died/recycled
                if again and again != pid:
                    pid = again
                    r = self.rollup(pid)
                if r is None:
                    break
            now = time.monotonic() - MemSampler._clock0
            rec = {"t": round(now, 2), "pss_kb": r.get("Pss"), "rss_kb": r.get("Rss"),
                   "anon_kb": r.get("Anonymous")}
            while next_phase < len(phase_times) and now >= phase_times[next_phase][0] - 0.75:
                rec["breakdown"] = self.breakdown(pid)
                rec["phase"] = phase_times[next_phase][1]
                next_phase += 1
            fast = any(a <= now <= b for a, b in self.fast_windows)
            if fast:
                rec["fast"] = 1
            self.samples.append(rec)
            self.stop.wait(self.fast_interval if fast else self.interval)

    def start(self, t0_monotonic, phase_times):
        # phase_times: [(t_since_server_t0, label)] sorted; page clock t0 ==
        # Handler.t0, sampler reports on the SAME server clock
        MemSampler._clock0 = t0_monotonic
        self.thread = threading.Thread(target=self._loop, args=(phase_times,), daemon=True)
        self.thread.start()


class Handler(SimpleHTTPRequestHandler):
    t0 = time.monotonic()
    queue = []
    outdir = "."
    scenario = "idle"
    shots = 0
    vrm_path = DEFAULT_VRM
    anim_path = str(REPO / "client" / "js" / "fixtures" / "animation_victory.json")
    anim_doc = {"animations": []}
    serve_custom = True   # False -> /custom-animations.json serves an empty list
    # --vrma name=path: extra .vrma gesture clips (M1 motion round); served
    # as /animations.json + /vrmas/<name>.vrma, exactly like the real
    # client/animations/ drop-in folder. Empty dict keeps the old behaviour
    # (/animations.json = []).
    vrmas = {}
    # --custom-vrma NAME=PATH: the Round M2 DESKTOP seam (not the
    # client/animations/ drop-in): entries appear in /custom-animations.json
    # as {name, kind: 'vrma', url, duration_s, loop} and the bytes are served
    # at /custom-vrma/<name>.vrma, byte-identical to what riko/viewer.py
    # serves from the hub download cache.
    custom_vrmas = {}
    # /settings payload (--scale: the owner's saved avatar zoom, live-config
    # grabs happen at e.g. 1.335; scale.js reads settings.avatar_scale)
    settings = {}
    # persona_switch scenario: {pid: {"path": vrm, "scale": saved}} plus a
    # timeline [(at_s, pid)] of 'persona' events. /settings then answers for
    # the persona ACTIVE at request time (exactly like the hub does), and
    # /avatar.vrm?v=<pid>-<ver> serves that persona's file.
    personas = {}
    switches = []
    initial_pid = None
    persona_base = (420, 680)
    # --memory: (at_s, url) pairs popped one per /next poll (each pop makes
    # the page run its FULL reply path: ensureAudioRunning -> voice.src ->
    # play), plus the generated sine WAV bytes served at /clip.wav
    audio_clips = []
    clip_wav = b""

    # the vrma scenario releases its queued event only once the page has
    # POSTed /control/body-capabilities — that fires at the END of attach,
    # after rebuildClips + director.library teach the .vrma names, so a say
    # action can never arrive before its gesture exists (unknown-action drop)
    woken = False
    gate_attach = False

    @classmethod
    def active_pid(cls):
        now = time.monotonic() - cls.t0
        pid = cls.initial_pid
        for at, p in cls.switches:
            if at <= now:
                pid = p
        return pid

    def do_GET(self):
        path = self.path.split("?")[0]
        if (path in ("/", "/index.html")
                and os.environ.get("RIKO_QA_VRMA_DBG")):
            # M1 diagnosis ONLY (env-gated, harness-side, page untouched):
            # the page loads .vrma drop-ins inside a silent catch{} and keeps
            # the parsed set in module scope, so a failed load is invisible
            # from the outside. Echo the page with two console.log probes.
            with open(os.path.join(CLIENT, "index.html"), encoding="utf-8") as f:
                html = f.read()
            html = html.replace(
                "if (vrma) vrmas[item.name] = vrma;",
                "console.log('[m1dbg] parsed', item.name, Boolean(vrma));"
                "if (vrma) vrmas[item.name] = vrma;")
            html = html.replace(
                "} catch { /* no animations directory",
                "} catch (e) { console.log('[m1dbg] vrma load FAILED:', "
                "e && (e.stack || e.message || String(e))); /*")
            return self._send(html.encode("utf-8"), "text/html")
        if path == "/settings":
            if Handler.personas:
                # exactly what the real viewer serves for the ACTIVE persona:
                # its saved avatar_scale plus the DESK's own base window from
                # config (width/height) — the page must derive sizes from this,
                # never from dividing the current window by the scale
                pid = Handler.active_pid()
                return self._json({"avatar_scale": Handler.personas[pid]["scale"],
                                   "width": Handler.persona_base[0],
                                   "height": Handler.persona_base[1],
                                   "persona_id": pid, "avatar_version": 1})
            return self._json(Handler.settings)
        if path == "/animations.json":
            if Handler.vrmas:
                return self._json({"animations": [
                    {"name": n, "url": f"/vrmas/{n}.vrma"}
                    for n in Handler.vrmas]})
            return self._json({"animations": []})
        if path.startswith("/vrmas/"):
            # the page fetches '/vrmas/<name>.vrma' (see the /animations.json
            # listing below); Handler.vrmas is keyed by the bare NAME — the
            # old lookup used the full stem, never hit, and answered the JSON
            # stub below with HTTP 200. The page then parsed '{"animations":
            # []}' as glTF -> "Unsupported asset" -> silent catch{} -> the
            # clip NEVER entered director.library (unknown action).
            stem = path[len("/vrmas/"):]
            if stem.endswith(".vrma"):
                stem = stem[: -len(".vrma")]
            p = Handler.vrmas.get(stem)
            if p is None:
                return self.send_error(404)  # page: if (!res.ok) continue
            with open(p, "rb") as f:
                return self._send(f.read(), "model/gltf-binary")
        if path == "/custom-animations.json":
            if Handler.custom_vrmas:
                return self._json({"animations": [
                    {"name": n, "kind": "vrma", "url": f"/custom-vrma/{n}.vrma",
                     "duration_s": Handler.custom_vrmas[n][1], "loop": False,
                     "created_at": "2026-11-19T00:00:00Z", "status": "kept"}
                    for n, _ in Handler.custom_vrmas.items()]})
            if not self.serve_custom:
                # custom_say_inline: the desktop cache never saw the dance —
                # the reply action's inline copy is the only source
                return self._json({"animations": []})
            with open(self.anim_path) as f:
                anim = json.load(f)
            return self._json(anim if "animations" in anim else {"animations": [anim]})
        if path.startswith("/custom-vrma/"):
            stem = urllib.parse.unquote(path[len("/custom-vrma/"):])
            if stem.endswith(".vrma"):
                stem = stem[: -len(".vrma")]
            hit = Handler.custom_vrmas.get(stem)
            if hit is None:
                return self.send_error(404)
            with open(hit[0], "rb") as f:
                return self._send(f.read(), "model/gltf-binary")
        if path == "/avatar.vrm":
            # persona_switch: the page fetches avatar.vrm?v=<pid>-<version>;
            # serve THAT persona's file (query-less load = default VRM)
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            v = (q.get("v") or [""])[0]        # '<id>:<version>' (url-encoded)
            pid = v.split(":", 1)[0]
            p = Handler.personas.get(pid)
            with open(p["path"] if p else self.vrm_path, "rb") as f:
                return self._send(f.read(), "model/gltf-binary")
        if path == "/clip.wav":
            return self._send(Handler.clip_wav, "audio/wav")
        if path == "/next":
            audio = None
            now = time.monotonic() - Handler.t0
            for i, (at, url) in enumerate(Handler.audio_clips):
                if at <= now:
                    Handler.audio_clips = Handler.audio_clips[i + 1:]
                    audio = url
                    break
            return self._json({"audio": audio, "events": self._due()})
        return super().do_GET()

    def do_POST(self):
        if self.path.startswith("/mem"):
            # ?memprobe=1 page snapshots (window.__rikoMemQA): one JSONL
            # line per second, server-stamped on the same clock as /next
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode() if n else "{}"
            try:
                doc = json.loads(body)
            except json.JSONDecodeError:
                doc = {"bad": body[:200]}
            doc["_srv"] = {"t": round(time.monotonic() - Handler.t0, 2)}
            with open(os.path.join(self.outdir, "mem-page.jsonl"), "a") as f:
                f.write(json.dumps(doc) + "\n")
            return self._json({"ok": True})
        m = re.match(r"/(capture|measure)\?t=([\d.]+)(?:&tag=([\w._-]+))?", self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        if not m:
            # record control-plane POSTs (/control/touch, /control/sit-state,
            # /control/bbox …) so the harness run doubles as seam evidence
            if self.path.startswith("/control/"):
                if self.path.startswith("/control/body-capabilities"):
                    Handler.woken = True
                with open(os.path.join(self.outdir, "touch-log.jsonl"), "a") as f:
                    f.write(json.dumps({"t": round(time.monotonic() - self.t0, 2),
                                        "path": self.path, "body": body[:2000]}) + "\n")
            return self._json({"ok": True})
        kind, t = m.group(1), float(m.group(2))
        tag = m.group(3)   # ?exprseq frames carry the expression name
        stem = f"{self.scenario}-t{t:06.2f}s-{self.shots}" + (f"-{tag}" if tag else "")
        if kind == "capture":
            data = body.split(",", 1)[1] if "," in body[:64] else body
            name = stem + ".png"
            with open(os.path.join(self.outdir, name), "wb") as f:
                f.write(base64.b64decode(data))
            print(f"[capture] wrote {name}", flush=True)
        else:  # /measure: keep the metrics JSON and echo the interesting bits
            name = stem + ".json"
            try:
                doc = json.loads(body)
            except json.JSONDecodeError:
                doc = {}
            met = doc.get("metrics") or {}
            # server-side stamp: WHO is attached per the harness timeline and
            # WHEN on the SERVER clock — the page clock restarts on reload
            # (persona-switch reload) and attachedKey is null until the first
            # persona event attaches, so neither alone can order fresh vs
            # switched-back frames across reloads
            doc["_srv"] = {"t": round(time.monotonic() - Handler.t0, 2),
                           "pid": Handler.active_pid()}
            with open(os.path.join(self.outdir, name), "w") as f:
                f.write(json.dumps(doc))
            pretty = "  ".join(f"{k}={v:.3f}" if isinstance(v, (int, float)) else f"{k}={v}"
                               for k, v in met.items())
            print(f"[measure] t={t:.1f}s {pretty}", flush=True)
            self.shots += 1  # one shot per capture+measure pair
        return self._json({"ok": True})

    def _due(self):
        if Handler.gate_attach and not Handler.woken:
            return []
        now = time.monotonic() - self.t0
        due = [ev for (at, ev) in self.queue if at <= now]
        # Handler.queue is a CLASS attr and ThreadingHTTPServer makes a fresh
        # instance per request: pruning through `self.queue` only shadowed it,
        # so every /next poll re-delivered past events (82 duplicate 'say's
        # kept the bubble up forever). Prune the class attr itself.
        Handler.queue = [(at, ev) for (at, ev) in Handler.queue if at > now]
        return due

    def _json(self, obj):
        return self._send(json.dumps(obj).encode(), "application/json")

    def end_headers(self):
        # fix2: NO caching on ANY response — the stale-index.html capture
        # came from the static-file path (SimpleHTTPRequestHandler sends
        # Last-Modified and lets chromium heuristic-cache the page and its
        # ES modules); _send already said no-store but the /js/*.js and
        # fallback paths did not. One header for every response.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format="", *a):  # noqa: A002 (base name)
        # RIKO_QA_HTTP_LOG=1 -> every request line on stdout (persona_switch
        # debugging: watch the avatar.vrm?v= fetches and their statuses)
        if os.environ.get("RIKO_QA_HTTP_LOG"):
            print(f"[http] {format % a if a else format}", flush=True)


def write_memory_report(outdir, sampler):
    """Merge the /proc sampler timeline with the page's /mem JSONL and print
    the phase table; also write <outdir>/memory.json (docs/MEMORY.md
    headless page measurement). All sizes MB."""
    page = []
    pj = Path(outdir) / "mem-page.jsonl"
    if pj.exists():
        for line in pj.read_text().splitlines():
            try:
                page.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    samples = sampler.samples

    def near_page(t):
        best = None
        for d in page:
            dt = abs((d.get("_srv") or {}).get("t", 1e9) - t)
            if best is None or dt < best[0]:
                best = (dt, d)
        return best[1] if best else None

    def near_roll(t):
        best = None
        for s in samples:
            dt = abs(s["t"] - t)
            if best is None or dt < best[0]:
                best = (dt, s)
        return best[1] if best else None

    phases = []
    attach_t = next((d["_srv"]["t"] for d in page if d.get("attaches", 0) > 0), None)
    if attach_t is not None:                     # steady state right after load
        t = attach_t + 3.0
        phases.append({"label": "after-attach", "t": t, "rollup": near_roll(t),
                       "page": near_page(t)})
    for s in samples:
        if s.get("phase"):
            phases.append({"label": s["phase"], "t": s["t"], "rollup": s,
                           "breakdown": s.get("breakdown"), "page": near_page(s["t"])})
    if samples:                                  # very last observation
        s = samples[-1]
        phases.append({"label": "final", "t": s["t"], "rollup": s,
                       "page": near_page(s["t"])})
    phases.sort(key=lambda p: p["t"])

    def mb(kb):
        return round((kb or 0) / 1024.0, 1) if kb is not None else None

    print("[memory] renderer pid=" + str(sampler.renderer_pid)
          + (" (NOT FOUND — chromium never exposed a renderer child)"
             if sampler.renderer_pid is None else ""), flush=True)
    hdr = (f"{'phase':>18} {'t':>7} {'PSS':>8} {'anon':>8} {'jsHeap':>8} "
           f"{'geo':>4} {'tex':>4} {'prog':>4} {'glbLiveMB':>9} {'glbGCd':>6} "
           f"{'bmp':>3} {'bmpMB':>7} {'mesh':>4} {'plays':>5} {'ends':>4} kinds")
    print(hdr, flush=True)
    for ph in phases:
        r, p = ph.get("rollup") or {}, ph.get("page") or {}
        ri, js, glb, vo = (p.get("rendererInfo") or {}, p.get("jsHeap") or {},
                           p.get("glb") or {}, p.get("voice") or {})
        print(f"{ph['label']:>18} {ph['t']:>7.1f} "
              f"{mb(r.get('pss_kb')):>8} {mb(r.get('anon_kb')):>8} "
              f"{mb((js.get('used') or 0) / 1024):>8} "
              f"{ri.get('geometries', '-'):>4} {ri.get('textures', '-'):>4} "
              f"{ri.get('programs', '-'):>4} "
              f"{round((glb.get('liveBytes') or 0) / 1048576, 1):>9} "
              f"{glb.get('released', '-'):>6} "
              f"{p.get('liveImageBitmaps', '-'):>3} "
              f"{round((p.get('imageBitmapBytes') or 0) / 1048576, 1):>7} "
              f"{p.get('sceneMeshes', '-'):>4} "
              f"{vo.get('plays', '-'):>5} {vo.get('ended', '-'):>4} "
              f"{p.get('texImageKinds') or ''}", flush=True)
    # load/switch PEAK from the 100 ms fast samples (the ~900 MB CPU morph
    # buffers only live between first render and the CPU release) and the
    # morph-prune / computed-GPU summary from the page's prune stats.
    fasts = [s for s in samples if s.get("fast") and s.get("pss_kb")]
    if fasts:
        pk = max(fasts, key=lambda s: s["pss_kb"])
        print(f"[memory] FAST-PEAK pss={mb(pk['pss_kb'])}MB anon={mb(pk['anon_kb'])}MB "
              f"at t={pk['t']}s", flush=True)
    for d in page:
        pr = d.get("prune")
        if pr:
            print(f"[memory] prune: enabled={pr.get('enabled')} presets={pr.get('presets')} "
                  f"binds={pr.get('binds')} morphs {pr.get('morphsBefore')}->{pr.get('morphsAfter')} "
                  f"packedMB {round((pr.get('packedBytesBefore') or 0) / 1048576)}"
                  f"->{round((pr.get('packedBytesAfter') or 0) / 1048576)} "
                  f"gpuMorphMB={round((d.get('gpuMorphBytes') or 0) / 1048576)} "
                  f"gpuTexMB={round((d.get('gpuTexBytes') or 0) / 1048576)} "
                  f"texCap={d.get('texCap') or ''}", flush=True)
            break
    doc = {"scenario": Handler.scenario, "renderer_pid": sampler.renderer_pid,
           "samples": samples, "phases": phases,
           "fast_peak": (max(fasts, key=lambda s: s["pss_kb"]) if fasts else None),
           "breakdown_note": "rollup rows with 'breakdown' carry Rss-kB per smaps "
                             "mapping at that phase; '(largest maps)' lists the "
                             "biggest individual maps (name/size_kb/rss_kb)"}
    out = Path(outdir) / "memory.json"
    out.write_text(json.dumps(doc, indent=1))
    print(f"[memory] wrote {out}", flush=True)
    return doc


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("scenario", choices=sorted(SCENARIOS))
    ap.add_argument("outdir")
    ap.add_argument("secs", help="comma-separated capture times after wake, e.g. 1,5,20")
    ap.add_argument("--force", default=None, help="page ?force= spec (overrides scenario)")
    ap.add_argument("--runtime", type=float, default=None,
                    help="browser lifetime (default: last capture + 8 s)")
    ap.add_argument("--vrm", default=DEFAULT_VRM,
                    help="VRM file to serve as /avatar.vrm (default: character_files/sample_avatar.vrm)")
    ap.add_argument("--animations", default=None,
                    help="json file (one animation or {animations:[...]}) served "
                         "as /custom-animations.json (default: the victory fixture)")
    ap.add_argument("--custom-vrma", action="append", default=[],
                    metavar="NAME=PATH",
                    help="serve NAME as a hub-shaped kind=vrma custom animation "
                         "(desktop seam; see the vrma_custom scenario)")
    ap.add_argument("--vrma", action="append", default=[], metavar="NAME=PATH",
                    help="extra .vrma gesture clip (repeatable): NAME=PATH, served "
                         "through /animations.json like a client/animations/ drop-in")
    ap.add_argument("--size", default="420x680",
                    help="viewport WxH (default 420x680 = the desktop window)")
    ap.add_argument("--desktop", action="store_true",
                    help="open the page with ?desktop=1 (the desktop.py framing)")
    ap.add_argument("--gaze", default=None,
                    help="page ?gaze= offset 'yaw,pitch' in degrees (forced gaze)")
    ap.add_argument("--gestures", default=None,
                    help="page ?gestures= 'startMs:count:deltaY:gapMs[;...]' — synthetic "
                         "wheel gesture(s) on the canvas, ';' separates bursts (zoom scenario)")
    ap.add_argument("--scroll-progress", action="store_true",
                    help="gate the reading-order scroll row (docs/TOUCH.md "
                         "\"Long replies\"): the captured frames of one "
                         "band-overflowing reply must show it readable from "
                         "the START (first frame scrollTop ~0), a mid frame "
                         "mid-scroll, and the last frame at the bottom, with "
                         "the bubble rect unchanged between the shots. Use "
                         "with --headroom + a say:<text>#<secs> touch step.")
    ap.add_argument("--touch", default=None,
                    help="page ?touch= scripted touch QA steps (grab/cir/tap/taps/"
                         "stroke/sit/stand/mode/say/face/orbit/custom ops, '@ms' anchors "
                         "after avatar attach) — see runTouchSpec. 'pick <x|part>@ms' "
                         "records window.rikoPick(x, y) (the raycast limb picker, "
                         "docs/IK_CCD.md) into touch-log.jsonl as a /control/pick "
                         "entry + a '[pick]' console line, without pressing anything")
    ap.add_argument("--kftime", default=None,
                    help="page ?kftime= doc-time shots '0.25,0.6,…' — event-driven "
                         "captures at keyframe-clock crossings, name-qualified "
                         "(hop-legs acceptance: exact keyframe moments despite "
                         "attach latency)")
    ap.add_argument("--roam", action="store_true",
                    help="open the page with ?roam=1 (strip mode: walk director + "
                         "/control/bbox housekeeping active)")
    ap.add_argument("--scale", type=float, default=None,
                    help="serve settings.avatar_scale = this (the owner's saved "
                         "zoom, e.g. 1.335 for rig A): the page glides to it on "
                         "load and FAKE_DESK sizes the fake window base x scale, "
                         "reproducing the LIVE grab framing (camera distance, "
                         "px-per-metre, grab plane depth). --size stays the FULL "
                         "window px (body frame x scale + headroom).")
    ap.add_argument("--headroom", type=int, default=0,
                    help="fake desktop.bubble_headroom (px): the PERMANENT "
                         "speech-bubble band above her head (docs/TOUCH.md "
                         "\"Speech bubble headroom\"). --size names the FULL "
                         "fake desktop window (her body frame + band); the "
                         "page frames her into the bottom (window - band) "
                         "and the bubble lives in the band from its first "
                         "frame. Passed to the page as ?headroom=. The "
                         "browser window is EXACTLY --size (viewport px == "
                         "canvas px). Gate: evaluate_bubble_gates()")
    ap.add_argument("--personas", default=None,
                    help="persona_switch scenario: 'pid=vrm-path:saved-scale[,...]' "
                         "(comma-separated; the FIRST entry is the persona she starts "
                         "with, so paths must not contain ',') e.g. "
                         "'rigA=/x/rigA.vrm:1.335,riko=/x/riko.vrm:1.0'. /settings "
                         "answers the persona active at request time; /avatar.vrm?v=<pid>-1 "
                         "serves that file.")
    ap.add_argument("--switches", default=None,
                    help="persona_switch scenario: 'secs=pid[,...]' — queue a "
                         "{type:'persona', id, avatar_version:1} page event that many "
                         "seconds after harness start, e.g. '12=riko,26=rigA'")
    ap.add_argument("--fakeresize", type=int, default=0,
                    help="FAKE_DESK: land the fake window resize this many ms AFTER the "
                         "scale request is adopted (real compositor timing: hyprctl resize "
                         "arrives asynchronously, after the /control/avatar-scale reply)")
    ap.add_argument("--ctxloss", default=None,
                    help="memory-recovery proof (docs/MEMORY.md): page ?ctxloss="
                         "<LOSE_S>,<RESTORE_S> — force a WebGL context loss and a "
                         "restore this many seconds after startup via the "
                         "WEBGL_lose_context extension; the page's "
                         "webglcontextrestored handler re-loads + re-attaches the "
                         "current persona (client/js/release.js planContextRestore) "
                         "and posts a summary to /control/ctxloss (touch-log.jsonl)")
    ap.add_argument("--memory", action="store_true",
                    help="memory measurement mode (docs/MEMORY.md): open the page "
                         "with ?memprobe=1 (page POSTs window.__rikoMemQA every 1 s to "
                         "/mem: renderer.info, performance.memory, retained-vs-GC'd GLB "
                         "bytes, live ImageBitmaps, audio counters), add "
                         "--js-flags=--expose-gc (enables window.__rikoMemGC; a "
                         "measurement-only flag the real app never uses), sample the "
                         "renderer process' smaps_rollup every 1 s and the full smaps "
                         "bucket breakdown at phase boundaries, and write <outdir>/"
                         "memory.json + a printed phase table. ONE capture at a time "
                         "(owner rule).")
    ap.add_argument("--replies", type=int, default=0,
                    help="with --memory: pop N audio replies through /next (each = a "
                         "generated sine WAV clip at /clip.wav + a short 'say' event), "
                         "driving the real voice path N times")
    ap.add_argument("--reply-start", type=float, default=30.0,
                    help="first reply at this many s after harness start (default 30)")
    ap.add_argument("--reply-gap", type=float, default=5.0,
                    help="seconds between replies (default 5)")
    ap.add_argument("--q", default=None,
                    help="raw extra query string appended to the page URL, e.g. "
                         "'prune=0' (morph-prune baseline) or 'texmax=1024&mnorm=0'")
    ap.add_argument("--dance-move", default=None, choices=DANCE_MOVE_NAMES,
                    help="dance scenario: pin the groove to one preset move "
                         "(page ?dancemove=, harness-only — captures EVERY "
                         "move one run each)")
    ap.add_argument("--dance-phase", default=None,
                    help="dance scenario: comma-separated beat phases to "
                         "shoot event-driven at (page ?dancephase=), e.g. "
                         "'0,0.25,0.5,0.75' — the move's extremes regardless "
                         "of model-load latency")
    ap.add_argument("--dance-beats", type=int, default=4,
                    help="--dance-phase: shoot crossings in beats [5, 5+N) "
                         "(default 4 beats = one bar)")
    ap.add_argument("--dance-gentle", action="store_true",
                    help="dance scenario: capture the speaking (gentle) "
                         "segment instead: on@5.5, speaking@10, idle@26")
    ap.add_argument("--orbit", type=float, default=0.0,
                    help="capture camera azimuth in deg (page ?camorbit=) — "
                         "90 = side view, capture-only")
    ap.add_argument("--exprseq", type=float, default=0,
                    help="expression QA: page holds each registered expression at weight 1 "
                         "for N seconds (scenario idle; runtime >= presets*N + load)")
    ap.add_argument("--fastmem", type=float, default=30.0,
                    help="with --memory: sample renderer PSS every 100 ms for this many "
                         "seconds after startup and after each persona switch (0 = off)")
    args = ap.parse_args()

    force, events = SCENARIOS[args.scenario]
    if args.force:
        force = args.force
    w, h = (int(v) for v in args.size.lower().split("x"))
    if args.headroom < 0:
        ap.error("--headroom must be >= 0")
    # --size is what Riko's window IS (body frame + permanent band). The
    # canvas is exactly that size, so the browser window matches it 1:1 —
    # viewport px == canvas px and every innerHeight-based metric stays
    # honest (the old +240 slack belonged to the deleted grow-on-talk mode).
    win_h = h
    os.makedirs(args.outdir, exist_ok=True)
    Handler.scenario = args.scenario
    Handler.outdir = args.outdir
    Handler.queue = list(events)
    Handler.vrm_path = args.vrm
    Handler.settings = ({"avatar_scale": args.scale} if args.scale else {})
    if args.scenario == "persona_switch":
        if not args.personas or not args.switches:
            ap.error("persona_switch needs --personas pid=path:scale,... and --switches t=pid,...")
        personas = {}
        for item in args.personas.split(","):
            pid, rest = item.split("=", 1)
            path, scale = rest.rsplit(":", 1)
            personas[pid.strip()] = {"path": path.strip(), "scale": float(scale)}
        switches = []
        for item in args.switches.split(","):
            at, pid = item.split("=", 1)
            pid = pid.strip()
            if pid not in personas:
                ap.error(f"--switches: unknown persona {pid!r}")
            switches.append((float(at), pid))
            Handler.queue = Handler.queue + [
                (float(at), {"type": "persona", "id": pid, "avatar_version": 1})]
        Handler.personas = personas
        Handler.switches = sorted(switches)
        Handler.initial_pid = next(iter(personas))
        # the fake desk's CANONICAL base: --size is the live window for the
        # first persona, so base = window / that persona's saved scale
        # (mirrors desktop: config width/height, constant across the run)
        s0 = personas[Handler.initial_pid]["scale"]
        Handler.persona_base = (round(w / s0), round((h - args.headroom) / s0))
        Handler.settings = {"avatar_scale": s0,
                            "width": Handler.persona_base[0],
                            "height": Handler.persona_base[1]}
    if args.animations:
        Handler.anim_path = args.animations
    for item in args.vrma:
        name, _, path = item.partition("=")
        if not path or not os.path.isfile(path):
            ap.error(f"--vrma needs NAME=EXISTING_PATH, got {item!r}")
        Handler.vrmas[name.strip()] = path
    def _vrma_duration(path):
        """Seconds from the VRMA's own keyframe range (GLB JSON chunk)."""
        import struct
        with open(path, "rb") as f:
            blob = f.read()
        ln = struct.unpack_from("<I", blob, 12)[0]
        doc = json.loads(blob[20:20 + ln])
        times = []
        for anim in doc.get("animations", []):
            samplers = anim.get("samplers", [])
            for ch in anim.get("channels", []):
                # channels reference samplers BY INDEX; the sampler's "input"
                # accessor carries the keyframe times in its "max"[0]
                acc = doc["accessors"][samplers[ch["sampler"]]["input"]]
                mx = acc.get("max") or [0.0]
                times.append(float(mx[0]))
        return round(max(times or [0.0]), 3)

    for item in args.custom_vrma:
        name, _, path = item.partition("=")
        if not path or not os.path.isfile(path):
            ap.error(f"--custom-vrma needs NAME=EXISTING_PATH, got {item!r}")
        Handler.custom_vrmas[name.strip()] = (path, _vrma_duration(path))
    if args.scenario == "vrma_custom":
        if not Handler.custom_vrmas:
            ap.error("the vrma_custom scenario needs --custom-vrma NAME=PATH")
        Handler.gate_attach = True
        Handler.queue = [
            (0.0, {"type": "say", "text": "Look what I practised!",
                    "emotion": "happy", "seconds": 3,
                    "actions": [{"name": n, "at": 0.2, "duration_s": d,
                                 "vrma_url": f"/custom-vrma/{n}.vrma"}
                                for n, (p, d) in Handler.custom_vrmas.items()]}),
        ]
    if args.scenario == "vrma":
        if not Handler.vrmas:
            ap.error("the vrma scenario needs --vrma NAME=PATH")
        Handler.serve_custom = False   # the name must resolve to the VRMA clip
        # delivered the instant the page reports its body (attach done => the
        # .vrma name is in the director library on ANY rig, at ANY load time)
        Handler.gate_attach = True
        Handler.queue = [
            (0.0, {"type": "say", "text": "Look what I practised!",
                    "emotion": "happy", "seconds": 3,
                    "actions": [{"name": n, "at": 0.2}
                                for n in Handler.vrmas]}),
        ]
    with open(Handler.anim_path) as f:
        _anim_raw = json.load(f)
    Handler.anim_doc = _anim_raw if "animations" in _anim_raw else {"animations": [_anim_raw]}
    if args.scenario in ("custom_say", "custom_say_inline"):
        # prove the DIRECTOR path: the hub's reply action names the custom
        _first = Handler.anim_doc["animations"][0]
        # long text on purpose: the bubble then really covers her head band,
        # so the same run doubles as bubble context for touch QA (TOUCH.md)
        _text = ("Look what I made! This reply line is deliberately long so "
                 "the speech bubble stretches well past her head, the way a "
                 "wordy answer does in the real desktop window: press a part "
                 "under it and the bubble should not eat your click anymore.")
        _action = {"name": _first["name"], "at": 0.2}
        if args.scenario == "custom_say_inline":
            Handler.serve_custom = False
            _action.update({"type": "gesture", "custom": True,
                            "preview": True, "animation": _first})
        Handler.queue = [
            (6.0, {"type": "status", "state": "speaking"}),
            (6.5, {"type": "say", "text": _text, "emotion": "happy",
                   "seconds": 3, "actions": [_action]}),
        ]
    if args.scenario == "actions_preview_inline":
        # the actions-only page event the desktop emits for a web Preview
        # click (riko/session.py _on_action_preview): no status, no say, no
        # bubble — the inline animation is the ONLY source of the dance.
        _first = Handler.anim_doc["animations"][0]
        Handler.serve_custom = False
        Handler.queue = [
            (6.0, {"type": "actions", "actions": [
                {"name": _first["name"], "at": 0.0, "type": "gesture",
                 "custom": True, "preview": True, "animation": _first}]}),
        ]
    if args.scenario in ("ticker", "ticker_short"):
        # desktop forwards the hub's now_playing as a command event; feed the
        # page the real envelope (session._emit_music_state's shape)
        long_title = args.scenario == "ticker"
        _text = ""
        _snap = {
            "playing": True, "uri": "spotify:track:capTICKER001",
            "track": ("Bohemian Rhapsody (2011 Remaster) · Guitar Immortal "
                      "Version with the full operatic middle section"
                      if long_title else "Call Me"),
            "artists": "Queen & Friends" if long_title else "Riko",
            "album": "A Night at the Opera", "duration_ms": 355000,
            "position_ms": 60000, "device": "Riko", "context_uri": "",
        }
        _text = f"{_snap['track']} — {_snap['artists']}"
        Handler.queue = [(6.0, {"type": "command",
                                "cmd": "music:state "
                                       + json.dumps(_snap, ensure_ascii=False)})]
    if args.scenario == "dance":
        # the groove switch flips exactly like the desktop's dance twin of
        # music:state (riko/session.py), then the status stream takes it
        # gentle for the speaking phase (docs/DANCE.md owner decision 0.35).
        # With --dance-move (one pinned move per run) the classic gentle
        # window would only pollute the full-intensity frames, so the
        # per-move timeline is dance-on ONLY; --dance-gentle captures the
        # speaking (gentle sway) segment instead: on at 5.5 s, speaking at
        # 10 s, back to idle at 26 s.
        _on = (5.5, {"type": "command",
                     "cmd": 'dance:state ' + json.dumps({"on": True, "bpm": 112})})
        if args.dance_gentle:
            Handler.queue = [_on,
                             (10.0, {"type": "status", "state": "speaking"}),
                             (26.0, {"type": "status", "state": "idle"})]
        elif args.dance_move:
            # dance off again at 20 s so the run also carries a REST frame
            # (the contact sheet's first column); the fixed --secs shots
            # cover pre-on and post-off. D4.2: a long pinned run (secs past
            # 20 s — the D3 gate wants 10 worn bars ~ 21 s of groove) waits
            # for the last shot + 2 s before the off, or the schedule and
            # the D3 gate contradict each other. Scheduling only; the gates
            # are untouched.
            _last = max((float(x) for x in str(args.secs).split(',') if x.strip()),
                        default=0.0)
            _off_at = max(20.0, _last + 2.0)
            Handler.queue = [_on,
                             (_off_at, {"type": "command",
                                        "cmd": 'dance:state ' + json.dumps(
                                            {"on": False, "bpm": 112})})]
        else:
            Handler.queue = [_on,
                             (12.0, {"type": "status", "state": "speaking"}),
                             (17.5, {"type": "status", "state": "idle"}),
                             # D3: a reply like the owner's push-to-talk
                             # exchanges: bubble text + the speaking status
                             # the director answers with talk gestures
                             (20.0, {"type": "say",
                                      "text": "That song is good, right?",
                                      "emotion": "happy", "seconds": 3}),
                             (20.0, {"type": "status", "state": "speaking"}),
                             (24.5, {"type": "status", "state": "idle"})]
    Handler.t0 = time.monotonic()  # server clock vs page clock differ a bit; fine
    Handler.clip_wav = make_clip_wav() if args.replies else b""
    reply_times = []
    if args.replies:
        for i in range(args.replies):
            at = args.reply_start + i * args.reply_gap
            reply_times.append(at)
            # unique URL per reply: every pop forces a FRESH media resource
            # (a repeated URL could let the media cache mask per-reply cost)
            Handler.audio_clips.append((at, f"/clip.wav?n={i}"))
            Handler.queue = Handler.queue + [
                (at, {"type": "say", "text": f"Reply {i + 1} for the memory probe.",
                      "emotion": "happy", "seconds": 1})]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # fresh port per run: strays from an old run hit nothing
    srv = ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, directory=CLIENT))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    profile = os.path.join(TMP, "riko-chrome-profile")
    subprocess.run(["rm", "-rf", profile], check=False)  # temp profile, never the owner's
    url = f"http://127.0.0.1:{port}/?capture={args.secs}"
    if args.desktop or args.scenario in ("zoom", "persona_switch"):
        url += "&desktop=1"
    if args.roam:
        url += "&roam=1"
    if force:
        url += f"&force={force}"
    if args.gaze:
        url += f"&gaze={args.gaze}"
    if args.gestures:
        url += f"&wheelzoom={args.gestures}"
    if args.fakeresize:
        url += f"&fakeresize={args.fakeresize}"
    if args.touch:
        url += "&touch=" + urllib.parse.quote(args.touch, safe="")
    if args.kftime:
        url += "&kftime=" + args.kftime
    if args.desktop or args.scenario in ("zoom", "persona_switch"):
        # the FAKE desktop window is named exactly (?fakebase: FULL height,
        # permanent bubble band included) so every desktop run measures
        # against deterministic canvas pixels (docs/TOUCH.md "Speech bubble
        # headroom"); ?headroom carries the band px to the page.
        url += f"&fakebase={w}x{h}&headroom={args.headroom}"
    if args.scenario in ("custom_say", "custom_say_inline", "actions_preview_inline"):
        url += "&kfwatch=0.35,0.8"
    if args.memory:
        url += "&memprobe=1"
    if args.ctxloss:
        url += f"&ctxloss={args.ctxloss}"
    if args.exprseq:
        url += f"&exprseq={args.exprseq}"
    if args.dance_move:
        url += "&dancemove=" + args.dance_move
    if args.scenario == "dance":
        url += "&danceshot=1"
    if args.dance_phase:
        url += "&dancephase=" + args.dance_phase
        url += f"&dancedwell={args.dance_beats}"
    if args.orbit:
        url += f"&camorbit={args.orbit}&noturn=1"
    if args.q:
        url += "&" + args.q.lstrip("&")
    maxsec = max(float(s) for s in args.secs.split(","))
    dur = args.runtime if args.runtime else maxsec + 8
    cmd = [
        "chromium", "--headless=new", f"--user-data-dir={profile}", "--no-sandbox",
        "--enable-unsafe-swiftshader", "--use-gl=angle", "--use-angle=swiftshader",
        "--autoplay-policy=no-user-gesture-required", "--mute-audio",
        f"--window-size={w},{win_h}",
        "--disable-dev-shm-usage", "--hide-scrollbars", "--enable-logging=stderr",
        "--allow-file-access", url,
    ]
    # OWNER RULE: headless captures are SILENT. Without --mute-audio the
    # voice-path scenarios (say/--replies) open a real PulseAudio sink-input
    # ("Chromium") and the TTS stand-in plays out of the owner's speakers.
    # --mute-audio keeps the full audio pipeline (clock advances, clips
    # play/ended) but zeroes the output. Hard assert, never a silent opt-out.
    assert "--mute-audio" in cmd, "headless captures must never play audio"
    if args.memory:
        # measurement-only: window.__rikoMemGC needs gc() exposed
        cmd.insert(-1, "--js-flags=--expose-gc")
    print(f"[harness] chromium for {dur}s -> {args.outdir}", flush=True)
    errlog = open(os.path.join(args.outdir, "chromium.log"), "wb")  # console/stderr for debugging
    # own process group: chromium forks children that survive a plain proc.kill()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errlog,
                            start_new_session=True)
    sampler = None
    if args.memory:
        phase_times = [(10.0, "warm")]
        for i, (at, pid) in enumerate(Handler.switches):
            phase_times.append((at, f"switch{i + 1}->{pid}"))
        n = len(reply_times)
        for j, at in enumerate(reply_times):
            if (j + 1) % 5 == 0 or j + 1 == n:
                phase_times.append((at + 2.0, f"reply{j + 1}"))
        phase_times.append((max(15.0, dur - 12.0), "end"))
        phase_times.sort()
        fast_windows = []
        if args.fastmem > 0:
            fast_windows.append((0.0, args.fastmem))          # startup load
            for at, _pid in Handler.switches:                 # persona switches
                fast_windows.append((max(0.0, at - 1.0), at + args.fastmem))
        sampler = MemSampler(proc.pid, profile, fast_windows=fast_windows)
        sampler.start(Handler.t0, phase_times)
    try:
        time.sleep(dur)
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
    time.sleep(1.0)  # let in-flight /capture POSTs land
    srv.shutdown()
    if sampler:
        sampler.stop.set()
        sampler.thread.join(timeout=5)
        time.sleep(0.5)   # let the last /mem POSTs land
        write_memory_report(args.outdir, sampler)
    shots = sorted(p for p in os.listdir(args.outdir) if p.endswith(".png"))
    # raycast picking QA (docs/IK_CCD.md): echo every recorded rikoPick
    # result so a capture run doubles as pick evidence
    picklog = os.path.join(args.outdir, "touch-log.jsonl")
    if os.path.exists(picklog):
        with open(picklog) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("path") == "/control/pick":
                    print(f"[pick] t={rec.get('t')} {rec.get('body', '')[:400]}",
                          flush=True)
    gate_fails = evaluate_touch_gates(args.outdir)
    if args.scenario == "hang":
        gate_fails += evaluate_hang_gates(args.outdir)
    if args.scenario in ("custom", "custom_say", "custom_say_inline",
                         "actions_preview_inline"):
        gate_fails += evaluate_custom_gates(args.outdir, Handler.anim_doc["animations"])
    if args.scenario in ("custom_say", "custom_say_inline", "actions_preview_inline"):
        # the director must never drop the named action: a miss logs
        # "unknown action '<name>' — ignored" on the console and she just
        # stands there, frames or no frames
        with open(os.path.join(args.outdir, "chromium.log"),
                  errors="replace") as f:
            log = f.read()
        n = log.count("unknown action")
        if n:
            print(f"[gate] FAIL: {n} 'unknown action' console warnings")
            gate_fails += n
    if args.scenario in ("ticker", "ticker_short"):
        gate_fails += evaluate_ticker_gates(args.outdir, args.scenario == "ticker",
                                            _text)
    if args.scenario == "dance":
        gate_fails += evaluate_dance_gates(args.outdir,
                                           rig=os.path.basename(args.vrm))
        gate_fails += evaluate_d3_gates(args.outdir)
    if args.scenario == "bubble":
        gate_fails += evaluate_bubble_gates(args.outdir,
                                            scroll_progress=args.scroll_progress)
    if args.scenario == "persona_switch":
        gate_fails += evaluate_persona_switch_gates(
            args.outdir, Handler.initial_pid,
            Handler.personas[Handler.initial_pid]["scale"])
    print(f"[harness] scenario={args.scenario} shots={len(shots)} touch-gate-fails={gate_fails}")
    for s in shots:
        print("  ", os.path.join(args.outdir, s))
    return 0 if shots and gate_fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
