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

The exported ONNX head outputs a **raw logit** (openWakeWord exports the
bare model for n_classes=1). openWakeWord's own training metrics threshold the
RAW LOGIT at 0.5 — sigmoid is not applied. The Android runtime (A7a) must use
the same semantics: `logit >= 0.5`, which is `sigmoid >= 0.622`. Scoring with
`sigmoid >= 0.5` (i.e. `logit >= 0`) admits almost every frame — measured.

## Results (2026-11-29 run, openWakeWord v0.6.0, 5000/1000 samples, 30k steps)

| persona | head sha256 | size | recall piper | recall own hub voice | recall other hub voices | val FA/h | hub-TTS filler FA/h | adversarial max |
|---|---|---|---|---|---|---|---|---|
| jahoda  | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| riko (Furina)  | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| asuka   | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| nicole (Mochi) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

Targets (docs/ANDROID.md A7): recall ≥ 0.8 @ 0.5, false accepts ≤ 0.5/h,
adversarials < 0.5. Full per-run JSON: `reports/<persona>.json` on eve.

## Local unit tests (no GPU, no network)

`tests/test_hub_wakeword_tools.py` covers config generation and the upload
CLI against a fake hub; the hub routes themselves are
`tests/test_hub_wakeword.py` + `tests/test_hub_personas_wakeword.py`.
