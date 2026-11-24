#!/usr/bin/env python3
"""Contact sheet for the dance-to-music acceptance captures (docs/DANCE.md).

Reads a ROOT dir whose subdirs are one capture_frames.py run each, named
`<rig>__<move>` (pinned full-intensity moves), `<rig>__gentle` (speaking
phase) or `<rig>__<move>__side` (orbit side view). One ROW per run:

  column 0  REST tile — a frame whose danceQA says the groove is off
  columns 1+  the pinned frame ON the beat-phase targets 0/.25/.5/.75
              (whichever captured frame sits closest to each phase), plus
              the earliest on-air frame — so every move's row shows its
              extremes, not just a random dwell sample.

Each tile carries the gate columns (head travel % of standing height,
hips dip, foot drift, torso/face/hand clearances, NDC margin) so a human
reviewer sees the same numbers the harness gated on. Tiles stay at native
resolution (>= 300 px tall for the 1560x537 capture canvas).

Usage: python client/tools/dance_sheet.py <root> <out.png> [--rig NAME]
"""
import argparse
import json
import math
from pathlib import Path

from PIL import Image, ImageDraw

PHASES = [0.0, 0.25, 0.5, 0.75]
LABEL_H = 96   # 3 D1 lines + 1 D2 line (blank when the frame predates D2 QA)


def load_frames(d: Path):
    frames = []
    for j in sorted(d.glob("*.json")):
        png = j.with_suffix(".png")
        if not png.exists():
            continue
        try:
            qa = (json.loads(j.read_text()).get("metrics") or {}).get("danceQA")
        except (json.JSONDecodeError, OSError):
            continue
        if qa:
            frames.append((j, png, qa))
    return frames


def pick(frames):
    """(rest, [dance frames in beat order, phases first]) for one run dir."""
    rests = [f for f in frames if not f[2].get("on")]
    live = [f for f in frames if f[2].get("on") and (f[2].get("weight") or 0) > 0.9
            and not f[2].get("busy")]
    if not live:      # gentle row keeps weight ~0.35 frames
        live = [f for f in frames if f[2].get("on") and not f[2].get("busy")]
    chosen, used = [], set()
    for ph in PHASES:
        best, bd = None, 9.9
        for f in live:
            b = f[2].get("beat") or 0.0
            frac = b - math.floor(b)
            d = min(abs(frac - ph), 1.0 - abs(frac - ph))
            if id(f) not in used and d < bd:
                best, bd = f, d
        if best:
            chosen.append(best)
            used.add(id(best))
    for f in sorted(live, key=lambda x: x[2].get("beat") or 0.0):
        if id(f) not in used:
            chosen.insert(1 if chosen else 0, f)
            used.add(id(f))
            break
    return (rests[-1] if rests else None), chosen


def tile_for(f):
    src = Image.open(f[1]).convert("RGB")
    im = Image.new("RGB", (src.width, src.height + LABEL_H), (12, 12, 18))
    im.paste(src, (0, LABEL_H))
    png, qa = f[1], f[2]
    a = qa.get("angles") or {}
    def mag(k):
        v = a.get(k) or [0, 0, 0]
        return math.sqrt(sum(x * x for x in v))
    tc = [h.get("torsoClearM") for h in (qa.get("hands") or {}).values()
          if h and h.get("torsoClearM") is not None]
    fc = [h.get("faceClearNdc") for h in (qa.get("hands") or {}).values()
          if h and h.get("faceClearNdc") is not None]
    drift = max(((x or {}).get("driftM") or 0.0)
                for x in (qa.get("feet") or {}).values() or [{}])
    nd = qa.get("ndcMarkers") or {}
    ndc = min([1 - max(abs(v[0]), abs(v[1])) for v in nd.values() if v] or [float("nan")])
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, im.width, LABEL_H], fill=(12, 12, 18))
    d2 = qa.get("d2") or {}
    d2s = (d2.get("sides") or {})
    d2ln = ""
    if d2s:
        def s2(side, k):
            return (d2s.get(side) or {}).get(k)
        d2ln = (f"D2 lat=({s2('left', 'latHeadW')},{s2('right', 'latHeadW')})hw "
                f"elbow=({s2('left', 'elbowBendDeg')},{s2('right', 'elbowBendDeg')})° "
                f"gap={d2.get('handGapHeadW')}hw "
                f"knee=({s2('left', 'kneeBendDeg')},{s2('right', 'kneeBendDeg')})° "
                f"heel=({s2('left', 'heelLiftM')},{s2('right', 'heelLiftM')})m "
                f"toe=({s2('left', 'toeDriftM')},{s2('right', 'toeDriftM')})m "
                f"fingers={d2.get('fingerBones')}")
    lines = [
        f"{png.name.split('-t')[1][:6] if '-t' in png.name else png.name}  "
        f"move={qa.get('move')}{'(pin)' if qa.get('forcedMove') else ''} "
        f"w={qa.get('weight')} beat={qa.get('beat')}",
        f"headTravel={qa.get('headTravelPct')}%/Y{qa.get('headTravelYPct')}% "
        f"hipsY={qa.get('hipsY')} drift={drift * 100:.1f}cm ndcM={ndc:.2f}",
        f"torsoClr={min(tc) if tc else 'n/a'} faceClr={min(fc) if fc else 'n/a'} "
        f"gap={qa.get('handGapM')} arm=({mag('leftUpperArm'):.2f},"
        f"{mag('leftLowerArm'):.2f}) status={qa.get('status')}",
        d2ln,
    ]
    for i, ln in enumerate(lines):
        d.text((6, 4 + i * 22), ln, fill=(120, 230, 160))
    return im


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("out")
    ap.add_argument("--rig", default=None, help="only rows for this rig prefix")
    args = ap.parse_args()
    root = Path(args.root)
    runs = sorted(p for p in root.iterdir() if p.is_dir() and load_frames(p))
    if args.rig:
        runs = [p for p in runs if p.name.startswith(args.rig + "__")]
    rows = []
    for p in runs:
        frames = load_frames(p)
        rest, chosen = pick(frames)
        cells = ([tile_for(rest)] if rest else []) + [tile_for(f) for f in chosen]
        rows.append((p.name, cells))
    if not rows:
        raise SystemExit(f"no runs with danceQA frames under {root}")
    w = max(c.width for _, cs in rows for c in cs) + 8
    h = max(c.height for _, cs in rows for c in cs) + LABEL_H + 8
    cols = max(len(cs) for _, cs in rows)
    sheet = Image.new("RGB", (w * cols + 8, h * len(rows) + 8), (8, 8, 12))
    d = ImageDraw.Draw(sheet)
    for r, (name, cells) in enumerate(rows):
        for c, im in enumerate(cells):
            sheet.paste(im, (8 + c * w, 8 + r * h))
        d.text((10, 8 + r * h + 2), name, fill=(255, 210, 90))
    sheet.save(args.out)
    print(f"[dance-sheet] {args.out} rows={len(rows)} "
          f"({', '.join(n for n, _ in rows)}) size={sheet.width}x{sheet.height}")


if __name__ == "__main__":
    main()
