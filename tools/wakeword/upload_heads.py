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


def _multipart_body(path: Path) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{path.name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def upload_head(base_url: str, key: str, persona_id: str, onnx_path: Path,
                timeout: int = 60) -> dict:
    """Upload one head; returns the persona JSON the hub answered with.
    Raises RuntimeError on any mismatch or non-2xx status."""
    base = base_url.rstrip("/")
    data, ctype = _multipart_body(onnx_path)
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
    ap.add_argument("heads", nargs="+", metavar="PERSONA_ID=HEAD.onnx",
                    help="one per persona to upload")
    args = ap.parse_args(argv)

    base = args.url or os.environ.get("RIKO_HUB_URL", "")
    key = args.key or os.environ.get("RIKO_HUB_KEY", "")
    if not base:
        raise SystemExit("hub URL missing (--url or RIKO_HUB_URL)")
    failures = 0
    for spec in args.heads:
        if "=" not in spec:
            raise SystemExit(f"bad entry {spec!r}, want PERSONA_ID=HEAD.onnx")
        pid, path = spec.split("=", 1)
        p = Path(path)
        if not p.is_absolute() and args.models_dir:
            p = Path(args.models_dir) / p
        if not p.exists():
            print(f"{pid}: SKIP (no such file: {p})")
            failures += 1
            continue
        try:
            persona = upload_head(base, key, pid, p)
        except RuntimeError as e:
            print(f"{pid}: FAILED ({e})")
            failures += 1
            continue
        print(f"{pid}: uploaded {p.name} "
              f"version={persona['wakeword']['version']} "
              f"phrase={persona['wakeword']['phrase']!r}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
