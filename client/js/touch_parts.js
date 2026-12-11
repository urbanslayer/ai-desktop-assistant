// Head hit geometry shared by the page's bbox parts (computeParts in
// index.html) and the pick.js head capsule: the VISIBLE head, not just the
// skull-bone box.
//
// Live bug 2026-12: parts.head was a cube centred on the head BONE (which
// sits at the skull base), so the upper head, hair and hat — where people
// pat — fell outside every limb rect and desktop.py's press arbiter turned
// the press into a window drag (startSystemMove) before the page saw it.
// The rect (and the capsule) must therefore span from the chin up to the
// visible skull/hair/hat top, using the SAME measure the bubble/framing
// code already uses (index.html skullTopY rule):
//
//   visible top = head bone y + 0.62*headLen + hairPad
//   hairPad     = max(0, rig.bboxTop - rig.headTop)   (rest-pose hair/hat)
//
// Pure maths, no three.js / DOM: point/box in world metres, out plain
// numbers. Unit-tested with a fake rig in touch_parts.test.js.
export const HEAD_HALF_W = 0.65;  // * headLen: half-width, covers hair sides
export const HEAD_TOP = 0.62;     // * headLen above bone: skull top (rig.headTop rule)
export const HEAD_CHIN = 0.50;    // * headLen below bone: chin (index.html chinY rule)
export const HEAD_PAD = 0.08;     // m hair/hat pad when bboxTop-headTop is unavailable

/**
 * Hair/hat pad above the skull top, in metres. Prefers the rig's measured
 * rest-pose padding (bboxTop - headTop, the same measure the bubble band
 * uses); falls back to HEAD_PAD when the rig has no usable geometry
 * (procedural test rigs, sparse VRM exports) or is missing entirely.
 */
export function headHatPad(rig) {
  if (!rig) return HEAD_PAD;
  const bt = rig.bboxTop, ht = rig.headTop;
  if (Number.isFinite(bt) && Number.isFinite(ht) && bt - ht > 0) return bt - ht;
  return HEAD_PAD;
}

/**
 * Axis-aligned world box of the visible head around the head bone's world
 * position `p` ({x, y, z}). Returns {x0, x1, y0, y1, z0, z1} or null when
 * `p` is missing. Bone-based only, so it stays correct while she hangs or
 * swings (the caller projects the corners each frame).
 */
export function headBox(p, headLen, rig = null) {
  if (!p) return null;
  const hl = headLen > 0 ? headLen : 0.12;
  const hw = HEAD_HALF_W * hl;
  return {
    x0: p.x - hw, x1: p.x + hw,
    y0: p.y - HEAD_CHIN * hl,
    y1: p.y + HEAD_TOP * hl + headHatPad(rig),
    z0: p.z - hw, z1: p.z + hw,
  };
}

/**
 * The 8 world-space corners of headBox(), for the page's _rectOf()
 * projection (same corner set as the old _boxAround call). [] when p is null.
 */
export function headCorners(p, headLen, rig = null) {
  const b = headBox(p, headLen, rig);
  if (!b) return [];
  const pts = [];
  for (const x of [b.x0, b.x1])
    for (const y of [b.y0, b.y1])
      for (const z of [b.z0, b.z1]) pts.push([x, y, z]);
  return pts;
}