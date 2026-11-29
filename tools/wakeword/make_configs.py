"""Training-config generation for the A7b wake word pipeline.

Pure stdlib + PyYAML: turns the hub's persona list (GET /api/personas) into
one openWakeWord training YAML per persona, using openWakeWord's documented
custom-model config (examples/custom_model.yml at the pinned tag).

The hub URL/key always come from the environment (RIKO_HUB_URL /
RIKO_HUB_KEY) or explicit arguments — never hard-coded hosts.
"""
from __future__ import annotations

import json
import os
import urllib.request

# Pinned stack (see README.md; fetch these exact revisions, nothing else)
OWW_REPO = "https://github.com/dscripka/openWakeWord"
OWW_TAG = "v0.6.0"
PIPER_REPO = "https://github.com/dscripka/piper-sample-generator"
PIPER_COMMIT = "f1988a4d54eddb23d99e86f0adfef6226a85acc7"
PIPER_MODEL_URL = ("https://github.com/rhasspy/piper-sample-generator/releases"
                   "/download/v2.0.0/en_US-libritts_r-medium.pt")
PIPER_MODEL_FILE = "en_US-libritts_r-medium.pt"
FRONTEND_TAG = "v0.5.1"  # melspectrogram.onnx + embedding_model.onnx (Apache-2.0)
FEATURES_DATASET = "https://huggingface.co/datasets/davidscripka/openwakeword_features"
NEGATIVE_FEATURES_FILE = "openwakeword_features_ACAV100M_2000_hrs_16bit.npy"  # ~17.3 GB, CC BY-NC-SA 4.0
VALIDATION_FEATURES_FILE = "validation_set_features.npy"  # ~185 MB, ~11 h, CC BY-NC-SA 4.0
RIR_DATASET = "davidscripka/MIT_environmental_impulse_responses"
AUDIOSET_TAR = "https://huggingface.co/datasets/agkphysics/AudioSet/resolve/main/bal_train09.tar"

# Training size knobs for A7b (eve GPU): a middle ground between the notebook
# demo (1k) and full-scale (20k+). 4 personas run sequentially.
N_SAMPLES = 20000       # openWakeWord docs: minimum 20k recommended for strong recall
N_SAMPLES_VAL = 2000
STEPS = 50000           # openWakeWord example config default
TARGET_FALSE_POSITIVES_PER_HOUR = 0.3
# 1500 (oww default) drives val FP to ~0 but caps recall ~0.55 on our data
# budget; 300 keeps FP under the 0.5/hr target while letting recall climb.
MAX_NEGATIVE_WEIGHT = 300
TTS_BATCH_SIZE = 32  # keep piper's VRAM well under the 8 GB cap

# Near-miss phrases that must NOT wake a persona (docs/ANDROID.md A7 spec).
# '<name> without hey' is generated generically in near_name_phrases().
NEAR_NAMES = ["johanna", "jada", "godota", "furniture", "mocha"]


def slugify_phrase(name: str) -> str:
    return "hey " + " ".join(str(name or "").lower().split())


