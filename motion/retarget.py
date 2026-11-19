"""HumanML3D 22-joint motion -> VRM humanoid bone tracks (pure numpy).

Input is the joint-position sequence MoMask decodes (T, 22, 3) in metres,
Y-up, the character facing roughly +Z (HumanML3D layout, joint order from
MoMask's own t2m_kinematic_chain + template.bvh):

    0 hips/pelvis        1 L_hip    2 R_hip     3 spine1   4 L_knee
    5 R_knee             6 spine2   7 L_ankle   8 R_ankle  9 spine3(chest)
   10 L_toe             11 R_toe   12 neck     15 head    13 L_shoulder
   14 R_shoulder        16 L_elbow  17 R_elbow 18 L_wrist  19 R_wrist
   20 L_hand_tip        21 R_hand_tip

Output is rest-relative LOCAL quaternions per VRM humanoid bone (glTF
[x, y, z, w] order) plus the hips translation track — exactly what a
VRMC_vrm_animation 1.0 file must carry when authored on the canonical
all-identity-rest skeleton (client's VRMAnimationLoaderPlugin then maps
`parentWorldRest * q * boneWorldRest^-1 = q` onto any target rig).

The IK is two-vector frame alignment: every bone carries a rest axis pair
(bone direction + an anatomical reference — torso/shoulder line for the
spine, the elbow/knee bend-plane normal for the limbs); the current frame
observed from the joint positions is aligned onto the rest pair, giving the
bone's GLOBAL rest-relative rotation; local = parent^(-1) * global, so the
tracks compose along the VRM bone chain exactly like three-vrm's normalized
rig does at playback.

Root handling: the clip is normalised to start at the origin facing +Z
(VRM 1.0), the feet are grounded from the lowest foot contact, and a light
1-2-1 filter removes generation jitter. The hips root is then soft-capped
(Round M4, docs/SELF_ANIMATION.md): vertical rise above the standing height
is squeezed into MAX_RISE_M and horizontal wander into MAX_DRIFT_M with a
smooth exponential soft knee, so a generated leap can never carry her out
of the owner's floating window. The cap is monotonic and 1-Lipschitz (slope
<= 1 everywhere): no flat clipping, velocities never increase, per-frame
steps only shrink. Heading yaw (bone rotations) is untouched.
"""
from __future__ import annotations

import numpy as np

FPS = 20

# ── canonical VRM T-pose rest skeleton ─────────────────────────────────────
# bone -> (parent bone or None, local translation from parent node, metres).
# Adults ~1.7 m: hips rest at 0.94 (the loader scales hips translation by
# targetHipsRestY / this, so proportions of the target rig are kept).
REST_TREE: dict[str, tuple[str | None, list[float]]] = {
    "hips":         (None,         [0.0,   0.94,  0.0]),
    "spine":        ("hips",        [0.0,   0.10,  0.0]),
    "chest":        ("spine",       [0.0,   0.12,  0.0]),
    "upperChest":   ("chest",       [0.0,   0.13,  0.0]),
    "neck":         ("upperChest",  [0.0,   0.10,  0.0]),
    "head":         ("neck",        [0.0,   0.10,  0.0]),
    "leftShoulder":  ("upperChest", [0.05,  0.06,  0.0]),
    "rightShoulder": ("upperChest", [-0.05, 0.06,  0.0]),
    # VRM bone nodes sit at the PROXIMAL joint: upperArm node = shoulder,
    # lowerArm node = elbow, hand node = wrist. Segment lengths are the
    # child's local offset.
    "leftUpperArm":  ("leftShoulder",  [0.0, 0.0, 0.0]),
    "leftLowerArm":  ("leftUpperArm",  [0.28, 0.0, 0.0]),
    "leftHand":      ("leftLowerArm",  [0.26, 0.0, 0.0]),
    "rightUpperArm": ("rightShoulder", [0.0, 0.0, 0.0]),
    "rightLowerArm": ("rightUpperArm", [-0.28, 0.0, 0.0]),
    "rightHand":     ("rightLowerArm", [-0.26, 0.0, 0.0]),
    "leftUpperLeg":  ("hips",         [0.09, -0.02, 0.0]),
    "leftLowerLeg":  ("leftUpperLeg", [0.0, -0.42, 0.0]),
    "leftFoot":      ("leftLowerLeg", [0.0, -0.40, 0.0]),
    "leftToe":       ("leftFoot",     [0.0, -0.06, 0.12]),
    "rightUpperLeg": ("hips",         [-0.09, -0.02, 0.0]),
    "rightLowerLeg": ("rightUpperLeg", [0.0, -0.42, 0.0]),
    "rightFoot":     ("rightLowerLeg", [0.0, -0.40, 0.0]),
    "rightToe":      ("rightFoot",     [0.0, -0.06, 0.12]),
}
REST_HIPS = np.array(REST_TREE["hips"][1])

# bones we write rotation tracks for (toes stay at rest: the 22-joint data
# carries no toe joint beyond the tip, so their rotation would be noise)
TRACK_BONES = [b for b in REST_TREE if not b.endswith("Toe")]

