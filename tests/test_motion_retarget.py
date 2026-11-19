"""Synthetic round-trip gate for motion.retarget + motion.vrma (numpy-only,
runs in the root pytest suite — no torch). The FK helper is the exact
inverse of the retarget frame construction, so a pose built by FK must be
recovered by joints_to_tracks within 3 degrees per bone."""
import math
import struct

import numpy as np
import pytest

from motion import retarget as R
from motion import vrma as V


def q_rot(axis: tuple[float, float, float], deg: float) -> np.ndarray:
    a = math.radians(deg) / 2
    ax = np.asarray(axis, dtype=float)
    ax = ax / np.linalg.norm(ax)
    return np.concatenate([ax * math.sin(a), [math.cos(a)]])  # xyzw


def test_rest_pose_is_identity():
    j0 = R.fk_pose({})
    tr = R.joints_to_tracks(np.stack([j0] * 8))
    for bone, qs in tr["rotations"].items():
        for q in qs:
            assert R.q_angle_deg(q, R.q_id()) < 1.0, bone
    assert np.abs(tr["hips_translation"]).max() < 0.05  # feet grounded to 0


def test_quat_matrix_roundtrip():
    rng = np.random.default_rng(7)
    for _ in range(200):
        v = rng.normal(size=3)
        q = q_rot(v, rng.uniform(-180, 180))
        q = q / np.linalg.norm(q)
        q2 = R.q_from_matrix(R.q_mat(q))
        assert R.q_angle_deg(q, q2) < 1e-3


def test_quat_mul_matches_matrix():
    rng = np.random.default_rng(11)
    for _ in range(200):
        a = q_rot(rng.normal(size=3), rng.uniform(-170, 170))
        b = q_rot(rng.normal(size=3), rng.uniform(-170, 170))
        assert np.allclose(R.q_mat(R.q_mul(a, b)), R.q_mat(a) @ R.q_mat(b),
                           atol=1e-9)


def _random_pose(rng: np.random.default_rng, max_deg: float) -> dict:
    """Random plausible local rotation per tracked bone, restricted to the
    degrees of freedom the 22-joint data can actually observe (see the mode
    table in motion/retarget.py): spine bones twist-free (minimal),
    clavicles twist-only around their axis, head rests, elbows/knees bend
    about their hinge axes."""
    pose: dict[str, np.ndarray] = {}
    for bone in R.TRACK_BONES:
        if bone == "hips":
            pose[bone] = q_rot(rng.normal(size=3), rng.uniform(-25, 25))
            continue
        if bone == "head":
            pose[bone] = R.q_id()
            continue
        if bone in ("spine", "chest", "neck"):  # swing only, axis horizontal
            a = rng.normal(size=3)
            a[1] = 0.0
            pose[bone] = q_rot(a, rng.uniform(-max_deg, max_deg))
            continue
        if bone.endswith("Shoulder"):  # twist only (the invisible DOF)
            side = 1 if bone.startswith("left") else -1
            pose[bone] = q_rot((side, 0, 0), rng.uniform(-25, 25))
            continue
        if bone.endswith("LowerArm") or bone.endswith("LowerLeg"):
            # bend about the exact anatomical hinge axis used by the IK
            upper = bone.replace("LowerArm", "UpperArm").replace("LowerLeg", "UpperLeg")
            h = R._HINGES[upper][2]
            pose[bone] = q_rot(h, rng.uniform(40, 100))
            continue
        pose[bone] = q_rot(rng.normal(size=3), rng.uniform(-max_deg, max_deg))
    return pose


