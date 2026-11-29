"""Pick the shipping threshold per persona from sweep_heads.py score dumps.

Decision rule (A7b): the LOWEST threshold in [--lo, --hi] on a --step grid that
keeps validation false accepts <= --max-fa per hour AND leaves every
adversarial clip (augmented and clean domains) below the threshold.  Recall at
the chosen threshold is reported for every recall dir (augmented + clean).
If no threshold qualifies, ship=False and the persona keeps the text gate.

False accepts = events/hour over the published validation features using
openWakeWord's event model (>= --persistence consecutive windows over thr,
then a --refractory-s refractory) — identical to score_heads.event_count
(duplicated here so this script runs anywhere with just numpy).

  python3 pick_threshold.py reports/scores/*.npz --out reports/thresholds.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROW_HOP_S = 0.072
VAL_HOURS = 11.3


def event_count(over: np.ndarray, hop_s: float, persistence: int,
                refractory_s: float) -> int:
    events, i, n = 0, 0, len(over)
    while i < n:
        if over[i:i + persistence].all() and persistence > 0:
            events += 1
            i += persistence + int(refractory_s / hop_s)
        else:
            i += 1
    return events


def pick(npz_path: Path, grid, max_fa: float, persistence: int,
         refractory_s: float) -> dict:
    meta = json.loads(npz_path.with_suffix(".json").read_text())
    with np.load(npz_path) as z:
        store = {k: z[k] for k in z.files}
    if "val" not in store:
        raise SystemExit(f"{npz_path}: no 'val' scores — run sweep_heads with --val-features")
    val = store["val"].astype(np.float32)

    recall_keys = sorted(k for k in store if k.startswith(("aug__", "clean__")))
    adv_keys = sorted(k for k in store if k.startswith(("adv_aug__", "adv_clean__")))

    sweep = []
    chosen = None
    for thr in grid:
        fa = event_count(val >= thr, ROW_HOP_S, persistence, refractory_s) / VAL_HOURS
        adv_bad = {k: float(store[k].max()) for k in adv_keys if store[k].max() >= thr}
        row = {
            "threshold": round(float(thr), 4),
            "val_false_accepts_per_hour": round(fa, 3),
            "adversarial_violations": adv_bad,
            "recall": {k: round(float((store[k] >= thr).mean()), 4) for k in recall_keys},
        }
        sweep.append(row)
        if chosen is None and fa <= max_fa and not adv_bad:
            chosen = row
    return {
        "persona": meta["persona"],
        "head": meta["head"],
        "head_sha256": meta["head_sha256"],
        "ship": chosen is not None,
        "threshold": chosen["threshold"] if chosen else None,
        "at_threshold": chosen,
        "recall_at_default_0.5": {k: round(float((store[k] >= 0.5).mean()), 4)
                                  for k in recall_keys},
        "adversarial_max": {k: round(float(store[k].max()), 4) for k in adv_keys},
        "sweep": sweep,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("npz", nargs="+")
    ap.add_argument("--lo", type=float, default=0.30)
    ap.add_argument("--hi", type=float, default=0.70)
    ap.add_argument("--step", type=float, default=0.025)
    ap.add_argument("--max-fa", type=float, default=0.5)
    ap.add_argument("--persistence", type=int, default=2)
    ap.add_argument("--refractory-s", type=float, default=1.5)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    n = int(round((args.hi - args.lo) / args.step)) + 1
    grid = [args.lo + i * args.step for i in range(n)]
    results = [pick(Path(p), grid, args.max_fa, args.persistence, args.refractory_s)
               for p in args.npz]
    text = json.dumps(results, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
