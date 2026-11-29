"""Dump per-persona head score distributions so the A7b threshold can be
picked honestly (one scoring pass, then pick_threshold.py sweeps [0.3, 0.7]).

The exported head's final layer is nn.Sigmoid() — every score stored here is
already a probability in [0, 1]; thresholds compare against it directly.

Stores an .npz with, per label:
  aug__<label>    per-clip max score, clip passed through the openWakeWord
                  training-domain augment pipeline (held-out voices recall)
  clean__<label>  same clips scored RAW (no augmentation) — closer to a quiet
                  room on the device mic
  adv_aug__<label> / adv_clean__<label>   adversarial near-names, both domains
  val             per-window score over the published validation features
                  (~11.3 h), float16, stride 1 row — FA/h comes from
                  pick_threshold.py running score_heads.event_count over it

Run inside the training venv on the GPU box (CPU-only inference, nice'd):
  nice -n 19 venv/bin/python tools/sweep_heads.py --head models/asuka/hey_asuka.onnx \
    --persona asuka --melspec frontend/melspectrogram.onnx \
    --embedding frontend/embedding_model.onnx --oww-repo repos/openWakeWord \
    --bg-dir data/audioset_16k --rir-dir data/mit_rirs \
    --recall-dir piper_heldout=models/asuka/hey_asuka/positive_test \
    --recall-dir own_voice_hub=models/asuka/hey_asuka/positive_test_hubvoice \
    --clean-recall-dir piper_heldout=... (same dirs) \
    --adversarial-dir adv=eval/adversarial/asuka --clean-adversarial-dir adv=... \
    --val-features data/validation_set_features.npy --out reports/scores/asuka.npz
Merging: existing keys in --out are kept unless recomputed in this run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import scipy.io.wavfile as wav

from score_heads import (ROW_HOP_S, VAL_HOURS, HeadScorer, set_seed)


def read_wav_f32(p: str) -> np.ndarray:
    sr, dat = wav.read(p)
    return dat.astype(np.float32) / (32768.0 if dat.dtype == np.int16 else 1.0)


def pad_to(x: np.ndarray, n: int) -> np.ndarray:
    if len(x) >= n:
        return x[:n]
    return np.pad(x, (0, n - len(x)))


LEAD_S = 1.5  # silence prepended before the clip — the device mic streams the
              # phrase at arbitrary offsets; the head is alignment-sensitive, so
              # a bare 2 s window is NOT how detection happens on device.


def score_clip_stream_max(scorer, signals: np.ndarray) -> np.ndarray:
    """(N, L) float/int16 signals (lead-in + clip) -> max head prob over all
    stride-1 windows per signal — what the sliding-window detector can fire on."""
    emb = np.asarray(scorer.feat.embed_clips(scorer._i16(signals)))
    w = scorer.window
    out = np.zeros(len(signals), np.float32)
    for i, e in enumerate(emb):
        if len(e) < w:
            e = np.pad(e, ((0, w - len(e)), (0, 0)))
        wins = np.stack([e[j:j + w] for j in range(len(e) - w + 1)])
        out[i] = float(scorer.scores(np.ascontiguousarray(wins)).max())
    return out


def _pad_batch(b: np.ndarray, total_length: int) -> np.ndarray:
    b = np.asarray(b)
    if b.dtype == np.int16:  # augment yields int16 — keep the scale sane
        b = b.astype(np.float32) / 32767.0
    b = b.astype(np.float32)
    if b.shape[1] != total_length:
        z = np.zeros((len(b), total_length), dtype=np.float32)
        z[:, :b.shape[1]] = b[:, :total_length]
        b = z
    return b


def score_dir_device(scorer, augment_clips, d: Path, total_length: int,
                     bg, rir, seed: int, variants: int = 2) -> np.ndarray:
    """Max-stream score per clip. With augment_clips given, the clip goes
    through the training-domain augmentor `variants` times and the per-clip
    best is kept (augmented domain); without, the raw clip is scored (clean
    domain, i.e. a quiet room)."""
    paths = dir_paths(d)
    lead = int(LEAD_S * 16000)
    index = {p: i for i, p in enumerate(paths)}
    best = np.full(len(paths), -1.0, np.float32)
    if augment_clips:
        for v in range(variants):
            set_seed(seed + 1000 * v)
            for batch_paths, b in aug_batches_aligned(
                    augment_clips, paths, total_length, bg, rir):
                sig = np.concatenate(
                    [np.zeros((len(b), lead), np.float32), b], axis=1)
                s = score_clip_stream_max(scorer, sig)
                for j, p in enumerate(batch_paths):
                    i = index[p]
                    best[i] = max(best[i], float(s[j]))
    else:
        for i0 in range(0, len(paths), 64):
            chunk = paths[i0:i0 + 64]
            clips = np.stack([pad_to(read_wav_f32(p), total_length)
                              for p in chunk])
            sig = np.concatenate(
                [np.zeros((len(chunk), lead), np.float32), clips], axis=1)
            best[i0:i0 + len(chunk)] = score_clip_stream_max(scorer, sig)
    return best


def aug_batches_aligned(augment_clips, paths, total_length, bg, rir,
                        batch_size=16):
    """Yield (batch_paths, batch_audio float32) following augment_clips' own
    in-order batching."""
    gen = augment_clips(paths, total_length=total_length, batch_size=batch_size,
                        background_clip_paths=bg, RIR_paths=rir)
    i = 0
    for batch in gen:
        b = _pad_batch(batch, total_length)
        yield paths[i:i + len(b)], b
        i += len(b)


def dir_paths(d: Path) -> list[str]:
    return sorted(str(p) for p in d.glob("*.wav"))


def score_val(scorer, npy_path: str, chunk: int = 8192) -> np.ndarray:
    """Per-window head prob over the published validation features (stride 1 row)."""
    rows = np.load(npy_path, mmap_mode="r")
    w = scorer.window
    n = len(rows)
    out = np.zeros(max(0, n - w + 1), np.float32)
    for i in range(0, len(out), chunk):
        idx = np.arange(i, min(i + chunk, len(out)))
        windows = np.stack([np.asarray(rows[j:j + w]) for j in idx])
        out[i:i + len(idx)] = scorer.scores(windows.astype(np.float32))
    return out


def dirs(specs):
    for spec in specs:
        label, _, d = spec.partition("=")
        yield label, Path(d)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--head", required=True)
    ap.add_argument("--persona", required=True)
    ap.add_argument("--melspec", required=True)
    ap.add_argument("--embedding", required=True)
    ap.add_argument("--oww-repo", required=True)
    ap.add_argument("--bg-dir", default=None)
    ap.add_argument("--rir-dir", default=None)
    ap.add_argument("--total-length", type=int, default=32000)
    ap.add_argument("--variants", type=int, default=2,
                    help="augmented variants per clip, per-clip max kept")
    ap.add_argument("--recall-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--clean-recall-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--adversarial-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--clean-adversarial-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--val-features", default=None)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    sys.path.insert(0, args.oww_repo)
    from openwakeword.data import augment_clips
    bg = [str(p) for p in Path(args.bg_dir).glob("*.wav")] if args.bg_dir else []
    rir = [str(p) for p in Path(args.rir_dir).glob("*.wav")] if args.rir_dir else []

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    store: dict[str, np.ndarray] = {}
    if out_path.exists():
        with np.load(out_path) as z:
            store.update({k: z[k] for k in z.files})

    set_seed(args.seed)
    scorer = HeadScorer(args.head, args.melspec, args.embedding)

    def run(label_specs, prefix, augment: bool):
        for label, d in dirs(label_specs):
            key = f"{prefix}{label}"
            if not d.is_dir() or not dir_paths(d):
                print(f"WARN missing dir for {key}: {d}", file=sys.stderr)
                continue
            if augment:
                arr = score_dir_device(scorer, augment_clips, d,
                                       args.total_length, bg, rir,
                                       args.seed, variants=args.variants)
            else:
                arr = score_dir_device(scorer, None, d, args.total_length,
                                       bg, rir, args.seed)
            store[key] = arr
            print(f"{key}: {len(arr)} clips, max={arr.max():.4f}, "
                  f"median={np.median(arr):.4f}", flush=True)

    run(args.recall_dir, "aug__", True)
    run(args.clean_recall_dir, "clean__", False)
    run(args.adversarial_dir, "adv_aug__", True)
    run(args.clean_adversarial_dir, "adv_clean__", False)

    if args.val_features:
        v = score_val(scorer, args.val_features)
        store["val"] = v.astype(np.float16)
        print(f"val: {len(v)} windows (~{VAL_HOURS} h), max={v.max():.4f}", flush=True)

    np.savez_compressed(out_path, **store)
    meta = {
        "persona": args.persona,
        "head_sha256": hashlib.sha256(Path(args.head).read_bytes()).hexdigest(),
        "head": args.head,
        "row_hop_s": ROW_HOP_S,
        "val_hours_assumed": VAL_HOURS,
        "keys": {k: int(len(v)) for k, v in store.items()},
    }
    out_path.with_suffix(".json").write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