# bones whose GLOBAL rotation is fully observable -> compare quaternions;
# minimal/swivel bones -> only the bone direction is observable, compare
# the direction the recovered rotation produces against FK's true one.
_FULL_BONES = [
    "hips", "upperChest",
    "leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm",
    "leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg",
]
# direction-only bones: world direction to compare = FK world_rot @ axis
_DIR_AXIS = {
    "spine": (0, 1, 0), "chest": (0, 1, 0), "neck": (0, 1, 0),
    "leftHand": (1, 0, 0), "rightHand": (-1, 0, 0),
}
# direction computed directly from FK joint differences (bone -> (child, frm))
_DIR_JOINTS = {
    "leftShoulder": (16, 13), "rightShoulder": (17, 14),
    "leftFoot": (10, 7), "rightFoot": (11, 8),
}


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_roundtrip_fk_to_tracks_within_3_degrees(seed):
    """FK pose -> joint positions -> joints_to_tracks must reproduce every
    observable bone GLOBAL rotation within 3 degrees (contract gate)."""
    rng = np.random.default_rng(seed)
    pose = _random_pose(rng, max_deg=35)
    joints, fk_world = R.fk_pose(pose, hips_offset=np.array([0.0, 0.05, 0.1]),
                                 return_world=True)
    jn, yaw0, _f = R.normalise_motion(joints.copy())
    c, s = math.cos(-yaw0), math.sin(-yaw0)
    ry = np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])

    tr = R.joints_to_tracks(np.stack([joints] * 6))  # static: smoothing is a no-op
    # recompose GLOBAL rotations from the emitted local tracks
    gq: dict[str, np.ndarray] = {}
    for bone, (parent, _local) in R.REST_TREE.items():
        if bone not in tr["rotations"]:
            continue
        q = tr["rotations"][bone][3]
        gq[bone] = q if parent is None else R.q_mul(gq[parent], q)

    for bone in R.TRACK_BONES:
        got_g = gq[bone]
        if bone == "head":
            err = R.q_angle_deg(got_g, gq["neck"])  # head has no observation
        elif bone in _FULL_BONES:
            err = R.q_angle_deg(got_g, R.q_from_matrix(ry @ fk_world[bone]))
        elif bone in _DIR_AXIS:
            a = R.q_mat(got_g) @ np.array(_DIR_AXIS[bone], dtype=float)
            b = ry @ fk_world[bone] @ np.array(_DIR_AXIS[bone], dtype=float)
            err = math.degrees(math.acos(min(1.0, max(-1.0, float(a @ b)))))
        else:  # shoulder / foot: compare the FK joint-line direction
            ch, fr = _DIR_JOINTS[bone]
            a = R.q_mat(got_g) @ np.array(R._BONES[bone][2], dtype=float)
            b = joints[ch] - joints[fr]   # un-normalised FK joints, rotate now
            b = ry @ b
            b = b / np.linalg.norm(b)
            err = math.degrees(math.acos(min(1.0, max(-1.0, float(a @ b)))))
        assert err < 3.0, f"{bone} off by {err:.2f} deg (seed {seed})"


def test_hips_translation_roundtrip():
    off = np.array([0.12, -0.03, 0.4])
    joints = R.fk_pose({}, hips_offset=off)
    tr = R.joints_to_tracks(np.stack([joints] * 6))
    # normalise_motion grounds feet: rest pose feet are at y=0.04 already
    # near the floor, so the offset survives up to the floor shift (x/z exact)
    got = tr["hips_translation"][3]
    assert abs(got[0] - off[0]) < 0.01
    assert abs(got[2] - off[2]) < 0.01


def test_yaw_alignment_and_facing():
    """A walk along +X turned 90 deg must come back facing +Z."""
    rng = np.random.default_rng(9)
    t = np.linspace(0, 1, 40)
    j0 = R.fk_pose({})
    joints = np.stack([j0] * 40).copy()
    # root moves +X, body yawed to face +X (hips local yaw = -90 about Y
    # maps canonical +Z forward onto +X)
    yaw = q_rot((0, 1, 0), -90)
    joints[:, 0] += np.outer(t, [1.0, 0, 0])
    # rotate every joint about the pelvis by the hips yaw:
    c, s = math.cos(math.radians(-90)), math.sin(math.radians(-90))
    rot = np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
    centre = joints[:, 0:1, :].copy()
    joints = centre + (joints - centre) @ rot.T
    jn, yaw0, _floor = R.normalise_motion(joints)
    ex = jn[0, 1] - jn[0, 2]
    ex = ex / np.linalg.norm(ex)
    up = jn[0, 0] - 0.5 * (jn[0, 7] + jn[0, 8])
    up = up - ex * float(up @ ex)
    fwd = np.cross(ex, up)
    fwd = fwd / np.linalg.norm(fwd)
    assert fwd[2] > 0.99  # facing +Z after normalisation
    # root travelled mostly along +Z now
    disp = jn[-1, 0] - jn[0, 0]
    assert disp[2] > 0.5 and abs(disp[0]) < 0.2
    assert abs(math.degrees(yaw0) - 90) < 5  # the body faced +X before


