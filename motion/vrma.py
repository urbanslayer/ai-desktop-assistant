"""VRMA writer: humanoid animation tracks -> binary glTF with
VRMC_vrm_animation 1.0 (the format the page's @pixiv/three-vrm-animation
VRMAnimationLoaderPlugin + createVRMAnimationClip play on any VRM rig).

Authored exactly like VRoid Hub's VRMAs: a canonical VRM T-pose node
hierarchy (all node rotations identity, translations = the human skeleton
proportions from motion.retarget.REST_TREE) plus one glTF animation whose
rotation channels carry the per-bone rest-relative LOCAL quaternions
(xyzw) and whose hips translation channel carries the ABSOLUTE hips
position in that rest space (REST_HIPS + offset). The rotation mapping is
`parentWorldRest * q * boneWorldRest^-1` — on this all-identity hierarchy
that is the identity, so playback on VRM0 and VRM1 rigs both work. The
loader, however, maps hips translation straight onto the rig bone:
`track.values = sample * (rigRestHipsY / vrmaRestHipsY)` then drives the
rig's normalized hips `.position` with it — an offset-from-rest convention
leaves the avatar crouched ~rest-hips below the floor (M1 capture proof,
2026-11-19: headWorld y 0.82 vs 1.386 rest), so absolute it is.

Pure numpy + stdlib (no torch), unit-tested from the root pytest suite.
"""
from __future__ import annotations

import base64
import json
import struct

import numpy as np

from . import retarget

GLB_MAGIC = 0x46546C67  # 'glTF'
JSON_CHUNK = 0x4E4F534A
BIN_CHUNK = 0x004E4942


def _pad(buf: bytes, align: int = 4, byte: bytes = b"\x00") -> bytes:
    rem = len(buf) % align
    return buf + byte * ((align - rem) % align)


def write_vrma(tracks: dict, name: str = "motion", loop: bool = False) -> bytes:
    """tracks: the dict from retarget.joints_to_tracks -> .vrma (GLB) bytes."""
    times = np.asarray(tracks["times"], dtype=np.float32)
    rots = {b: np.asarray(q, dtype=np.float32)
            for b, q in tracks["rotations"].items()}
    hips_t = np.asarray(tracks["hips_translation"], dtype=np.float32)
    # retarget hands out OFFSETS from the canonical rest hips; the glTF
    # channel must be the ABSOLUTE rest-space position (loader maps it 1:1
    # onto the rig hips, scaled — see module docstring).
    hips_t = hips_t + retarget.REST_HIPS.astype(np.float32)
    if len(times) < 2:
        raise ValueError("need at least two keyframes")
    for bone, q in rots.items():
        qn = np.linalg.norm(q, axis=1)
        if np.any(np.abs(qn - 1.0) > 1e-3):  # normalise in place, cheap
            rots[bone] = q / qn[:, None]

    # ── node hierarchy (canonical rest; rotations identity) ───────────────
    bone_index = {bone: i for i, bone in enumerate(retarget.REST_TREE)}
    nodes: list[dict] = []
    for bone, (parent, local) in retarget.REST_TREE.items():
        node = {"name": bone, "translation": [float(v) for v in local]}
        nodes.append(node)
    for bone, (parent, _local) in retarget.REST_TREE.items():
        if parent is not None:
            nodes[bone_index[parent]].setdefault("children", []).append(bone_index[bone])
    root_node = bone_index["hips"]

    # ── binary buffer: times, rotation values, hips translations ─────────
    blobs: list[tuple[str, bytes, str]] = []  # (kind, bytes, componentType)
    accessors: list[dict] = []
    buffer_views: list[dict] = []
    bin_data = b""

    def add_view(data: bytes) -> int:
        nonlocal bin_data
        pad = (-len(bin_data)) % 4
        bin_data += b"\x00" * pad
        idx = len(buffer_views)
        buffer_views.append({"buffer": 0, "byteOffset": len(bin_data),
                             "byteLength": len(data)})
        bin_data += data
        return idx

    def add_times(t: np.ndarray) -> int:
        n = len(t)
        view = add_view(np.ascontiguousarray(t).tobytes())
        accessors.append({"bufferView": view, "byteOffset": 0, "componentType": 5126,
                          "count": n, "type": "SCALAR",
                          "min": [float(t.min())], "max": [float(t.max())]})
        return len(accessors) - 1

    def add_vec4_track(q: np.ndarray) -> int:
        n = len(q)
        view = add_view(np.ascontiguousarray(q).tobytes())
        accessors.append({"bufferView": view, "byteOffset": 0, "componentType": 5126,
                          "count": n, "type": "VEC4"})
        return len(accessors) - 1

    def add_vec3_track(v: np.ndarray) -> int:
        n = len(v)
        view = add_view(np.ascontiguousarray(v).tobytes())
        accessors.append({"bufferView": view, "byteOffset": 0, "componentType": 5126,
                          "count": n, "type": "VEC3"})
        return len(accessors) - 1

    channels: list[dict] = []
    samplers: list[dict] = []

    def add_channel(bone: str, path: str, input_idx: int, output_idx: int) -> None:
        samplers.append({"input": input_idx, "output": output_idx,
                         "interpolation": "LINEAR"})
        channels.append({"target": {"node": bone_index[bone], "path": path},
                         "sampler": len(samplers) - 1})

    # hips: translation + rotation first, then every other bone rotation —
    # GLTFLoader emits clip tracks in channel order, and the VRMA loader
    # pairs channels[i] <-> tracks[i], so any order is fine, but stable.
    t_idx = add_times(times)
    add_channel("hips", "translation", t_idx, add_vec3_track(hips_t))
    for bone in retarget.REST_TREE:  # deterministic, hierarchy order
        q = rots.get(bone)
        if q is None:
            continue
        add_channel(bone, "rotation", t_idx, add_vec4_track(q))

    bin_data = _pad(bin_data)

    # ── glTF document ─────────────────────────────────────────────────────
    human_bones = {bone: {"node": bone_index[bone]} for bone in retarget.REST_TREE}
    gltf = {
        "asset": {"version": "2.0", "generator": "riko-motion (MoMask)"},
        "extensionsUsed": ["VRMC_vrm_animation"],
        "extensions": {
            "VRMC_vrm_animation": {
                "specVersion": "1.0",
                "humanoid": {"humanBones": human_bones},
            },
        },
        "scene": 0,
        "scenes": [{"nodes": [root_node], "name": "VRMA"}],
        "nodes": nodes,
        "animations": [{
            "name": name,
            "channels": channels,
            "samplers": samplers,
        }],
        "accessors": accessors,
        "bufferViews": buffer_views,
        "buffers": [{"byteLength": len(bin_data)}],
        # loop lives here; the vendored three-vrm-animation 3.5.5 loader
        # does not surface it on VRMAnimation yet (see motion/README.md)
        "extras": {"loop": bool(loop)},
    }

    json_bytes = _pad(json.dumps(gltf, separators=(",", ":")).encode("utf-8"),
                      align=4, byte=b" ")
    out = bytearray()
    total = 12 + 8 + len(json_bytes) + 8 + len(bin_data)
    out += struct.pack("<III", GLB_MAGIC, 2, total)
    out += struct.pack("<II", len(json_bytes), JSON_CHUNK) + json_bytes
    out += struct.pack("<II", len(bin_data), BIN_CHUNK) + bin_data
    return bytes(out)


def b64(vrma_bytes: bytes) -> str:
    return base64.b64encode(vrma_bytes).decode("ascii")
