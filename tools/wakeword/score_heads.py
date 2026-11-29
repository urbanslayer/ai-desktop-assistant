"""Evaluate trained openWakeWord heads (the openWakeWord way + real hub TTS).

Runs inside the training venv (needs numpy, onnxruntime, audiomentations; the
pinned openWakeWord repo must be importable for the *training-domain* augment
pipeline).  The exported head's final layer is nn.Sigmoid(), so every score
below is already a probability in [0, 1]; the head's own training metrics (and
the Android runtime, A7a) compare it directly against the threshold — NO extra
sigmoid (an extra sigmoid collapses everything to ~0.5 — measured).

Eval clips are scored in the SAME domain they were trained in: every clip is
passed through openwakeword.data.augment_clips (background noise, RIR, gain,
EQ, pitch, distortion at the recipe probabilities) before feature extraction.
Long "filler" audio is split into 2 s segments (1 s hop) and each segment is
augmented independently — this mirrors the published validation features, which
are also augmented windows of real audio.

Metrics written to a JSON report:
  recall@thr           — per --recall-dir: a clip is detected when its single
                         post-augmentation 32000-sample window scores >= thr
  false_accepts        — per --fp-dir: events/hour over segment audio
                         (>= persistence consecutive segments over thr, then a
                         refractory window)
  adversarial          — max head score over augmented adversarial clips (must be <thr)
  validation           — published validation features (N,16,96 windows):
                         frames >= thr per hour (11.3 h assumption, same as
                         train.py) + event/hour with refractory
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort

ROW_HOP_S = 0.072          # embedding rows advance ~1152 samples (fit: 25088->10, 32000->16)
VAL_HOURS = 11.3           # train.py assumes 11.3 h for the published val features


def set_seed(seed: int) -> None:
    np.random.seed(seed)
    random.seed(seed)
    try:  # augment_clips runs on torch_audiomentations — its RNG must be pinned too
        import torch
        torch.manual_seed(seed)
    except Exception:
        pass


class HeadScorer:
    def __init__(self, head_path: str, melspec_path: str, embedding_path: str):
        self.head = ort.InferenceSession(head_path, providers=["CPUExecutionProvider"])
        self.head_in = self.head.get_inputs()[0].name
        shp = self.head.get_inputs()[0].shape  # (batch, window, 96)
        self.static_batch = shp[0] == 1
        self.window = int(shp[1] if self.static_batch else shp[0])
        from openwakeword.utils import AudioFeatures  # pinned repo on sys.path
        self.feat = AudioFeatures(melspec_model_path=melspec_path,
                                  embedding_model_path=embedding_path,
                                  inference_framework="onnx", device="cpu", ncpu=4)

    def scores(self, windows: np.ndarray) -> np.ndarray:
        """windows: (N, window, 96) -> head probability per window."""
        out = []
        step = 4096 if not self.static_batch else 1
        for i in range(0, len(windows), step):
            chunk = windows[i:i + step].astype(np.float32)
            if self.static_batch:
                out.extend(float(self.head.run(None, {self.head_in: chunk[k:k + 1]})[0].ravel()[0])
                           for k in range(len(chunk)))
            else:
                out.extend(np.asarray(
                    self.head.run(None, {self.head_in: chunk})[0]).ravel().tolist())
        return np.asarray(out, dtype=np.float32)

    @staticmethod
    def _i16(x: np.ndarray) -> np.ndarray:
        if x.dtype == np.int16:
            return x
        return (np.clip(x, -1.0, 1.0) * 32767).astype(np.int16)

    def score_audio(self, clips: np.ndarray) -> np.ndarray:
        """clips (N, samples) where samples produce exactly `window` rows."""
        emb = np.asarray(self.feat.embed_clips(self._i16(clips)))
        emb = np.asarray(emb)
        assert emb.shape[1] == self.window, f"embed rows {emb.shape} != window {self.window}"
        return self.scores(emb)

    def stream(self, samples: np.ndarray) -> np.ndarray:
        """head probability per sliding window over a long signal (stride 1 row)."""
        emb = np.asarray(self.feat.embed_clips(self._i16(samples)[None, :]))[0]
        if len(emb) < self.window:
            emb = np.pad(emb, ((0, self.window - len(emb)), (0, 0)))
        windows = np.stack([emb[i:i + self.window]
                            for i in range(len(emb) - self.window + 1)])
        return self.scores(windows)


def event_count(over: np.ndarray, hop_s: float, persistence: int,
                refractory_s: float) -> int:
    """Detections over a boolean frame series on a fixed hop grid."""
    events, i, n = 0, 0, len(over)
    while i < n:
        if over[i:i + persistence].all() and persistence > 0:
            events += 1
            i += persistence + int(refractory_s / hop_s)
        else:
            i += 1
    return events


def aug_generator(augment_clips, paths: list[str], total_length: int,
                  bg: list[str], rir: list[str]):
    return augment_clips(paths, total_length=total_length, batch_size=16,
                         background_clip_paths=bg, RIR_paths=rir)


def score_recall_dir(scorer, augment_clips, d: Path, thr: float, total_length: int,
                     bg, rir) -> dict:
    paths = sorted(str(p) for p in d.glob("*.wav"))
    scores = []
    for batch in aug_generator(augment_clips, paths, total_length, bg, rir):
        batch = np.asarray(batch)
        if batch.shape[1] != total_length:  # tail batch may differ; pad
            b = np.zeros((len(batch), total_length), dtype=batch.dtype)
            b[:, :batch.shape[1]] = batch[:, :total_length]
            batch = b
        scores.append(scorer.score_audio(batch))
    s = np.concatenate(scores) if scores else np.zeros(0)
    return {"clips": len(paths), "recall@thr": float((s >= thr).mean()),
            "max": float(s.max()) if len(s) else 0.0,
            "median": float(np.median(s)) if len(s) else 0.0}


def score_fp_dir(scorer, augment_clips, d: Path, thr: float, total_length: int,
                 bg, rir, persistence: int, refractory_s: float) -> dict:
    """Split each audio file into 2 s segments (1 s hop), augment, score."""
    import scipy.io.wavfile as wav
    seg_scores, seg_hops, hours = [], int(total_length / 2), 0.0
    segs = []
    for p in sorted(d.glob("*.wav")):
        sr, dat = wav.read(str(p))
        dat = dat.astype(np.float32) / (32768.0 if dat.dtype == np.int16 else 1.0)
        hours += len(dat) / sr
        i = 0
        while i + total_length <= len(dat):
            segs.append(dat[i:i + total_length])
            i += seg_hops
    for j in range(0, len(segs), 256):
        block = np.stack(segs[j:j + 256])
        for batch in _aug_arrays(augment_clips, block, total_length, bg, rir):
            seg_scores.append(scorer.score_audio(batch))
    s = np.concatenate(seg_scores) if seg_scores else np.zeros(0)
    over = s >= thr
    events = event_count(over, 0.5, persistence, refractory_s) if len(s) else 0
    return {"segments": len(s), "audio_hours": round(hours, 3),
            "events": int(events),
            "false_accepts_per_hour": round(events / hours, 4) if hours else None,
            "frames_over_thr": int(over.sum()), "frames_total": int(len(s)),
            "max": float(s.max()) if len(s) else 0.0}


def _aug_arrays(augment_clips, block: np.ndarray, total_length: int, bg, rir):
    """Augment in-memory 2 s segments: write temp wavs, reuse the path-based
    training-domain augmenter (identical code path as training)."""
    import tempfile, os, scipy.io.wavfile as wav, uuid
    with tempfile.TemporaryDirectory() as td:
        paths = []
        for seg in block:
            p = os.path.join(td, uuid.uuid4().hex + ".wav")
            wav.write(p, 16000, (np.clip(seg, -1, 1) * 32767).astype(np.int16))
            paths.append(p)
        yield from augment_clips(paths, total_length=total_length,
                                 batch_size=min(64, len(paths)),
                                 background_clip_paths=bg, RIR_paths=rir)


def score_validation(scorer, npy_path: str, thr: float, persistence: int,
                     refractory_s: float) -> dict:
    val = np.load(npy_path, mmap_mode="r")
    w = scorer.window
    rows = np.asarray(val)
    if rows.shape[1] < w:  # shorter than window: pad rows
        rows = np.pad(rows, ((0, 0), (w - rows.shape[1], 0))) if rows.ndim == 2 else rows
    windows = np.stack([rows[i:i + w] for i in range(max(1, len(rows) - w + 1))])
    s = scorer.scores(windows.astype(np.float32))
    over = s >= thr
    events = event_count(over, ROW_HOP_S, persistence, refractory_s)
    return {"val_rows": int(len(rows)),
            "val_hours_assumed": VAL_HOURS,
            "frames_over_thr": int(over.sum()),
            "val_false_accepts_per_hour_oww_style": round(float(over.sum()) / VAL_HOURS, 3),
            "val_events_per_hour": round(events / VAL_HOURS, 3),
            "max": float(s.max())}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--head", required=True)
    ap.add_argument("--persona", required=True)
    ap.add_argument("--melspec", required=True)
    ap.add_argument("--embedding", required=True)
    ap.add_argument("--oww-repo", required=True, help="path to pinned openWakeWord checkout")
    ap.add_argument("--bg-dir", default=None, help="background noise wavs (augment)")
    ap.add_argument("--rir-dir", default=None, help="RIR wavs (augment)")
    ap.add_argument("--total-length", type=int, default=32000)
    ap.add_argument("--recall-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--fp-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--adversarial-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--val-features", default=None)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--persistence", type=int, default=2)
    ap.add_argument("--refractory-s", type=float, default=1.5)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    sys.path.insert(0, args.oww_repo)
    from openwakeword.data import augment_clips
    bg = [str(p) for p in Path(args.bg_dir).glob("*.wav")] if args.bg_dir else []
    rir = [str(p) for p in Path(args.rir_dir).glob("*.wav")] if args.rir_dir else []

    set_seed(args.seed)
    scorer = HeadScorer(args.head, args.melspec, args.embedding)
    report = {"persona": args.persona, "head": args.head,
              "threshold": args.threshold, "domain": "augmented (training recipe)",
              "score": "head output is a sigmoid probability; detect when >= threshold"}

    def dirs(specs):
        for spec in specs:
            label, _, d = spec.partition("=")
            yield label, Path(d)

    report["recall"] = {label: score_recall_dir(scorer, augment_clips, d, args.threshold,
                                                args.total_length, bg, rir)
                        for label, d in dirs(args.recall_dir)}
    report["false_accepts"] = {label: score_fp_dir(scorer, augment_clips, d, args.threshold,
                                                   args.total_length, bg, rir,
                                                   args.persistence, args.refractory_s)
                               for label, d in dirs(args.fp_dir)}
    report["adversarial"] = {}
    for label, d in dirs(args.adversarial_dir):
        r = score_recall_dir(scorer, augment_clips, d, args.threshold,
                             args.total_length, bg, rir)
        r["must_be_below_thr"] = bool(r["max"] < args.threshold)
        report["adversarial"][label] = r
    if args.val_features:
        set_seed(args.seed)
        report["validation"] = score_validation(scorer, args.val_features, args.threshold,
                                                args.persistence, args.refractory_s)

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