def test_floor_grounding():
    j0 = R.fk_pose({})
    joints = np.stack([j0] * 10).copy()
    joints[..., 1] += 0.25  # floating 25 cm
    jn, _, floor = R.normalise_motion(joints)
    assert jn[:, [7, 8, 10, 11], 1].min() == pytest.approx(0.0, abs=0.05)


def test_swim_clip_not_sunk():
    """A horizontal clip whose feet never approach y=0 keeps its height."""
    rng = np.random.default_rng(3)
    j0 = R.fk_pose({})
    joints = np.stack([j0] * 12).copy()
    joints[..., 1] += 1.2  # swimmer at 1.2 m: feet min ~1.24 > 0.5 guard
    jn, _, floor = R.normalise_motion(joints)
    assert floor == 0.0
    assert jn[:, [7, 8], 1].min() > 1.0


def test_per_frame_floor_clamp_lifts_sinking_frames():
    """Frames whose feet dip below the anchored floor (spin load, landing
    crouch) must not reach the rig: hips get lifted so no foot is sub-floor,
    while grounded frames stay untouched."""
    j0 = R.fk_pose({})
    joints = np.stack([j0] * 20).copy()
    joints[8:12, [7, 8, 10, 11], 1] -= 0.10  # 4-frame both-feet sink
    tr = R.joints_to_tracks(joints)
    ht = tr["hips_translation"][:, 1]
    assert ht.max(initial=ht[0]) - ht[0] > 0.03, "sink frames not lifted"
    assert abs(ht[0] - ht[19]) < 1e-9  # grounded frames uniform


def test_frame_jump_gate_on_shaky_input():
    """Even with strong per-frame jitter the continuity+filter path must
    keep per-frame bone rotation deltas under the 40 deg capture gate."""
    rng = np.random.default_rng(5)
    base = R.fk_pose({})
    noisy = base + rng.normal(scale=0.02, size=(60, 22, 3))
    tr = R.joints_to_tracks(noisy)
    for bone, qs in tr["rotations"].items():
        d = [R.q_angle_deg(qs[i], qs[i + 1]) for i in range(len(qs) - 1)]
        assert max(d) < 40.0, f"{bone} jump {max(d):.1f} deg"


def test_anti_inversion_guard_caps_fast_spins():
    """REGRESSION (M1 offline gates 2026-11-19): MoMask 'spins around once'
    and 'stretches' produced GLOBAL adjacent-frame bone jumps of 54/69 deg,
    over the 40 deg contract gate. joints_to_tracks must smooth such violent
    spans under the gate while keeping the gesture's amplitude."""
    T = 60
    bursts = []
    for t in range(T):  # a near-flip burst: 100 deg/frame for 3 frames, hold
        a = np.radians(100 * min(t, 3) + (t - 3) * 2)
        # z-axis: raises the T-pose arm, so the burst is visible in joint
        # positions (an x-axis spin would be an invisible axial twist)
        q = np.array([0.0, 0.0, np.sin(a / 2), np.cos(a / 2)])  # xyzw
        bursts.append(R.fk_pose({"rightUpperArm": q}))
    tr = R.joints_to_tracks(np.stack(bursts))
    worst = R._worst_global_jump(tr["rotations"], T)
    assert worst < 40.0, f"guard let a {worst:.1f} deg global jump through"
    # the arm still moves: global rightUpperArm peaks well above rest
    peak = 0.0
    g = R.q_id()
    for t in range(T):
        g = R.q_mul(g, tr["rotations"]["rightUpperArm"][t]) if t else \
            tr["rotations"]["rightUpperArm"][t]
        peak = max(peak, R.q_angle_deg(R.q_id(), g))
    assert peak > 45.0, f"guard flattened the gesture (peak {peak:.1f} deg)"
    # quiet clips must pass through untouched by the guard
    calm = R.joints_to_tracks(np.stack([R.fk_pose({})] * T))
    assert R._worst_global_jump(calm["rotations"], T) < 1e-3
    for bone, qs in calm["rotations"].items():
        assert max(R.q_angle_deg(R.q_id(), q) for q in qs) < 1.0, bone


# ── VRMA writer ─────────────────────────────────────────────────────────────

