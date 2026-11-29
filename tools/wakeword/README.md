# tools/wakeword — "hey \<name\>" wake word heads (A7b)

Reproducible training job for the per-persona on-device wake word heads the
Android app downloads from the hub (`GET /api/personas/<id>/wakeword`,
docs/ANDROID.md A7, docs/API.md "Wake word"). Trained on eve's GPU, exported
as small openWakeWord ONNX classifier heads (~200 KB) that score the shared
melspectrogram + speech-embedding front end shipped in the APK (A7a).

## Pinned stack

| piece | pin | licence |
|---|---|---|
| openWakeWord | `dscripka/openWakeWord` **v0.6.0** | Apache-2.0 |
| training recipe | `openwakeword/train.py` + `examples/custom_model.yml` (as driven by `notebooks/automatic_model_training.ipynb`) | Apache-2.0 |
| TTS for synthetic positives | `dscripka/piper-sample-generator` @ `f1988a4d54eddb23d99e86f0adfef6226a85acc7` + `en_US-libritts_r-medium.pt` (multi-speaker LibriTTS) | MIT / model CC BY 4.0 |
| front end (APK assets, A7a) | `melspectrogram.onnx` + `embedding_model.onnx` from openWakeWord release **v0.5.1** | Apache-2.0 |
| negative training features | `davidscripka/openwakeword_features` — `openwakeword_features_ACAV100M_2000_hrs_16bit.npy` (≈17.3 GB) | CC BY-NC-SA 4.0 |
| false-positive validation | same dataset — `validation_set_features.npy` (≈185 MB, ~11.3 h) | CC BY-NC-SA 4.0 |
| RIRs (augmentation) | `davidscripka/MIT_environmental_impulse_responses` (MIT survey) | research |
| background noise (augmentation) | AudioSet balanced shard `bal_train09.tar` (agkphysics HF mirror) | CC BY 4.0 |

Heads derive from CC BY-NC-SA features ⇒ they are CC BY-NC-SA too:
**never committed to git, never shipped in the open-source APK without a
licence note** — they live on eve + in the hub's `data/wakewords/`.
Python stack: python 3.10, `torch==2.7.1+cu128` (Blackwell sm_120 needs
CUDA ≥12.8), plus the exact pip set in `setup_env.sh` (openWakeWord's
documented training extras).

## Phrases

`"hey <display name>"` for every persona, names read live from
`GET /api/personas` (never hard-coded): currently `hey jahoda`,
`hey furina` (riko), `hey asuka`, `hey mochi` (nicole). Adversarial
near-names are generated per persona by `make_configs.py` (other personas'
phrases, the bare name without "hey", and `johanna / jada / godota /
furniture / mocha`), plus the same adversarials spoken **in the persona's
own hub voice** (`hub_tts.py`), which piper can't produce.

## Pipeline (on eve, under `~/AI/wakeword-train`)

```
ssh eve
tools/setup_env.sh                 # venv + pinned repos + data downloads (~21 GB)
RIKO_HUB_URL=... RIKO_HUB_KEY=... \
  venv/bin/python tools/make_configs.py --personas-url $RIKO_HUB_URL --work-root $PWD --out-dir configs
nohup nice -n 19 ionice -c3 bash tools/run_all.sh > logs/run_all.log 2>&1 &
```

`run_all.sh` per persona drives openWakeWord's own recipe
(`train.py --generate_clips` → `--augment_clips` → `--train_model`),
injects the hub-voice clips between generation and augmentation, then runs
`score_heads.py` against the eval set synthesized from the hub. Everything
runs `nice`/`ionice`-low with `PYTORCH_CUDA_ALLOC_CONF` capped, and the log
polls the live ASR + hub health throughout (it aborts if a live service
dies). tflite export may fail with the modern tensorflow wheel — harmless;
only the ONNX head ships.

Then upload (heads are build artifacts; the hub is their only runtime home):

```
venv/bin/python tools/upload_heads.py --models-dir $PWD/models \
   jahoda=jahoda/hey_jahoda.onnx riko=riko/hey_furina.onnx \
   asuka=asuka/hey_asuka.onnx nicole=nicole/hey_mochi.onnx
```

## Evaluation method

* **recall@0.5** — held-out synthetic positives openWakeWord generated
  (`positive_test`, piper voices + random seeds unseen in training), the
  persona's own hub voice (`positive_test_hubvoice`), and the persona's
  phrase in **every other persona's hub voice** (`eval/other_voice/…` —
  breeze voices never appear in training).
