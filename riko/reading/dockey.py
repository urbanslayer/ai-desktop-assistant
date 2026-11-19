"""doc_key: first 32 hex of sha256 over the RAW FILE BYTES, streamed."""

from __future__ import annotations

import hashlib
from pathlib import Path

_BLOCK = 1024 * 1024


def doc_key_bytes(fh) -> str:
    h = hashlib.sha256()
    while True:
        block = fh.read(_BLOCK)
        if not block:
            break
        h.update(block)
    return h.hexdigest()[:32]


def doc_key(path) -> str:
    with open(path, "rb") as fh:
        return doc_key_bytes(fh)