def _sample_tracks():
    rng = np.random.default_rng(21)
    poses = [_random_pose(rng, 25) for _ in range(12)]
    joints = np.stack([R.fk_pose(p) for p in poses])
    return R.joints_to_tracks(joints)


def test_write_vrma_glb_structure():
    tr = _sample_tracks()
    data = V.write_vrma(tr, name="test_clip")
    magic, ver, total = struct.unpack_from("<III", data, 0)
    assert magic == 0x46546C67 and ver == 2 and total == len(data)
    clen, ctype = struct.unpack_from("<II", data, 12)
    assert ctype == 0x4E4F534A  # JSON
    import json
    doc = json.loads(data[20:20 + clen].rstrip(b" "))
    assert doc["extensionsUsed"] == ["VRMC_vrm_animation"]
    ext = doc["extensions"]["VRMC_vrm_animation"]
    assert ext["specVersion"] == "1.0"
    hb = ext["humanoid"]["humanBones"]
    assert set(hb) == set(R.REST_TREE)
    for bone, e in hb.items():
        assert doc["nodes"][e["node"]]["name"] == bone
    anim = doc["animations"][0]
    assert anim["name"] == "test_clip"
    paths = {(doc["nodes"][c["target"]["node"]]["name"], c["target"]["path"])
             for c in anim["channels"]}
    assert ("hips", "translation") in paths
    assert ("leftUpperArm", "rotation") in paths
    assert ("head", "rotation") in paths
    # every rotation accessor count equals the time accessor count
    n = len(tr["times"])
    for ch in anim["channels"]:
        out = doc["accessors"][anim["samplers"][ch["sampler"]]["output"]]
        assert out["count"] == n
    # node translations encode the rest skeleton
    hips = doc["nodes"][hb["hips"]["node"]]
    assert hips["translation"] == [0.0, 0.94, 0.0]
    # children hierarchy
    assert hb["leftUpperArm"]["node"] in doc["nodes"][hb["leftShoulder"]["node"]]["children"]
    # quaternions are unit length in the binary buffer
    binoff = 20 + clen
    bclen, btype = struct.unpack_from("<II", data, binoff)
    assert btype == 0x004E4942
    bindata = data[binoff + 8: binoff + 8 + bclen]
    for ch in anim["channels"]:
        if ch["target"]["path"] != "rotation":
            continue
        acc = doc["accessors"][anim["samplers"][ch["sampler"]]["output"]]
        view = doc["bufferViews"][acc["bufferView"]]
        q = np.frombuffer(bindata, dtype=np.float32,
                          count=acc["count"] * 4, offset=view["byteOffset"])
        q = q.reshape(-1, 4)
        assert np.allclose(np.linalg.norm(q, axis=1), 1.0, atol=1e-3)


def _glb_channels(data: bytes):
    """(gltf doc, {bone: {path: (T, comp) samples}, 'times': (T,)})"""
    import json
    clen, _ = struct.unpack_from("<II", data, 12)
    doc = json.loads(data[20:20 + clen].rstrip(b" "))
    binoff = 20 + clen
    bclen, _ = struct.unpack_from("<II", data, binoff)
    bind = data[binoff + 8: binoff + 8 + bclen]

    def samples(acc_i):
        a = doc["accessors"][acc_i]
        comp = {"SCALAR": 1, "VEC3": 3, "VEC4": 4}[a["type"]]
        v = doc["bufferViews"][a["bufferView"]]
        arr = np.frombuffer(bind, dtype=np.float32, count=a["count"] * comp,
                            offset=v.get("byteOffset", 0))
        return arr.reshape(-1, comp)

    names = {c["target"]["node"]: doc["nodes"][c["target"]["node"]]["name"]
             for c in doc["animations"][0]["channels"]}
    chan: dict = {}
    for c in doc["animations"][0]["channels"]:
        s = doc["animations"][0]["samplers"][c["sampler"]]
        chan.setdefault(names[c["target"]["node"]], {})[c["target"]["path"]] = \
            samples(s["output"])
        chan["times"] = samples(s["input"])[:, 0]
    return doc, chan


