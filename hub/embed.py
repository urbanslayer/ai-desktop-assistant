"""CPU sentence embeddings for round M2 (docs/CONVERSATION_MEMORY.md).

One embedder per hub app, hidden behind `EmbedderHolder`: fastembed's
BAAI/bge-small-en-v1.5 (Apache-2.0 lib, MIT model, 384-d ONNX) running on
CPU. The model is baked into the Docker image at build time (no runtime
download); the holder loads it LAZILY on first use in a background-safe way
so neither startup nor a chat turn blocks on a multi-second model load:
`holder.embed()` returns None while the model is not loaded yet (the recall
path then falls back to FTS5 + recency, exactly like a hub whose SQLite has
no FTS5), and the memory worker triggers the load once at start plus keeps
vectors fresh.

Vectors are stored as float32 BLOBs (pack_vec/unpack_vec) next to the
`embed_model` id; a row whose embed_model differs from the holder's model
is stale and re-embedded by the worker. Search is brute-force numpy cosine
(thousands of rows — microseconds; no vector DB).

Tests inject their own embedder (fake, no network, no real model) via
`create_app(embedder=...)` / `EmbedderHolder(embedder=...)`.
"""
from __future__ import annotations

import array
import threading

MODEL_ALIAS = "bge-small-en-v1.5"
MODEL_ID = "BAAI/bge-small-en-v1.5"


def pack_vec(vec) -> bytes:
    """float sequence -> little-endian float32 BLOB."""
    return array.array("f", [float(x) for x in vec]).tobytes()


def unpack_vec(blob) -> list[float]:
    """float32 BLOB -> list of floats (empty list on any mismatch)."""
    if not blob:
        return []
    try:
        a = array.array("f")
        a.frombytes(bytes(blob))
        return list(a)
    except Exception:
        return []


def cosine_matrix(query: list[float], rows: list[list[float]]) -> list[float]:
    """Cosine similarities of `query` against each row (numpy when present,
    pure-python fallback — the hub image has numpy, tests may not care)."""
    if not rows:
        return []
    try:
        import numpy as np
        m = np.asarray(rows, dtype=np.float32)
        q = np.asarray(query, dtype=np.float32)
        qn = float(np.linalg.norm(q))
        mn = np.linalg.norm(m, axis=1)
        denom = np.where(mn == 0, 1.0, mn) * (qn or 1.0)
        return list((m @ q) / denom)
    except ImportError:  # pragma: no cover - hub image always ships numpy
        import math
        qn = math.sqrt(sum(x * x for x in query)) or 1.0
        out = []
        for r in rows:
            dot = sum(a * b for a, b in zip(query, r))
            rn = math.sqrt(sum(x * x for x in r)) or 1.0
            out.append(dot / (rn * qn))
        return out


class FastembedEmbedder:
    """fastembed wrapper. `model_dir` optionally points at the model dir
    baked into the Docker image; None uses fastembed's cache location."""

    model = MODEL_ALIAS

    def __init__(self, model_dir: str | None = None):
        self.model_dir = model_dir
        self._embedder = None
        self._lock = threading.Lock()

    def _load(self):
        from fastembed import TextEmbedding  # lazy: not needed without embeddings
        kwargs = {}
        if self.model_dir:
            kwargs["model_dir"] = self.model_dir
        return TextEmbedding(MODEL_ID, threads=1, **kwargs)

    def embed(self, texts: list[str]) -> list[list[float]]:
        with self._lock:
            if self._embedder is None:
                self._embedder = self._load()
            return [list(map(float, v)) for v in self._embedder.embed(list(texts))]


class EmbedderHolder:
    """Per-app lazy handle to the embedder.

    `ready` is true only once a model is loaded AND working; every failure
    (missing fastembed, no model files, a broken inject) latches
    `last_error` and turns embeddings off for the process lifetime, which
    the hub reports in /api/memory/status and the recall path papers over
    with FTS5 + recency.
    """

    def __init__(self, embedder=None, model_alias: str = MODEL_ALIAS):
        self.embedder = embedder if embedder is not None \
            else FastembedEmbedder()
        self.model = model_alias
        self.last_error = ""
        self._loaded = embedder is not None
        self._load_lock = threading.Lock()
        self._failed = False

    @property
    def ready(self) -> bool:
        return self._loaded and not self._failed

    def warm(self) -> bool:
        """Load + smoke-test the model (worker thread calls this at start).
        Returns readiness; never raises."""
        if self._failed:
            return False
        if self._loaded:
            return True
        with self._load_lock:
            if self._loaded or self._failed:
                return self._loaded
            try:
                self.embedder.embed(["warm"])
                self._loaded = True
            except Exception as e:
                self._failed = True
                self.last_error = f"{type(e).__name__}: {e}"[:300]
        return self._loaded

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        """Vectors for `texts`, or None when embeddings are unavailable
        (not loaded yet / failed / empty input) — callers fall back to FTS."""
        if not texts or self._failed:
            return None
        if not self._loaded:
            return None
        try:
            vecs = self.embedder.embed(list(texts))
        except Exception as e:
            self._failed = True
            self.last_error = f"{type(e).__name__}: {e}"[:300]
            return None
        return [list(map(float, v)) for v in vecs]

    def embed_one(self, text: str) -> list[float] | None:
        vecs = self.embed([text])
        return vecs[0] if vecs else None

    def status(self) -> dict:
        return {"model": self.model, "ready": self.ready,
                **({"error": self.last_error} if self.last_error else {})}
