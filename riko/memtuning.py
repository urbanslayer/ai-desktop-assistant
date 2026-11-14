"""Env hygiene for programs Riko launches FOR THE OWNER (BACKLOG 16 follow-up).

``desktop.apply_memory_tuning`` shapes her OWN process: ``mallopt
(M_ARENA_MAX)`` plus ``MALLOC_ARENA_MAX`` / ``OPENBLAS_NUM_THREADS`` /
``OMP_NUM_THREADS`` / ``MKL_NUM_THREADS`` written into ``os.environ`` with
setdefault semantics (docs/CONFIG.md "desktop.memory"). Those variables
belong to her process tree: the QtWebEngine zygote and its renderers are
forked from her and must keep them. But every program launched FOR THE
OWNER — ``open_app`` (``riko/desktop_sense/apps.py``), the ``run_command``
executor (``riko/commands/``), the typing/clipboard helpers
(``riko/typing/``), Kate (``riko/appedit/``), ``xdg-open``/``notify-send``
(``riko/client_tools.py``) and the managed music players
(``riko/music/``) — must see the environment as the owner exported it,
without caps she set for herself.

This module records which of ``TUNING_ENV_KEYS`` the tuning actually ADDED
to ``os.environ``. Setdefault semantics carry over: a key the owner already
exported is never added, never recorded, and therefore survives untouched.
Launch paths call :func:`owner_env` instead of copying ``os.environ``.
"""
from __future__ import annotations

import os

# The knobs apply_memory_tuning / memdiag.apply_blas_thread_limits may put
# into the environment. Keep in sync with riko/memdiag.py and desktop.py.
TUNING_ENV_KEYS = ("MALLOC_ARENA_MAX", "OPENBLAS_NUM_THREADS",
                   "OMP_NUM_THREADS", "MKL_NUM_THREADS")

# Keys added to the REAL os.environ this run (owner-exported keys absent).
_added: set[str] = set()


def setdefault(env, key, value) -> bool:
    """``env.setdefault(key, str(value))`` that records the add.

    A key already present is left untouched (owner export wins) and not
    recorded. Recording only applies to the real process environment;
    dicts standing in for it in tests stay invisible here. Returns True
    when the key was added.
    """
    if key in env:
        return False
    env[key] = str(value)
    if env is os.environ and key in TUNING_ENV_KEYS:
        _added.add(key)
    return True


def added_keys() -> frozenset:
    """Tuning keys currently added to this process's os.environ."""
    return frozenset(_added)


def reset_added_keys() -> None:
    """Forget the record (tests; safe to call between tuning applications)."""
    _added.clear()


def set_added(keys) -> None:
    """Restore a previously saved added_keys() snapshot (tests)."""
    _added.clear()
    _added.update(k for k in keys if k in TUNING_ENV_KEYS)


def owner_env(base=None) -> dict:
    """Copy of ``base`` (default ``os.environ``) minus the keys the tuning added.

    Values the owner exported herself were never recorded and survive;
    everything else (PATH, DISPLAY, ...) passes through untouched.
    """
    env = dict(os.environ if base is None else base)
    for key in _added:
        env.pop(key, None)
    return env