def test_vrma_hips_translation_absolute_loader_semantics():
    """REGRESSION (M1 capture 2026-11-19): the page's VRMA loader maps the
    hips translation sample straight onto the rig bone —
    `rigHips.position = sample * (rigRestHipsY / vrmaRestHipsY)` (see
    createVRMAnimationHumanoidTracks). Writing offsets-from-rest made the
    avatar sink ~0.9 m through the floor mid-clip. Standing poses must map
    back to the rig's own rest hips height."""
    tr = R.joints_to_tracks(np.stack([R.fk_pose({})] * 8))  # standing
    doc, chan = _glb_channels(V.write_vrma(tr))
    vrma_rest_y = doc["nodes"][0]["translation"][1]  # hips root node
    samples_y = chan["hips"]["translation"][:, 1]
    assert samples_y.min() > vrma_rest_y - 0.2, \
        f"absolute convention broken: min y {samples_y.min():.3f}"
    for rig_rest_y in (0.9081, 1.116):  # sample avatar / taller persona
        mapped = samples_y * (rig_rest_y / vrma_rest_y)
        assert mapped.min() > 0.7 * rig_rest_y, \
            f"rig hips would drop to {mapped.min():.2f} (rest {rig_rest_y})"
    # horizontal travel stays relative to the origin (clip starts at 0,0)
    assert abs(chan["hips"]["translation"][0, 0]) < 0.05
    assert abs(chan["hips"]["translation"][0, 2]) < 0.05


def _q_x(ang: float) -> np.ndarray:
    """Rotation about +X as [x, y, z, w]."""
    return np.array([math.sin(ang / 2.0), 0.0, 0.0, math.cos(ang / 2.0)])


def test_regressions_standard_vrma_rest_is_t_pose():
    """REGRESSION (Round M2): motion/ must emit STANDARD VRMA — the
    canonical rest is the T-pose (arms along +/-X, hips above the feet) and
    every written hierarchy node carries an IDENTITY rest rotation. The
    M1 A-pose hack (c20b6b0) prediagnosed what was really the page's
    PropertyMixer write-skip bug; the Blender reference clip proves
    standard VRMA plays correctly (scratch/m2/cap5_*)."""
    up = R.REST_WORLD["leftHand"] - R.REST_WORLD["leftShoulder"]
    assert up[0] > 0.5 and abs(up[1]) < 0.15, f"arm rest not T-pose: {up}"
    tr = R.joints_to_tracks(np.stack([R.fk_pose({})] * 4))
    doc, _ = _glb_channels(V.write_vrma(tr))
    for n in doc["nodes"]:
        rot = n.get("rotation", [0.0, 0.0, 0.0, 1.0])
        assert max(abs(c) for c in rot[:3]) < 1e-6, \
            f"non-identity rest rotation on {n['name']}: {rot}"


def test_regressions_toe_sole_floor_clamp():
    """REGRESSION (Round M2 gate: spin toes >= -3 cm): the joint-y floor
    clamp cannot see a pitched foot — the FK toe-sole clamp must lift the
    hips on exactly the frames whose sole dips below -3 cm and never touch
    grounded frames."""
    T = 5
    hips = np.zeros((T, 3))  # hips_translation is relative to canonical rest
    assert np.allclose(R._sole_lift({}, hips, T), 0.0), \
        "standing pose must not be lifted"
    qid = R.q_id()
    rot = {"rightFoot": np.stack([qid, qid, _q_x(1.4), qid, qid])}
    lift = R._sole_lift(rot, hips, T)
    assert lift[2] > 0.02, f"pointed toe not lifted: {lift}"
    assert lift[[0, 1, 3, 4]].max() == 0.0, f"innocent frames lifted: {lift}"
    # with the lift applied, the FK sole clears the floor bound
    lifted = hips.copy()
    lifted[:, 1] += lift
    assert np.all(R._sole_lift(rot, lifted, T) == 0.0), "clamp not converged"


# ── Round M4: root airtime / drift caps ────────────────────────────────────

def _rise_track(T: int, peak: float, air_lo: float, air_hi: float,
                fps: int = 20) -> np.ndarray:
    """Standing->leap->standing hips-rise profile (sin^2 window)."""
    t = np.arange(T) / fps
    w = (t >= air_lo) & (t <= air_hi)
    rise = np.zeros(T)
    rise[w] = peak * np.sin(np.pi * (t[w] - air_lo) / (air_hi - air_lo)) ** 2
    return rise


