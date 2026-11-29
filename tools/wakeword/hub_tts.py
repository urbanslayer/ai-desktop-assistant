"""Hub-voice clips for the A7b wake word pipeline (runs on eve, or anywhere
the hub answers).

openWakeWord's own recipe synthesises positives with piper (many LibriTTS
voices). A7b additionally uses each persona's OWN hub voice, spoken by the
hub itself (POST /api/tts with `persona`), for:

  positives    — the persona's wake phrase in her own voice (training data;
                 the point of A7b: she must hear herself say her name)
  adversarials — the near-name phrases in her own voice (negative_train)
  evalset      — each persona's phrase in every OTHER persona's voice
                 (recall on voices never used in training), ~30 min of
                 non-phrase hub speech (false-accept audio), and the
                 adversarial phrases (they must all score < 0.5)

Everything lands as 16 kHz mono PCM16 WAV via ffmpeg. Hub URL/key come from
RIKO_HUB_URL / RIKO_HUB_KEY or flags — never hard-coded hosts.

The designed hub voices are seed-fixed, so we vary the TEXT (punctuation,
"Hey," vs "hey") and the read-aloud `speed` field to get distinct clips.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# ~30 minutes of non-phrase hub speech for false-accept testing; cycled
# through these sentences (each spoken once per slot). Nothing here contains
# any persona name or near-name.
FILLER_SENTENCES = [
    "The weather today is mild with a light breeze from the west.",
    "I finished reading that novel you recommended, senpai.",
    "Tea is ready whenever you feel like taking a break.",
    "Your meeting starts in about twenty minutes.",
    "I put the laundry timer for half an hour ago.",
    "The printer finally stopped jamming, luckily.",
    "Let me check the calendar for tomorrow morning.",
    "That song has been stuck in my head all afternoon.",
    "Could you pass me the small screwdriver from the drawer?",
    "I watered the plants by the window while you were out.",
    "The train was late again, so I walked home instead.",
    "You left your notebook open on the kitchen table.",
    "I saved the document twice, just to be safe.",
    "The cat knocked the pen holder off the shelf again.",
    "Dinner will be ready as soon as the pasta is done.",
    "I reorganized the bookshelf by colour, don't laugh.",
    "The Wi-Fi in the guest room keeps dropping out.",
    "Remember to charge the headphones before we travel.",
    "This soup needs a little more salt and some pepper.",
    "I heard the neighbours are throwing a party tonight.",
]

PHRASE_VARIANTS = [  # punctuation/prosody variants of the same wake phrase
    "{phrase}",
    "Hey, {first}!",
    "Hey {name}?",
    "hey {name}!",
    "Hey {name}!",
    "Hey... {name}.",
    "Hey, {name}.",
    "Hey {name}!",
    "Hey, hey {name}!",
    "Hey {name}!",
]

EVAL_SPEEDS = [0.95, 1.0, 1.05, 1.0, 0.95]


class Hub:
    def __init__(self, base_url: str = "", api_key: str = ""):
        self.base = (base_url or os.environ.get("RIKO_HUB_URL", "")).rstrip("/")
        self.key = api_key or os.environ.get("RIKO_HUB_KEY", "")
        if not self.base:
            raise SystemExit("hub URL missing (RIKO_HUB_URL or --url)")

    def _req(self, req: urllib.request.Request, tries: int = 5):
        last = None
        for attempt in range(tries):
            try:
                return urllib.request.urlopen(req, timeout=180)
            except (urllib.error.URLError, TimeoutError) as e:
                last = e
                time.sleep(2 + 3 * attempt)  # hub/breeze busy or restarting
        raise SystemExit(f"hub request failed after {tries} tries: {last}")

    def personas(self) -> list[dict]:
        req = urllib.request.Request(self.base + "/api/personas")
        if self.key:
            req.add_header("Authorization", "Bearer " + self.key)
        with self._req(req) as resp:
            return json.load(resp)

    def tts(self, text: str, persona_id: str, speed: float = 1.0) -> bytes:
        body = json.dumps({"text": text, "persona": persona_id,
                           "speed": speed}).encode()
        req = urllib.request.Request(self.base + "/api/tts", data=body,
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        if self.key:
            req.add_header("Authorization", "Bearer " + self.key)
        with self._req(req) as resp:
            return resp.read()


def to_wav16k(data: bytes, out_path: Path) -> None:
    """Any audio bytes -> 16 kHz mono PCM16 WAV via ffmpeg."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".raw")
    tmp.write_bytes(data)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp),
         "-ar", "16000", "-ac", "1", "-sample_fmt", "s16", str(out_path)],
        check=True)
    tmp.unlink(missing_ok=True)


def name_parts(persona: dict) -> tuple[str, str]:
    name = " ".join(str(persona.get("name") or persona["id"]).split())
    return name, name.split(" ")[0]


