"""Legacy .doc extractor: antiword / catdoc / soffice (owner-installed).

Never installs anything; no converter found -> ToolError with setup steps
(docs/READ_ALOUD.md). `runner` is injectable so tests never need the real
binaries; soffice converts into a temp dir and the result is read back.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from ._base import Chapter, Extractor
from .text import _chapter_from_text

SETUP_HINT = ("legacy .doc needs a converter: install antiword or catdoc "
              "(package manager) or LibreOffice (soffice) — then retry")


class ConverterMissing(RuntimeError):
    pass


def _which(name: str):
    return shutil.which(name)


def _run(cmd: list[str], runner=None) -> str:
    runner = runner or subprocess.run
    res = runner(cmd, capture_output=True, text=True, timeout=120)
    code = getattr(res, "returncode", 0)
    if code != 0:
        raise ConverterMissing(
            f"{' '.join(cmd[:1])} failed ({getattr(res, 'stderr', '') or code})")
    return getattr(res, "stdout", "") or ""


def extract_doc_text(path, cfg_mode: str = "auto", runner=None) -> str:
    """Plain text for a legacy .doc via the first available converter."""
    path = Path(path)
    mode = (cfg_mode or "auto").strip().lower()
    if mode == "off":
        raise ConverterMissing(SETUP_HINT)
    order = [mode] if mode in ("antiword", "catdoc", "soffice") else \
        ["antiword", "catdoc", "soffice"]
    last_err: Exception | None = None
    for tool in order:
        binary = _which(tool if tool != "soffice" else "soffice")
        if not binary:
            continue
        try:
            if tool == "antiword":
                return _run([binary, "-m", "utf8.txt", str(path)], runner)
            if tool == "catdoc":
                return _run([binary, "-d", "utf-8", str(path)], runner)
            # soffice: convert into a temp dir, read the .txt back
            with tempfile.TemporaryDirectory(prefix="riko-doc-") as tmp:
                _run([binary, "--headless", "--convert-to", "txt:Text (encoded):"
                      "UTF8", "--outdir", tmp, str(path)], runner)
                out = Path(tmp) / (path.stem + ".txt")
                if out.exists():
                    return out.read_text(encoding="utf-8", errors="replace")
                raise ConverterMissing(f"soffice produced no output for {path.name}")
        except ConverterMissing as exc:
            last_err = exc
    if last_err:
        raise last_err
    raise ConverterMissing(SETUP_HINT)


class DocExtractor(Extractor):
    format = "doc"

    def __init__(self, path, cfg_mode: str = "auto", runner=None):
        super().__init__(path)
        self.cfg_mode = cfg_mode
        self.runner = runner
        self._text_cache: str | None = None

    def _text(self) -> str:
        if self._text_cache is None:
            self._text_cache = extract_doc_text(self.path, self.cfg_mode,
                                                self.runner)
        return self._text_cache

    def chapters(self):
        return _chapter_from_text(self._text())

    def title(self):
        return self.path.stem