def test_cap_leap_peak_and_continuity():
    """Synthetic 1.2 m leap: peak rise must land under max_rise (0.25 m)
    with the soft knee, and the cap must never INCREASE any per-frame hips
    step (1-Lipschitz: no velocity kick, no flat clipping)."""
    T = 81
    rise = _rise_track(T, 1.2, 0.5, 3.5)
    hips = np.zeros((T, 3))
    hips[:, 1] = rise
    # feet tuck under the leap but never leave the floor region downward
    feet = np.maximum(0.0, rise - 0.5)
    out = R.cap_root_motion(hips, feet)
    assert out[:, 1].max() <= 0.25 + 1e-6, out[:, 1].max()
    assert out[:, 1].max() > 0.20, "soft cap must approach, not flatten low"
    assert np.all(np.abs(np.diff(out[:, 1]))
                  <= np.abs(np.diff(rise)) + 1e-12)
    assert abs(out[0, 1]) < 1e-3 and abs(out[-1, 1]) < 1e-3  # stance kept


def test_cap_hop_untouched():
    """A 15 cm hop is far below the knee: it must pass through unchanged
    within 1 cm (owner: only leaps get squeezed)."""
    T = 61
    rise = _rise_track(T, 0.15, 0.5, 2.0)
    hips = np.zeros((T, 3))
    hips[:, 1] = rise
    feet = np.maximum(0.0, rise - 0.02)
    out = R.cap_root_motion(hips, feet)
    assert np.abs(out[:, 1] - rise).max() < 0.01
    assert out[:, 1].max() > 0.14


def test_cap_drift_horizon():
    """1.5 m of straight-line wander compresses inside 0.30 m of the start,
    per-frame steps never grow, and the first 20 cm stay put."""
    T = 101
    hips = np.zeros((T, 3))
    hips[:, 0] = np.linspace(0.0, 1.5, T)
    feet = np.zeros(T)
    out = R.cap_root_motion(hips, feet)
    dist = np.linalg.norm(out[:, [0, 2]] - out[0, [0, 2]], axis=1)
    assert dist.max() <= 0.30 + 1e-6, dist.max()
    assert np.all(np.abs(np.diff(out[:, 0]))
                  <= np.abs(np.diff(hips[:, 0])) + 1e-12)
    keep = hips[:, 0] < 0.2
    assert np.abs(out[keep, 0] - hips[keep, 0]).max() < 0.001


def test_cap_preserves_turn_and_rest_of_track():
    """The cap is translation-only: a hips-yaw turn through
    joints_to_tracks keeps its rotations identical to an uncapped run,
    while its 1.0 m leap compresses and its 0.8 m wander lands inside."""
    T = 80
    t = np.arange(T) / 20.0
    sweep = np.radians(400.0) * (0.5 - 0.5 * np.cos(2 * np.pi * t / t[-1]))
    lift = _rise_track(T, 1.0, 0.5, 3.0)
    joints = np.zeros((T, 22, 3))
    for i in range(T):
        joints[i] = R.fk_pose({"hips": q_rot((0, 1, 0), math.degrees(sweep[i]))},
                              hips_offset=np.array([0.4 * t[i] / t[-1],
                                                    lift[i], 0.0]))
    cap = R.joints_to_tracks(joints)
    ref = R.joints_to_tracks(joints, max_rise=10.0, max_drift=10.0)
    for bone, qs in ref["rotations"].items():
        assert np.abs(qs - cap["rotations"][bone]).max() < 1e-12, bone
    # heading sweep survives the cap untouched (>= 300 deg gate)
    hq = cap["rotations"]["hips"]
    yaw = np.unwrap([2 * math.atan2(q[1], q[3]) for q in hq])
    assert math.degrees(yaw.max() - yaw.min()) >= 300.0
    ht_cap, ht_ref = cap["hips_translation"], ref["hips_translation"]
    stance = np.median(np.concatenate([ht_cap[:3, 1], ht_cap[-3:, 1]]))
    assert (ht_cap[:, 1] - stance).max() <= 0.26, (ht_cap[:, 1] - stance).max()
    assert (ht_ref[:, 1] - stance).max() > 0.8  # uncapped really leapt
    drift_cap = np.linalg.norm(ht_cap[:, [0, 2]] - ht_cap[0, [0, 2]], axis=1)
    assert drift_cap.max() <= 0.31
