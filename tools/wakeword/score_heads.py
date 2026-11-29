"""Evaluate trained openWakeWord heads (the openWakeWord way + real hub TTS).

Runs inside the training venv (needs numpy, onnxruntime; frontend models from
the openWakeWord release, Apache-2.0). All scores are sigmoid(head(features)).

Metrics written to a JSON report:
  recall@thr           — per --recall-dir: a clip counts as detected when its
                         2 s right-aligned feature scores >= threshold
  false_accepts/hour   — per --fp-dir: sliding features over the clips, a
                         detection = >= persistence consecutive frames over
                         threshold with a refractory window (real-ish audio,
                         e.g. ~30 min of non-phrase hub TTS)
  val_false_accepts_*  — the openWakeWord metric on the precomputed
                         validation-set features: frames >= threshold per
                         hour over 11.3 h (train.py's own accounting), plus
                         the refractory-event rate
  adversarial_max      — highest score in any adversarial clip (must be < thr)
"""
from __future__ import annotations

import argparse
import json
import wave
from pathlib import Path

import numpy as np
import onnxruntime as ort

WINDOW_S = 2.0
SR = 16000


def read_wav16k(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1, \
            f"{path}: must be 16 kHz mono"
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return data


def pad2s(x: np.ndarray) -> np.ndarray:
    n = int(WINDOW_S * SR)
    if len(x) >= n:
        return x[:n]
    return np.pad(x, (0, n - len(x)))


class HeadScorer:
    def __init__(self, head_path: str, melspec_path: str, embedding_path: str):
        self.head = ort.InferenceSession(head_path, providers=["CPUExecutionProvider"])
        self.head_in = self.head.get_inputs()[0].name
        from openwakeword.utils import AudioFeatures
        self.af = AudioFeatures(melspec_model_path=melspec_path,
                                embedding_model_path=embedding_path,
                                inference_framework="onnx",
                                device="cpu", ncpu=4)

    def sigmoid(self, logits: np.ndarray) -> np.ndarray:
        return 1.0 / (1.0 + np.exp(-logits))

    def clip_scores(self, clips: list[np.ndarray], batch: int = 32) -> np.ndarray:
        """One score per 2 s clip (feature shape (1,16,96) rows)."""
        out = []
        for i in range(0, len(clips), batch):
            x = np.stack(clips[i:i + batch])
            feats = self.af.embed_clips(x, batch_size=batch)
            for f in feats:
                logit = self.head.run(None, {self.head_in:
                                             f[None,].astype(np.float32)})[0]
                out.append(float(self.sigmoid(np.asarray(logit).ravel()[0])))
        return np.array(out)

    def stream_scores(self, x: np.ndarray) -> np.ndarray:
        """Score sequence over a long clip, one row per 8 mel-frame hop."""
        if len(x) < 16000:
            x = np.pad(x, (0, 16000 - len(x)))
        feats = self.af._get_embeddings(x)  # (N, 16, 96)
        feats = feats.reshape(-1, 16, 96)
        out = []
        for i in range(0, len(feats), 64):
            b = feats[i:i + 64].astype(np.float32)
            logits = self.head.run(None, {self.head_in: b})[0]
            out.append(self.sigmoid(np.asarray(logits).reshape(len(b), -1)[:, 0]))
        return np.concatenate(out)


def event_count(scores: np.ndarray, threshold: float, hop_s: float,
                persistence: int, refractory_s: float) -> int:
    """Detections = >= persistence consecutive frames over threshold, then a
    refractory pause (a simplified version of openwakeword.Model patience)."""
    over = scores >= threshold
    events = 0
    i = 0
    refractory = int(round(refractory_s / hop_s))
    while i < len(over) - persistence + 1:
        if over[i:i + persistence].all():
            events += 1
            i += persistence + refractory
        else:
            i += 1
    return events


def score_clips_dir(scorer: HeadScorer, d: Path, threshold: float) -> dict:
    wavs = sorted(d.glob("*.wav"))
    if not wavs:
        return {"clips": 0}
    clips = [pad2s(read_wav16k(p)) for p in wavs]
    s = scorer.clip_scores(clips)
    return {"clips": int(len(s)),
            "recall@thr": float((s >= threshold).mean()),
            "max": float(s.max()), "median": float(np.median(s))}


def score_long_dir(scorer: HeadScorer, d: Path, threshold: float,
                   persistence: int, refractory_s: float,
                   event_hop_s: float = 8 * 0.0200 * 8) -> dict:
    """Filler audio: stream every clip, count events, report per hour.
    Each embedding row advances the mel window by 8 frames (160 ms)."""
    wavs = sorted(d.glob("*.wav"))
    total_s, events, max_s = 0.0, 0, 0.0
    frames_over = 0
    frames_total = 0
    for p in wavs:
        x = read_wav16k(p)
        total_s += len(x) / SR
        s = scorer.stream_scores(x)
        frames_total += len(s)
        frames_over += int((s >= threshold).sum())
        max_s = max(max_s, float(s.max()) if len(s) else 0.0)
        events += event_count(s, threshold, 0.160, persistence, refractory_s)
    hours = total_s / 3600.0
    return {"clips": len(wavs), "audio_hours": round(hours, 3),
            "events": events,
            "false_accepts_per_hour": round(events / hours, 3) if hours else None,
            "frames_over_thr": frames_over, "frames_total": frames_total,
            "max": round(max_s, 4)}


def score_validation(scorer: HeadScorer, npy_path: str, threshold: float,
                     hours: float, refractory_s: float) -> dict:
    feats = np.load(npy_path, mmap_mode="r")
    n = feats.shape[0]
    frames_over = 0
    all_scores = []
    for i in range(0, n, 2048):
        b = np.asarray(feats[i:i + 2048]).reshape(-1, 16, 96).astype(np.float32)
        logits = scorer.head.run(None, {scorer.head_in: b})[0]
        s = scorer.sigmoid(np.asarray(logits).reshape(len(b), -1)[:, 0])
        frames_over += int((s >= threshold).sum())
        all_scores.append(s)
    s = np.concatenate(all_scores)
    # rows are ~2 s validation windows, but scored rows advance far slower
    # than 1/s; openWakeWord's own accounting just divides by the set hours
    events = event_count(s, threshold, 2.0, 1, refractory_s)
    return {"val_rows": int(n), "val_hours_assumed": hours,
            "frames_over_thr": frames_over,
            "val_false_accepts_per_hour_oww_style": round(frames_over / hours, 3),
            "val_events_per_hour": round(events / hours, 3),
            "max": round(float(s.max()), 4)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--head", required=True, help="trained .onnx head")
    ap.add_argument("--persona", required=True)
    ap.add_argument("--melspec", required=True, help="melspectrogram.onnx")
    ap.add_argument("--embedding", required=True, help="embedding_model.onnx")
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--refractory-s", type=float, default=2.0)
    ap.add_argument("--persistence", type=int, default=2)
    ap.add_argument("--recall-dir", action="append", default=[],
                    metavar="LABEL=DIR")
    ap.add_argument("--fp-dir", action="append", default=[], metavar="LABEL=DIR")
    ap.add_argument("--adversarial-dir", action="append", default=[],
                    metavar="LABEL=DIR")
    ap.add_argument("--val-features", default="")
    ap.add_argument("--val-hours", type=float, default=11.3)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    scorer = HeadScorer(args.head, args.melspec, args.embedding)
    report = {"persona": args.persona, "head": str(args.head),
              "threshold": args.threshold}

    def parse_pairs(pairs):
        for p in pairs:
            label, _, d = p.partition("=")
            yield label, Path(d)

    report["recall"] = {label: score_clips_dir(scorer, d, args.threshold)
                        for label, d in parse_pairs(args.recall_dir)}
    report["false_accepts"] = {label: score_long_dir(
        scorer, d, args.threshold, args.persistence, args.refractory_s)
        for label, d in parse_pairs(args.fp_dir)}
    adv = {}
    for label, d in parse_pairs(args.adversarial_dir):
        wavs = sorted(d.glob("*.wav"))
        if not wavs:
            continue
        s = scorer.clip_scores([pad2s(read_wav16k(p)) for p in wavs])
        order = np.argsort(s)[::-1]
        adv[label] = {"clips": len(s), "max": float(s.max()),
                      "worst": [wavs[i].name for i in order[:5]]}
    report["adversarial"] = adv
    if args.val_features:
        report["validation"] = score_validation(
            scorer, args.val_features, args.threshold,
            args.val_hours, args.refractory_s)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