def synth_set(hub: Hub, persona: dict, texts: list[str], out_dir: Path,
              prefix: str, speeds: list[float] | None = None) -> int:
    """Speak every (text, speed) pair once as out_dir/prefix-<i>.wav."""
    speeds = speeds or [1.0]
    pid = persona["id"]
    n = 0
    for text in texts:
        for si, speed in enumerate(speeds):
            out = out_dir / f"{prefix}-{n:04d}.wav"
            if out.exists():
                n += 1
                continue
            try:
                wav = hub.tts(text, pid, speed=speed)
            except Exception as e:  # a missing clip must not kill the run
                print(f"WARN tts failed ({pid}, {text!r}, {speed}): {e}",
                      file=sys.stderr)
                continue
            to_wav16k(wav, out)
            n += 1
    return n


def phrase_texts(phrase: str, name: str) -> list[str]:
    first = name.split(" ")[0]
    return [v.format(phrase=phrase, name=name, first=first)
            for v in PHRASE_VARIANTS]


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="", help="hub base URL (default $RIKO_HUB_URL)")
    ap.add_argument("--key", default="", help="hub key (default $RIKO_HUB_KEY)")
    ap.add_argument("--config-dir", required=True,
                    help="dir of make_configs.py YAMLs (persona id = file stem)")
    ap.add_argument("--step", required=True,
                    choices=["positives", "adversarials", "evalset"])
    ap.add_argument("--work-root", required=True, help="job root on the GPU box")
    ap.add_argument("--n-train", type=int, default=400,
                    help="hub-voice positive clips per persona for training")
    ap.add_argument("--n-val", type=int, default=80,
                    help="hub-voice positive clips per persona for held-out test")
    args = ap.parse_args(argv)

    import yaml
    hub = Hub(args.url, args.key)
    personas = {p["id"]: p for p in hub.personas()}
    work = Path(args.work_root)
    configs = {}
    for f in sorted(Path(args.config_dir).glob("*.yaml")):
        configs[f.stem] = yaml.safe_load(f.read_text())

    if args.step == "evalset":
        eval_root = work / "eval"
        for pid, cfg in configs.items():
            me = personas[pid]
            phrase = cfg["target_phrase"][0]
            name, _ = name_parts(me)
            # 1) my phrase, in every other persona's voice (unseen voices)
            for other_id, other in personas.items():
                if other_id == pid:
                    continue
                texts = phrase_texts(phrase, name)
                for i, text in enumerate(texts):
                    out = (eval_root / "other_voice" / pid / other_id /
                           f"{i:02d}.wav")
                    if out.exists():
                        continue
                    wav = hub.tts(text, other_id,
                                  speed=EVAL_SPEEDS[i % len(EVAL_SPEEDS)])
                    to_wav16k(wav, out)
            # 2) adversarial phrases in my own voice (must score < 0.5)
            synth_set(hub, me, cfg["custom_negative_phrases"],
                      eval_root / "adversarial" / pid, "adv")
            # 3) my phrase in my own voice (in-domain recall, held-out dir)
            synth_set(hub, me, phrase_texts(phrase, name),
                      eval_root / "own_voice" / pid, "own", EVAL_SPEEDS)
            # 4) non-phrase filler speech (false-accept audio, ~8 min/persona
            #     -> ~30 min across 4 personas)
            synth_set(hub, me, FILLER_SENTENCES, eval_root / "filler" / pid,
                      "fill", [1.0, 0.95, 1.05, 1.0, 0.9])
            print(f"evalset done for {pid}")
        return 0

    for pid, cfg in configs.items():
        me = personas[pid]
        phrase = cfg["target_phrase"][0]
        name, _ = name_parts(me)
        # train.py nests everything under output_dir/<model_name>/
        mdir = work / "models" / pid / str(cfg.get("model_name") or pid)
        if args.step == "positives":
            texts = phrase_texts(phrase, name)
            n = synth_set(hub, me, texts, mdir / "positive_train", "hubvoice")
            # repeat text x speed cycles until the clip budget is filled
            guard = 0
            while n < args.n_train and guard < 100:
                guard += 1
                texts2 = [t + "." if not t.endswith((".", "!", "?")) else t
                          for t in texts]
                n = synth_set(hub, me, texts2, mdir / "positive_train",
                              f"hubvoice-x{guard}")
            n = synth_set(hub, me, texts, mdir / "positive_test_hubvoice", "hubvoice")
            guard = 0
            while n < args.n_val and guard < 50:
                guard += 1
                texts2 = [t + "." if not t.endswith((".", "!", "?")) else t
                          for t in texts]
                n = synth_set(hub, me, texts2, mdir / "positive_test_hubvoice",
                              f"hubvoice-x{guard}")
            print(f"positives: {pid} -> {mdir}/positive_train (target {args.n_train})")
        elif args.step == "adversarials":
            texts = cfg["custom_negative_phrases"]
            n = synth_set(hub, me, texts, mdir / "negative_train", "hubadv")
            synth_set(hub, me, texts, mdir / "negative_test", "hubadv")
            print(f"adversarials: {pid} -> {n} train clips into negative_train")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