# canonical node world positions (T-pose) — derived, do not edit
def _rest_world_positions() -> dict[str, np.ndarray]:
    pos: dict[str, np.ndarray] = {}
    for bone, (parent, local) in REST_TREE.items():
        base = pos[parent] if parent is not None else np.zeros(3)
        pos[bone] = base + np.asarray(local, dtype=np.float64)
    return pos

REST_WORLD = _rest_world_positions()

# ── quaternion helpers (xyzw order, glTF's) ────────────────────────────────

def q_id() -> np.ndarray:
    return np.array([0.0, 0.0, 0.0, 1.0])


def q_mul(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return np.array([
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    ])


def q_inv(q: np.ndarray) -> np.ndarray:
    n = float(q @ q)
    return np.array([-q[0], -q[1], -q[2], q[3]]) / max(n, 1e-12)


def q_from_matrix(m: np.ndarray) -> np.ndarray:
    """Orthonormal 3x3 (columns = frame axes) -> xyzw quaternion (Shepperd)."""
    tr = m[0, 0] + m[1, 1] + m[2, 2]
    if tr > 0:
        s = np.sqrt(tr + 1.0) * 2
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = np.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = np.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = np.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    q = np.array([x, y, z, w])
    return q / np.linalg.norm(q)


def q_mat(q: np.ndarray) -> np.ndarray:
    x, y, z, w = q / np.linalg.norm(q)
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


def q_between(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Minimal (no-twist) rotation xyzw taking unit vector a onto b."""
    a = a / np.linalg.norm(a)
    b = b / np.linalg.norm(b)
    c = float(a @ b)
    if c > 1 - 1e-9:
        return q_id()
    if c < -1 + 1e-9:
        # 180 deg: pick any perpendicular axis
        axis = np.cross(a, [1.0, 0.0, 0.0])
        if np.linalg.norm(axis) < 1e-6:
            axis = np.cross(a, [0.0, 1.0, 0.0])
        axis /= np.linalg.norm(axis)
        return np.concatenate([axis, [0.0]])
    axis = np.cross(a, b)
    w = np.sqrt(2 * (1 + c))
    q = np.concatenate([axis, [1 + c]])
    return q / np.linalg.norm(q)


def q_slerp(a: np.ndarray, b: np.ndarray, t: float) -> np.ndarray:
    a = a / np.linalg.norm(a)
    b = b / np.linalg.norm(b)
    d = float(a @ b)
    if d < 0:
        b = -b
        d = -d
    if d > 0.9995:
        q = a + t * (b - a)
        return q / np.linalg.norm(q)
    th = np.arccos(min(1.0, d))
    return (np.sin((1 - t) * th) * a + np.sin(t * th) * b) / np.sin(th)


def q_angle_deg(a: np.ndarray, b: np.ndarray) -> float:
    d = abs(float(np.dot(a / np.linalg.norm(a), b / np.linalg.norm(b))))
    return float(np.degrees(2 * np.arccos(min(1.0, d))))


def _project(v: np.ndarray, onto: np.ndarray) -> np.ndarray:
    """v minus its component along unit `onto`."""
    return v - onto * float(v @ onto)


# ── bone observations ──────────────────────────────────────────────────────
# Which joint pair reveals each bone's rotation: the segment LEAVING the
# bone (its child node minus its own node) — that vector is
# G_bone @ e1_rest, so it reveals the bone's own rotation. Modes:
#   "two"      — two rest axes observable (segment + shoulder line / elbow
#                plane / knee plane): full global rotation, exact
#   "minimal"  — only the segment is observable (spine chain twist is
#                carried by upperChest via the shoulder line): zero local
#                twist relative to the parent (minimal rotation)
#   "clavicle" — segment leaving the node anchor under the upperChest;
#                twist around the clavicle axis is unobservable
#   "swivel"   — single vector (hands/feet): minimal rotation, twist free
#   "identity" — nothing beyond it observable (head): local stays at rest
# e2_rest/e2_cur pairs are exact correspondences under FK, so the synthetic
# round-trip test below holds for every observable degree of freedom.
_BONES: dict[str, tuple[int, int, list[float], list[float] | None, str]] = {
    #            child  from   e1_rest                    e2_rest                  mode
    "spine":       (6,  3,  [0.0, 1.0, 0.0],  None, "minimal"),
    "chest":       (9,  6,  [0.0, 1.0, 0.0],  None, "minimal"),
    "upperChest":  (12, 9,  [0.0, 1.0, 0.0],  [1.0, 0.0, 0.0], "shoulder"),
    "neck":        (15, 12, [0.0, 1.0, 0.0],  None, "minimal"),
    "head":        (15, 12, [0.0, 1.0, 0.0],  None, "identity"),
    "leftShoulder":  (13, 9,  [1.0, 0.0, 0.0],  [0.0, 1.0, 0.0], "clavicle"),
    "rightShoulder": (14, 9,  [-1.0, 0.0, 0.0], [0.0, 1.0, 0.0], "clavicle"),
    "leftUpperArm":  (16, 13, [1.0, 0.0, 0.0],  [0.0, 1.0, 0.0], "hinge"),
    "rightUpperArm": (17, 14, [-1.0, 0.0, 0.0], [0.0, -1.0, 0.0], "hinge"),
    "leftLowerArm":  (18, 16, [1.0, 0.0, 0.0],  [0.0, 1.0, 0.0], "hinge"),
    "rightLowerArm": (19, 17, [-1.0, 0.0, 0.0], [0.0, -1.0, 0.0], "hinge"),
    "leftHand":      (20, 18, [1.0, 0.0, 0.0],  None, "swivel"),
    "rightHand":     (21, 19, [-1.0, 0.0, 0.0], None, "swivel"),
    "leftUpperLeg":  (4, 1,  [0.0, -1.0, 0.0], [-1.0, 0.0, 0.0], "hinge"),
    "rightUpperLeg": (5, 2,  [0.0, -1.0, 0.0], [-1.0, 0.0, 0.0], "hinge"),
    "leftLowerLeg":  (7, 4,  [0.0, -1.0, 0.0], [-1.0, 0.0, 0.0], "hinge"),
    "rightLowerLeg": (8, 5,  [0.0, -1.0, 0.0], [-1.0, 0.0, 0.0], "hinge"),
    "leftFoot":      (10, 7, [0.0, -0.4472136, 0.8944272], None, "swivel"),
    "rightFoot":     (11, 8, [0.0, -0.4472136, 0.8944272], None, "swivel"),
}
# clavicle node anchor under upperChest (left sign; right mirrored)
# shoulder anchor offset: rest shoulder-node position relative to the
# upperChest node (so the anchor tracks chest AND upperChest rotation)
_C_L, _C_R = (REST_WORLD["leftShoulder"] - REST_WORLD["upperChest"],
              REST_WORLD["rightShoulder"] - REST_WORLD["upperChest"])
# bone -> the chain whose GLOBAL frame this bone's local is relative to
_LOCAL_PARENT = {b: REST_TREE[b][0] for b in REST_TREE}


# ── hinge (elbow/knee) reference frames ────────────────────────────────────
# The bend-plane normal n = normalize(t x s) (t = upper-segment direction
# at the joint, s = lower-segment direction) is the ONLY thing carrying the
# upper bone's twist, but it rotates with the bend angle too. So the IK
# compares it against the exact rest-frame prediction:
#   upper bone: e2_ref(theta) = normalize(t_r x R(h, theta) s_r)
#   lower bone: e2_ref(theta) = normalize(R(h,-theta) t_r x s_r)
# with R(h,theta) the observed bend about the anatomical hinge axis h.
# Both are exact under FK, so hinge twist lands on the correct bone.
def _rot_axis(a: np.ndarray, ang: float, v: np.ndarray) -> np.ndarray:
    c, s = np.cos(ang), np.sin(ang)
    return v * c + np.cross(a, v) * s + a * float(a @ v) * (1 - c)


def _hinge_constants(t_r: np.ndarray, s_r: np.ndarray, axis: np.ndarray,
                     forward: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """(t_r, s_r, hinge_axis_h, theta_rest) — h is the anatomical hinge
    axis (sign auto-picked): positive angle = flexion, which moves the tip
    toward +Z for elbows (forward=True) and -Z for knees (forward=False)."""
    t_r = np.asarray(t_r, float)
    t_r /= np.linalg.norm(t_r)
    s_r = np.asarray(s_r, float)
    s_r /= np.linalg.norm(s_r)
    h = np.asarray(axis, float)
    h /= np.linalg.norm(h)
    if (_rot_axis(h, 0.17, s_r)[2] > 0) != forward:
        h = -h
    theta_rest = float(np.arccos(np.clip(t_r @ s_r, -1.0, 1.0)))
    return t_r, s_r, h, theta_rest


def _hinge_theta(t_now: np.ndarray, s_now: np.ndarray,
                 theta_rest: float) -> float:
    """Observed bend angle (0 = rest pose), removing the rest offset."""
    cos_obs = np.clip(float(t_now / np.linalg.norm(t_now)
                            @ s_now / np.linalg.norm(s_now)), -1.0, 1.0)
    # angle(t,s) = angle(t, R(h,th) s): cos = cos(th)cos(theta_rest) when
    # h is perpendicular to t (true for elbows exactly; knees close enough)
    cos_th = cos_obs / max(np.cos(theta_rest), 1e-6)
    return float(np.arccos(np.clip(cos_th, -1.0, 1.0)))


def _hinge_refs(cst, theta: float) -> tuple[np.ndarray, np.ndarray]:
    """(e2_ref for the UPPER bone frame, e2_ref for the LOWER bone frame)."""
    t_r, s_r, h, _ = cst
    up = np.cross(t_r, _rot_axis(h, theta, s_r))
    lo = np.cross(_rot_axis(h, -theta, t_r), s_r)
    n_up = np.linalg.norm(up)
    n_lo = np.linalg.norm(lo)
    if n_up < 1e-9:  # rest-degenerate (straight arm): use the hinge axis,
        up = h       # which the observed plane normal approaches at bend
    else:
        up /= n_up
    return up, (lo / n_lo if n_lo > 1e-9 else h.copy())


WR = REST_WORLD
_HINGES = {
    # arms hinge forward (+Z) about +-Y; knees hinge backward (-Z) about +X
    "leftUpperArm": _hinge_constants(WR["leftLowerArm"] - WR["leftUpperArm"],
                                    WR["leftHand"] - WR["leftLowerArm"],
                                    (0, 1, 0), True),
    "rightUpperArm": _hinge_constants(WR["rightLowerArm"] - WR["rightUpperArm"],
                                      WR["rightHand"] - WR["rightLowerArm"],
                                      (0, 1, 0), True),
    "leftUpperLeg": _hinge_constants(WR["leftLowerLeg"] - WR["leftUpperLeg"],
                                     WR["leftFoot"] - WR["leftLowerLeg"],
                                     (1, 0, 0), False),
    "rightUpperLeg": _hinge_constants(WR["rightLowerLeg"] - WR["rightUpperLeg"],
                                      WR["rightFoot"] - WR["rightLowerLeg"],
                                      (1, 0, 0), False),
}
# lower bone of each hinge -> (own constants, matching upper bone)
_HINGE_LOWER = {
    "leftLowerArm": (_HINGES["leftUpperArm"], "leftUpperArm"),
    "rightLowerArm": (_HINGES["rightUpperArm"], "rightUpperArm"),
    "leftLowerLeg": (_HINGES["leftUpperLeg"], "leftUpperLeg"),
    "rightLowerLeg": (_HINGES["rightUpperLeg"], "rightUpperLeg"),
}
# joint triples (upper node, joint, lower node) for observing each hinge
_HINGE_JOINTS = {
    "leftUpperArm": (13, 16, 18), "rightUpperArm": (14, 17, 19),
    "leftLowerArm": (13, 16, 18), "rightLowerArm": (14, 17, 19),
    "leftUpperLeg": (1, 4, 7), "rightUpperLeg": (2, 5, 8),
    "leftLowerLeg": (1, 4, 7), "rightLowerLeg": (2, 5, 8),
}


def _unit(v: np.ndarray) -> np.ndarray | None:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-9 else None


def _two_vector_quat(e1r: np.ndarray, e2r: np.ndarray,
                     e1c: np.ndarray, e2c: np.ndarray) -> np.ndarray:
    """Global rest-relative rotation mapping rest axes (e1r,e2r) onto
    (e1c,e2c); e2r/e2c get Gram-Schmidt-orthogonalised against e1."""
    e1r, e1c = e1r / np.linalg.norm(e1r), e1c / np.linalg.norm(e1c)
    e2r = _project(e2r, e1r)
    e2c = _project(e2c, e1c)
    if np.linalg.norm(e2r) < 1e-6 or np.linalg.norm(e2c) < 1e-6:
        return q_between(e1r, e1c)
    e2r /= np.linalg.norm(e2r)
    e2c /= np.linalg.norm(e2c)
    E = np.stack([e1r, e2r, np.cross(e1r, e2r)], axis=1)
    F = np.stack([e1c, e2c, np.cross(e1c, e2c)], axis=1)
    return q_from_matrix(F @ E.T)


# ── input normalisation ────────────────────────────────────────────────────

def smooth_joints(joints: np.ndarray) -> np.ndarray:
    """1-2-1 temporal filter (keeps the endpoints); kills per-frame jitter."""
    j = np.asarray(joints, dtype=np.float64)
    if len(j) < 3:
        return j
    out = j.copy()
    out[1:-1] = 0.25 * j[:-2] + 0.5 * j[1:-1] + 0.25 * j[2:]
    return out


def normalise_motion(joints: np.ndarray) -> tuple[np.ndarray, float, float]:
    """Filter, yaw-align the first frame to face +Z, ground the feet.

    Returns (clean joints, yaw removed, floor offset removed)."""
    j = np.array(joints, dtype=np.float64, copy=True)
    if j.ndim == 2:
        j = j[None]
    j = smooth_joints(j)
    # yaw of the initial pelvis frame: forward = left x up (the pelvis->spine
    # vector is vertical at rest, so it cannot proxy facing)
    ex = _unit(j[0, 1] - j[0, 2])                      # left
    up = _unit(j[0, 0] - 0.5 * (j[0, 7] + j[0, 8]))    # pelvis above ankles
    if ex is None or up is None:
        yaw0 = 0.0
    else:
        fwd = _unit(np.cross(ex, _project(up, ex)))
        if fwd is None:
            yaw0 = 0.0
        else:
            yaw0 = float(np.arctan2(fwd[0], fwd[2]))
    c, s = np.cos(-yaw0), np.sin(-yaw0)
    x = j[..., 0].copy()
    z = j[..., 2].copy()
    j[..., 0] = c * x + s * z
    j[..., 2] = -s * x + c * z
    # floor: MoMask's remove_fs style — a robust percentile of the lowest
    # foot height, so brief foot-lift noise does not sink the whole clip
    feet_y = j[:, [7, 8, 10, 11], 1].min(axis=1)
    srt = np.sort(feet_y)
    lo = int(0.25 * len(srt))
    hi = max(int(0.5 * len(srt)), lo + 1)
    floor = float(np.mean(srt[lo:hi])) if hi > lo else float(srt[0])
    if floor > 0.5:  # swim/sit clips never touch the floor: leave them alone
        floor = 0.0
    j[..., 1] -= floor
    return j, yaw0, floor


# ── root airtime / drift caps (Round M4) ───────────────────────────────────
# MoMask spin/leap clips put the hips up to ~1.6 m over standing height and
# wander metres sideways; in the owner's floating window she flies out of
# the canvas (live spin, sheet m3_spin_sheet.png, t=4.0..4.6 s: legs only).
# The caps are SOFT: f(x) = cap − knee·ln(1+e^((cap−x)/knee)) (a C-infinity
# soft minimum with x). Monotonic, slope = sigmoid <= 1 everywhere =>
# 1-Lipschitz: no flat clipping, per-frame steps/velocities never grow, and
# sub-knee motion (a 15 cm hop) passes through to well under a millimetre.
MAX_RISE_M = 0.25     # max hips rise above the clip's own standing height
MAX_DRIFT_M = 0.30    # max horizontal distance from the clip's start
_CAP_KNEE_M = 0.03    # soft-knee width
_CONTACT_FOOT_Y = 0.05  # lowest foot this close to the floor = grounded


def _soft_cap(x: np.ndarray, cap: float,
              knee: float = _CAP_KNEE_M) -> np.ndarray:
    return cap - knee * np.logaddexp(0.0, (cap - np.asarray(x, float)) / knee)


def cap_root_motion(hips_trans: np.ndarray, feet_low_y: np.ndarray,
                    max_rise: float = MAX_RISE_M,
                    max_drift: float = MAX_DRIFT_M) -> np.ndarray:
    """Soft-cap the hips root track in place-safe fashion and return it.

    hips_trans: (T, 3) offsets from the canonical rest hips; feet_low_y:
    (T,) lowest foot joint height in the grounded joint space (floor = 0).
    Vertical: rise above the clip's standing height (median hips height over
    foot-contact frames; 25th percentile fallback for never-grounded clips)
    is squeezed into max_rise. Horizontal: distance from the start frame is
    squeezed into max_drift along its own direction. Rotations untouched."""
    h = np.array(hips_trans, dtype=np.float64, copy=True)
    fy = np.asarray(feet_low_y, dtype=np.float64)
    contact = fy < _CONTACT_FOOT_Y
    if int(contact.sum()) >= 2:
        # 10th percentile, not the median: leap clips have airborne frames
        # whose feet still graze the contact band (leg sweep), which would
        # drag a median up and re-inflate the capped peak
        base = float(np.percentile(h[contact, 1], 10))
    else:  # swim/sit: no contact frames — the low quartile is the stance
        base = float(np.percentile(h[:, 1], 25))
    h[:, 1] = base + _soft_cap(h[:, 1] - base, max_rise)
    drift = h[:, [0, 2]] - h[0, [0, 2]]
    dist = np.linalg.norm(drift, axis=1)
    capped = _soft_cap(dist, max_drift)
    scale = np.divide(capped, dist, out=np.zeros_like(dist),
                      where=dist > 1e-9)
    h[:, [0, 2]] = h[0, [0, 2]] + drift * scale[:, None]
    return h


# ── the IK itself ──────────────────────────────────────────────────────────

def _hips_global(j: np.ndarray) -> np.ndarray:
    """Full pelvis frame: x = hip line (left), y = pelvis->spine1, z = x x y
    (forward). The HumanML3D pelvis chain is hips -> L_hip / R_hip / spine1,
    so this is exactly the frame those joints span."""
    ex = _unit(j[1] - j[2])
    ey = _unit(j[3] - j[0])
    if ex is None:
        ex = np.array([1.0, 0.0, 0.0])
    if ey is None:
        ey = np.array([0.0, 1.0, 0.0])
    ey = _unit(_project(ey, ex))
    ez = np.cross(ex, ey)
    return q_from_matrix(np.stack([ex, ey, ez], axis=1))


def joints_to_tracks(joints: np.ndarray, fps: int = FPS,
                     loop: bool = False, max_rise: float = MAX_RISE_M,
                     max_drift: float = MAX_DRIFT_M) -> dict:
    """(T, 22, 3) joint positions -> VRMA-ready tracks.

    {"times": (T,) seconds, "fps", "duration",
     "rotations": {bone: (T, 4) rest-relative LOCAL quats, xyzw},
     "hips_translation": (T, 3) offsets from the canonical rest hips}"""
    j, _yaw0, _floor = normalise_motion(joints)
    T = len(j)
    times = np.arange(T, dtype=np.float64) / fps

    # pass 1: GLOBAL (root-space, rest-relative) rotation per bone per frame
    gseq: dict[str, list[np.ndarray]] = {b: [] for b in TRACK_BONES}
    n_sticky: dict[tuple[int, int, int], np.ndarray] = {}
    for t in range(T):
        gseq["hips"].append(_hips_global(j[t]))
        for bone in TRACK_BONES:
            if bone == "hips":
                continue
            child, frm, e1r, e2r, mode = _BONES[bone]
            e1r = np.asarray(e1r)
            parent = _LOCAL_PARENT[bone]
            gpar = gseq[parent][t] if parent is not None else q_id()
            d = _unit(j[t, child] - j[t, frm])
            if d is None:
                gseq[bone].append(gpar)
                continue
            if mode == "identity":
                gseq[bone].append(gpar)
                continue
            if mode == "minimal":  # zero local twist relative to parent
                local = q_between(e1r, q_mat(gpar).T @ d)
                gseq[bone].append(q_mul(gpar, local))
                continue
            if mode == "swivel":
                gseq[bone].append(q_between(e1r, d))
                continue
            if mode == "hinge":
                up_j, kn_j, lo_j = _HINGE_JOINTS[bone]
                key = (up_j, kn_j, lo_j)
                t_now = j[t, kn_j] - j[t, up_j]
                s_now = j[t, lo_j] - j[t, kn_j]
                cst = _HINGES.get(bone) or _HINGE_LOWER[bone][0]
                theta = _hinge_theta(t_now, s_now, cst[3])
                up_ref, lo_ref = _hinge_refs(cst, theta)
                if bone in _HINGES:
                    e1r, e2r = cst[0], up_ref
                else:
                    e1r, e2r = cst[1], lo_ref
                n_obs = _unit(np.cross(t_now, s_now))
                prev = n_sticky.get(key)
                raw = min(max((theta - 0.05) / 0.30, 0.0), 1.0)
                alpha = 0.35 * raw
                if n_obs is not None and prev is not None \
                        and float(n_obs @ prev) < 0:
                    n_obs = -n_obs      # plane-normal double-cover: track it
                if prev is None:
                    if raw < 0.9 or n_obs is None:
                        # limb still ~straight at clip start: the hinge twist
                        # is unobservable, but the arm DIRECTION is not —
                        # match it with zero local twist (the old gpar
                        # fallback dropped straight-arm elevation entirely)
                        local = q_between(e1r, q_mat(gpar).T @ d)
                        gseq[bone].append(q_mul(gpar, local))
                        continue
                    n_used = n_obs
                elif n_obs is None:
                    n_used = prev
                else:  # blend: trust the plane only once actually bent
                    nb = _unit(prev * (1 - alpha) + n_obs * alpha)
                    n_used = prev if nb is None else nb
                n_sticky[key] = n_used
                gseq[bone].append(_two_vector_quat(e1r, e2r, d, n_used))
                continue
            if mode == "clavicle":
                side = 1.0 if bone.startswith("left") else -1.0
                G_uc = q_mat(gseq["upperChest"][t])
                off = _C_L if side > 0 else _C_R
                anchor = j[t, 9] + G_uc @ off
                dd = _unit(j[t, 16 if side > 0 else 17] - anchor)
                if dd is not None:
                    d = dd
                # twist reference: the elbow hinge plane (never parallel to
                # d once the arm has any bend; the old G_uc @ Y ref was
                # degenerate when the arm swings through vertical)
                cst = _HINGES["leftUpperArm" if side > 0 else "rightUpperArm"]
                up_j, kn_j, lo_j = (13, 16, 18) if side > 0 else (14, 17, 19)
                theta_a = _hinge_theta(j[t, kn_j] - j[t, up_j],
                                       j[t, lo_j] - j[t, kn_j], cst[3])
                n_arm = n_sticky.get((up_j, kn_j, lo_j))
                if n_arm is not None and theta_a > 0.05:
                    e2r = _hinge_refs(cst, theta_a)[0]
                    e2c = n_arm
                else:  # arm straight: twist unobservable, keep rest twist
                    e2c = G_uc[:, 1]
            elif mode == "shoulder":  # upperChest: full torso frame
                e2c = _unit(j[t, 13] - j[t, 14])
            elif mode == "two_spine":  # twist reference: the hip line
                e2c = _unit(j[t, 1] - j[t, 2])
            elif mode == "two_chest":  # twist reference: the shoulder line
                e2c = _unit(j[t, 13] - j[t, 14])
            else:
                raise ValueError(mode)
            if e2c is None or not np.all(np.isfinite(e2c)):
                # degenerate reference: zero twist relative to rest
                e2r_arr = np.asarray(e2r)
                e2c = e2r_arr - d * float(e2r_arr @ d)
            gfit = _two_vector_quat(e1r, np.asarray(e2r), d, e2c)
            if mode == "clavicle":
                # anatomical clavicle rotation is small (~<30 deg); cap the
                # deviation from the chest so the arm bone absorbs the rest
                # through the parent-relative pass (whole chain stays exact)
                delta = q_mul(q_inv(gpar), gfit)
                ang = float(q_angle_deg(q_id(), delta))
                if ang > 28.0:
                    gfit = q_mul(gpar, q_slerp(q_id(), delta, 28.0 / ang))
            gseq[bone].append(gfit)

    # pass 2: global -> local relative to the VRM chain parent, then
    # sign-continuous + lightly smoothed over time
    out_rot: dict[str, np.ndarray] = {}
    for bone in TRACK_BONES:
        arr = np.stack(gseq[bone])
        parent = _LOCAL_PARENT[bone]
        if parent is not None:
            gp = np.stack(gseq[parent])
            arr = np.stack([q_mul(q_inv(gp[t]), arr[t]) for t in range(T)])
        arr = _continuity(arr)  # same hemisphere across time...
        if T >= 3:
            sm = arr.copy()
            idx = np.clip(np.arange(T)[:, None] + np.array([-2, -1, 0, 1, 2]),
                          0, T - 1)
            w = np.array([1.0, 4.0, 6.0, 4.0, 1.0]) / 16.0
            for i in range(1, T - 1):  # ...so weighted sum + renormalise is
                q = (arr[idx[i]] * w[:, None]).sum(axis=0)  # a valid small-
                sm[i] = q / np.linalg.norm(q)  # angle blend (5-tap binomial)
            arr = sm
        out_rot[bone] = arr

    if loop and T >= 5:  # crossfade the tail onto the start pose
        k = max(2, T // 8)
        for bone in TRACK_BONES:
            arr = out_rot[bone]
            for i in range(k):
                w = (i + 1) / (k + 1)
                arr[T - 1 - i] = q_slerp(arr[T - 1 - i], arr[0], w)

    hips_trans = j[:, 0] - REST_HIPS.copy()
    sole_y = j[:, [7, 8, 10, 11], 1].min(axis=1)
    # Round M4 airtime/drift cap: BEFORE the floor/toe clamps, squeeze the
    # root rise and lateral wander into the window-sized envelope (soft
    # knee, continuous velocity). Grounded in-place clips are untouched.
    hips_trans = cap_root_motion(hips_trans, sole_y, max_rise=max_rise,
                                 max_drift=max_drift)
    # per-frame floor clamp: the global percentile anchor still leaves brief
    # sub-floor frames (spin load, landing crouch) — lift hips so the lowest
    # foot never goes under the floor. Grounded clips see a zero offset.
    hips_trans[:, 1] += np.maximum(0.0, -sole_y)
    if loop and T >= 5:
        k = max(2, T // 8)
        for i in range(k):
            w = (i + 1) / (k + 1)
            hips_trans[T - 1 - i] = hips_trans[T - 1 - i] * (1 - w) + hips_trans[0] * w

    # anti-inversion guard (M1 contract gate): a rendered frame pair must
    # never move any bone's GLOBAL orientation more than 40 deg. MoMask
    # sometimes generates genuinely violent spans for 20 fps (spin/stretch);
    # extra 5-tap binomial passes on the local tracks until the global
    # worst clears the gate (quiet clips never enter the loop). Edge frames
    # are smoothed with clipped windows too — a spike at frame 0 would
    # otherwise survive untouched.
    for _ in range(10):
        worst = _worst_global_jump(out_rot, T)
        if worst <= 39.5:
            break
        for bone in out_rot:
            arr = out_rot[bone]
            if T < 3:
                continue
            idx = np.clip(np.arange(T)[:, None] + np.array([-2, -1, 0, 1, 2]),
                          0, T - 1)
            w = np.array([1.0, 4.0, 6.0, 4.0, 1.0]) / 16.0
            # two 5-tap passes per round: a sustained fast rotation (MoMask
            # spins burst at 60+ deg/frame) barely slows under a single
            # narrow kernel; the double pass spreads it enough to converge
            sm = (arr[idx] * w[None, :, None]).sum(axis=1)
            sm = sm / np.maximum(np.linalg.norm(sm, axis=1, keepdims=True), 1e-9)
            sm = (sm[idx] * w[None, :, None]).sum(axis=1)
            nrm = np.maximum(np.linalg.norm(sm, axis=1, keepdims=True), 1e-9)
            out_rot[bone] = sm / nrm

    # toe-sole floor clamp (Round M2): the joint-y clamp above cannot see a
    # pitched foot — a pointed toe puts the SOLE several cm under the toe
    # joint (MoMask spin load frames sank ~7 cm). FK the toe tips through
    # the emitted tracks exactly as the loader's hierarchy will and keep the
    # sole (toe node − 6 cm) never below −3 cm. Grounded clips are untouched.
    hips_trans[:, 1] += _sole_lift(out_rot, hips_trans, T)

    return {"times": times, "fps": fps, "duration": (T - 1) / fps,
            "rotations": out_rot, "hips_translation": hips_trans}


SOLE_BELOW_TOE = 0.06   # canonical: the toe node sits 6 cm above the sole
SOLE_FLOOR = -0.03      # contract (Round M2): sole must stay >= -3 cm


def _sole_lift(out_rot: dict, hips_trans: np.ndarray, T: int) -> np.ndarray:
    """Per-frame hip lift so the FK'd toe sole never drops below SOLE_FLOOR.
    Same hierarchy/offsets motion.vrma writes, so it predicts playback."""
    chains = {}
    for side in ("left", "right"):
        chain, n = [], f"{side}Toe"
        while n is not None:
            chain.append(n)
            n = REST_TREE[n][0]
        chains[side] = list(reversed(chain))
    lift = np.zeros(T)
    for t in range(T):
        g = {}
        for side in chains:
            for b in chains[side]:
                p = REST_TREE[b][0]
                local = out_rot[b][t] if b in out_rot else q_id()
                g[b] = local if p is None else q_mul(g[p], local)
        sole = np.inf
        for side, chain in chains.items():
            # hips_translation is relative to the canonical rest hips
            # (motion.vrma adds REST_HIPS back for the absolute track)
            pos = hips_trans[t].astype(float) + REST_HIPS.astype(float)
            for i, b in enumerate(chain):
                if i:  # child offsets live in the PARENT's frame (identity
                    pos = pos + q_mat(g[chain[i - 1]]) @ np.asarray(
                        REST_TREE[b][1], float)  # rest rotations, like vrma.py
            sole = min(sole, pos[1] - SOLE_BELOW_TOE)
        if sole < SOLE_FLOOR:
            lift[t] = SOLE_FLOOR - sole
    return lift


def _worst_global_jump(rotations: dict[str, np.ndarray], T: int) -> float:
    """Max GLOBAL (FK-composited) bone rotation between adjacent frames."""
    worst, g = 0.0, {}
    for bone in REST_TREE:
        q = rotations.get(bone)
        if q is None or T < 2:
            continue
        parent = REST_TREE[bone][0]
        gq = q if parent is None else np.stack(
            [q_mul(g[parent][t], q[t]) for t in range(T)])
        g[bone] = gq
        for t in range(T - 1):
            worst = max(worst, q_angle_deg(gq[t], gq[t + 1]))
    return worst


def fk_pose(bone_local_quats: dict[str, np.ndarray],
            hips_offset: np.ndarray | None = None,
            return_world: bool = False):
    """Forward kinematics for the canonical skeleton: rest-relative LOCAL
    bone quats (+ optional hips node offset) -> (22, 3) HumanML3D-layout
    joint positions. The exact inverse of the frame construction in
    joints_to_tracks, so unit tests can round-trip through it."""
    j = np.zeros((22, 3))
    world_rot: dict[str, np.ndarray] = {}
    local_rot: dict[str, np.ndarray] = {}
    for bone, (parent, local) in REST_TREE.items():  # parents listed first
        q = bone_local_quats.get(bone)
        local_rot[bone] = np.eye(3) if q is None else q_mat(q)
        if parent is None:
            world_rot[bone] = local_rot[bone]
            continue
        world_rot[bone] = world_rot[parent] @ local_rot[bone]
        pos = joint_world(bone, local_rot)
        j[_JOINT_OF_NODE[bone]] = pos
    j[0] = joint_world("hips", local_rot)
    # hand tips: just beyond the wrist along the (rotated) arm axis
    j[20] = joint_world("leftHand", local_rot) \
        + world_rot["leftHand"] @ np.array([0.10, 0.0, 0.0])
    j[21] = joint_world("rightHand", local_rot) \
        + world_rot["rightHand"] @ np.array([-0.10, 0.0, 0.0])
    if hips_offset is not None:
        j += np.asarray(hips_offset, dtype=np.float64)
    return (j, world_rot) if return_world else j


# which HumanML3D joint index holds each canonical VRM NODE position
_JOINT_OF_NODE = {
    "hips": 0, "spine": 3, "chest": 6, "upperChest": 9, "neck": 12, "head": 15,
    "leftShoulder": 13, "leftUpperArm": 13, "leftLowerArm": 16, "leftHand": 18,
    "leftUpperLeg": 1, "leftLowerLeg": 4, "leftFoot": 7, "leftToe": 10,
    "rightShoulder": 14, "rightUpperArm": 14, "rightLowerArm": 17, "rightHand": 19,
    "rightUpperLeg": 2, "rightLowerLeg": 5, "rightFoot": 8, "rightToe": 11,
}


def joint_world(bone: str, world_rot: dict[str, np.ndarray]) -> np.ndarray:
    """Node world position = sum over the chain of parent-rotated offsets
    (standard FK: a node's offset is rotated by its PARENT world rotation)."""
    pos = np.zeros(3)
    chain = []
    b = bone
    while b is not None:
        chain.append(b)
        b = REST_TREE[b][0]
    rot = np.eye(3)
    for b in reversed(chain):
        pos = pos + rot @ np.asarray(REST_TREE[b][1])
        if b in world_rot:
            rot = rot @ world_rot[b]
    return pos


def _continuity(qs: np.ndarray) -> np.ndarray:
    """Flip quaternion signs so consecutive frames stay on the same
    hemisphere (no double-cover jumps)."""
    out = qs.copy()
    for i in range(1, len(out)):
        if float(out[i] @ out[i - 1]) < 0:
            out[i] = -out[i]
    return out