def near_name_phrases(display_name: str, other_display_names: list[str]) -> list[str]:
    """Adversarial phrases for one persona: the other personas' wake phrases,
    the spec's near-names adapted to this name, and the bare name (no 'hey').

    Never includes this persona's own wake phrase (that one must recall)."""
    own = slugify_phrase(display_name)
    out: list[str] = []
    for other in other_display_names:
        phrase = slugify_phrase(other)
        if phrase != own:
            out.append(phrase)
    first = str(display_name).lower().strip()
    bare = " ".join(first.split())
    if bare:
        out.append(bare)  # 'jahoda' without 'hey' — must not fire
    for alt in NEAR_NAMES:
        out.append(f"hey {alt}")
    # dedupe, keep order, drop own phrase
    seen, uniq = set(), []
    for p in out:
        if p != own and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def build_config(persona: dict, all_personas: list[dict], work_root: str,
                 out_dir_name: str | None = None) -> dict:
    """One openWakeWord train.py config for one persona (paths are absolute
    under work_root, which is the job dir on the GPU box)."""
    import yaml  # noqa: F401  (declared dep; keeps the import honest)
    pid = persona["id"]
    phrase = slugify_phrase(persona.get("name") or pid)
    names = [p.get("name") or p["id"] for p in all_personas]
    model_name = f"hey_{phrase.split(' ', 1)[1].replace(' ', '_')}"
    return {
        "model_name": model_name,
        "target_phrase": [phrase],
        "custom_negative_phrases": near_name_phrases(
            persona.get("name") or pid, names),
        "n_samples": N_SAMPLES,
        "n_samples_val": N_SAMPLES_VAL,
        "tts_batch_size": TTS_BATCH_SIZE,
        "augmentation_batch_size": 16,
        "piper_sample_generator_path": f"{work_root}/repos/piper-sample-generator",
        "output_dir": f"{work_root}/models/{persona['id']}",
        "rir_paths": [f"{work_root}/data/mit_rirs"],
        "background_paths": [f"{work_root}/data/audioset_16k"],
        "background_paths_duplication_rate": [1],
        "false_positive_validation_data_path":
            f"{work_root}/data/{VALIDATION_FEATURES_FILE}",
        "augmentation_rounds": 2,   # 2x augmented diversity without extra TTS cost
        "feature_data_files": {
            "ACAV100M_sample": f"{work_root}/data/{NEGATIVE_FEATURES_FILE}",
        },
        "batch_n_per_class": {
            "ACAV100M_sample": 1024,
            "adversarial_negative": 50,
            "positive": 50,
        },
        "model_type": "dnn",
        "layer_size": 32,
        "steps": STEPS,
        "max_negative_weight": MAX_NEGATIVE_WEIGHT,
        "target_false_positives_per_hour": TARGET_FALSE_POSITIVES_PER_HOUR,
        # extra (not consumed by openWakeWord itself): where the persona's own
        # hub-voice clips live; the run script copies them into the positive/
        # negative dirs before --augment_clips
        "riko": {"persona_id": pid, "out_dir_name": out_dir_name or pid},
    }


def fetch_personas(base_url: str, api_key: str = "") -> list[dict]:
    req = urllib.request.Request(base_url.rstrip("/") + "/api/personas")
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    if not isinstance(data, list):
        raise SystemExit(f"unexpected /api/personas response: {data!r:.200}")
    return data


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--personas-url", help="hub base URL (default $RIKO_HUB_URL)")
    src.add_argument("--personas-file", help="saved GET /api/personas JSON")
    ap.add_argument("--key", default="", help="hub bearer key (default $RIKO_HUB_KEY)")
    ap.add_argument("--work-root", required=True,
                    help="job root on the GPU box (data/, repos/, models/ live here)")
    ap.add_argument("--out-dir", required=True, help="where to write the YAMLs")
    args = ap.parse_args(argv)

    if args.personas_file:
        personas = json.load(open(args.personas_file))
    else:
        url = args.personas_url or os.environ.get("RIKO_HUB_URL", "")
        if not url:
            raise SystemExit("no hub URL (--personas-url or RIKO_HUB_URL)")
        personas = fetch_personas(url, args.key or os.environ.get("RIKO_HUB_KEY", ""))

    import yaml
    os.makedirs(args.out_dir, exist_ok=True)
    for p in personas:
        cfg = build_config(p, personas, args.work_root)
        path = os.path.join(args.out_dir, f"{p['id']}.yaml")
        with open(path, "w") as f:
            yaml.dump(cfg, f, sort_keys=False)
        print(f"wrote {path} (phrase={cfg['target_phrase'][0]!r}, "
              f"{len(cfg['custom_negative_phrases'])} adversarials)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