* **false accepts/hour** — openWakeWord's own accounting on the published
  ~11.3 h validation feature set (frames ≥ 0.5 per hour, `train.py` style),
  plus event counting (≥2 frames over threshold, 2 s refractory) on ~30 min
  of non-phrase hub-TTS speech (`eval/filler/`).
* **adversarials** — every near-name phrase in the persona's own voice must
  stay below 0.5 (`score_heads.py` reports the max + worst clips).

The exported ONNX head's final layer is `nn.Sigmoid()` — its output is already
a probability in [0, 1]. openWakeWord's own training metrics threshold that
output at 0.5 directly. The Android runtime (A7a) must compare the head output
against 0.5 with NO extra sigmoid (an extra sigmoid collapses scores to ~0.5
and makes every frame look like a hit — measured).

## Results (run #3, 2026-11-29: openWakeWord v0.6.0, 5000/1000 samples, 30k steps, per-persona thresholds)

Scoring is device-style: each clip is scored over sliding 5 s windows after
1.5 s of lead-in silence (`sweep_heads.py`), per-clip max over 2 augmented
variants. **aug** = openWakeWord's train-time augmentations (noise/RIR/pitch);
**clean** = raw hub-TTS clips — closer to a quiet room. False accepts are
events (2 consecutive windows ≥ threshold, 1.5 s refractory) over the 11.3 h
published validation negatives. The chosen threshold is the LOWEST in
[0.3, 0.7] keeping val FA ≤ 0.5/h AND every curated adversarial clip below
it; it travels with the head (`wakeword.threshold` in the persona JSON).

| persona (head) | ship | threshold | FA/h @thr | recall aug piper / own voice | recall clean piper / own voice | recall other hub voices (clean) | adversarial max (own-voice set) | head sha256 |
|---|---|---|---|---|---|---|---|---|
| jahoda (hey_jahoda)     | ✅ | 0.52 | 0.177 | 0.70 / 0.54 | 0.98 / 0.80 | 0.8–0.9 | 0.52 | `d089ba3ecd6c` |
| nicole (hey_mochi)      | ✅ | 0.30 | 0.354 | 0.90 / 0.66 | 1.00 / 0.90 | 0.7–0.9 | 0.23 | `5e45d7525dff` |
| riko (hey_furina)       | ✅ | 0.40 | 0.442 | 0.85 / 0.74 | 0.98 / 1.00 | 0.7–0.9 | 0.23 | `d692caa41646` |
| asuka (hey_asuka)       | ✅ | 0.50 | 0.354 | 0.81 / 0.69 | 1.00 / 1.00 | 0.5–0.9 | **0.87** (bare name) | `e88ab21fe8d8` |

* **asuka ships at 0.5 (A7c, owner-side decision).** Run #3 had held her back:
  her curated adversarial set contains her bare first name (trained as a
  negative), and the head scores a clean own-voice bare "Asuka" at 0.87 —
  above every threshold in [0.3, 0.7]. The reviewer/owner decision is that
  triggering on the bare name is **acceptable** (the text name gate already
  answers to a bare "Asuka"), so she ships at 0.5 with the bare name scoring
  as a wake-up, not a misfire. FA/h 0.354 @0.5, recall 0.81 aug / 1.00 clean.
* The adversarial max column is the curated near-name set in the persona's
  own hub voice (other personas' wake phrases, bare own name, "hey
  Johanna/Jada/Godota/Furniture/Mocha"), clean or augmented, whichever is
  higher. The generic piper `negative_test` mix is reported by the picker
  (`--ignore-adv adv_hub`) but not constrained — it is false-accept filler
  already covered by the FA/h budget.
* Recall targets: ≥ 0.8 was met on clean clips by all shipped heads and on
  augmented piper voices by nicole and riko; augmented own-voice recall is
  0.54–0.74 (the augmentations are harsher than the device mic path). Jahoda
  ships on FA + adversarial with recall 0.70 aug / 0.98 clean — owner
  live-test decides.
* Upload: `tools/wakeword/upload_heads.py PID=HEAD.onnx:THRESHOLD` (multipart
  PUT + JSON + byte/ETag verification). Full per-sweep JSON:
  `reports/thresholds.json` + `reports/scores/*.npz` on eve. Heads are never
  committed.

## Local unit tests (no GPU, no network)

`tests/test_hub_wakeword_tools.py` covers config generation and the upload
CLI against a fake hub; the hub routes themselves are
`tests/test_hub_wakeword.py` + `tests/test_hub_personas_wakeword.py`.
