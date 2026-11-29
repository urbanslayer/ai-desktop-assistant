"""Upload trained wake word heads to the hub (docs/API.md 'Wake word').

Stdlib only. `PUT /api/personas/<id>/wakeword` (multipart, same bearer auth
as avatar uploads), then verifies the served bytes match the local sha256 and
that the persona JSON reports `wakeword: {phrase, version}`.

Hub URL/key from RIKO_HUB_URL / RIKO_HUB_KEY (or flags) — never hard-coded.

  python3 upload_heads.py --models-dir ~/AI/wakeword-train/models \
      jahoda=jahoda/hey_jahoda.onnx riko=riko/hey_furina.onnx ...
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _authed(req: urllib.request.Request, key: str) -> urllib.request.Request:
    if key:
        req.add_header("Authorization", "Bearer " + key)
    return req


def _multipart_body(path: Path, fields: dict[str, str] | None = None) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{path.name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode() + path.read_bytes() + f"\r\n--{boundary}\r\n".encode()
    parts = [body]
    for name, value in (fields or {}).items():
        parts.append(
            (f"--{boundary}\r\n"
             f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
             f"{value}\r\n--{boundary}\r\n").encode()
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload_head(base_url: str, key: str, persona_id: str, onnx_path: Path,
                threshold: float | None = None, timeout: int = 60) -> dict:
    """Upload one head (+ optional A7b detection threshold); returns the
    persona JSON the hub answered with. Raises RuntimeError on mismatch."""
    base = base_url.rstrip("/")
    fields = {} if threshold is None else {"threshold": f"{threshold}"}
    data, ctype = _multipart_body(onnx_path, fields)
    url = f"{base}/api/personas/{persona_id}/wakeword"
    req = urllib.request.Request(url, data=data, method="PUT")
    req.add_header("Content-Type", ctype)
    _authed(req, key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            persona = json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"upload {persona_id}: hub answered {e.code} "
            f"{e.read()[:200]!r}") from e
    sha = sha256_file(onnx_path)
    ww = persona.get("wakeword") or {}
    if ww.get("version", "") != sha[:12]:
        raise RuntimeError(
            f"upload {persona_id}: persona JSON version "
            f"{ww.get('version')!r} != local sha256 prefix {sha[:12]!r}")
    if threshold is not None and ww.get("threshold") is None:
        raise RuntimeError(
            f"upload {persona_id}: hub did not store threshold {threshold}")
    if threshold is not None and abs(float(ww["threshold"]) - threshold) > 1e-6:
        raise RuntimeError(
            f"upload {persona_id}: hub threshold {ww['threshold']} "
            f"!= requested {threshold}")

    # re-fetch the bytes and check ETag + content against the local file
    grep = urllib.request.Request(url)
    _authed(grep, key)
    try:
        with urllib.request.urlopen(grep, timeout=timeout) as resp:
            served = resp.read()
            etag = resp.headers.get("ETag", "")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"verify {persona_id}: GET answered {e.code}") from e
    if etag != f'"{sha}"':
        raise RuntimeError(f"verify {persona_id}: ETag {etag!r} != \"{sha}\"")
    if hashlib.sha256(served).hexdigest() != sha:
        raise RuntimeError(f"verify {persona_id}: served bytes sha mismatch")
    return persona


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="", help="hub base URL (default $RIKO_HUB_URL)")
    ap.add_argument("--key", default="", help="hub key (default $RIKO_HUB_KEY)")
    ap.add_argument("--models-dir", default="",
                    help="root that relative HEAD=PATH entries resolve against")
    ap.add_argument("heads", nargs="+", metavar="PERSONA_ID=HEAD.onnx[:THRESHOLD]",
                    help="one per persona to upload; optional :THRESHOLD "
                         "suffix (float in (0,1)) ships with the head (A7b)")
    args = ap.parse_args(argv)

    base = args.url or os.environ.get("RIKO_HUB_URL", "")
    key = args.key or os.environ.get("RIKO_HUB_KEY", "")
    if not base:
        raise SystemExit("hub URL missing (--url or RIKO_HUB_URL)")
    failures = 0
    for spec in args.heads:
        if "=" not in spec:
            raise SystemExit(f"bad entry {spec!r}, want PERSONA_ID=HEAD.onnx[:THRESHOLD]")
        pid, path = spec.split("=", 1)
        threshold = None
        head_part, sep, thr_part = path.rpartition(":")
        if sep and _looks_like_float(thr_part):
            path, threshold = head_part, float(thr_part)
        p = Path(path)
        if not p.is_absolute() and args.models_dir:
            p = Path(args.models_dir) / p
        if not p.exists():
            print(f"{pid}: SKIP (no such file: {p})")
            failures += 1
            continue
        try:
            persona = upload_head(base, key, pid, p, threshold=threshold)
        except RuntimeError as e:
            print(f"{pid}: FAILED ({e})")
            failures += 1
            continue
        print(f"{pid}: uploaded {p.name} "
              f"version={persona['wakeword']['version']} "
              f"phrase={persona['wakeword']['phrase']!r} "
              f"threshold={persona['wakeword'].get('threshold')}")
    return 1 if failures else 0


def _looks_like_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
