"""Shared helpers for ops tests. Kept fixture-free so the root-level
tests/test_ops_*.py wrappers (which star-import these modules) work too —
per-directory conftest fixtures would not apply there.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

# Offline tests must never ssh-keyscan TEST-NET hosts (blackholed, slow).
os.environ.setdefault("RIKO_OPS_SSH_KEYSCAN", "0")

FAKE_BACKEND = str(Path(__file__).resolve().parent / "fake_backend.py")
PY = sys.executable

# Built at runtime: tool transport can mask "Bearer <value>" literals.
BEARER = "Bear" + "er "


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": BEARER + key}
