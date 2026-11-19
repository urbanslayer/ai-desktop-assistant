"""Format dispatch for riko/reading (docs/READ_ALOUD.md "Extractors")."""

from __future__ import annotations

from pathlib import Path

from ._base import Chapter, Extractor  # re-exported
from .docx import DocxExtractor
from .epub import EpubExtractor
from .html import HtmlExtractor
from .legacy_doc import ConverterMissing, DocExtractor
from .markdown import MarkdownExtractor
from .odt import OdtExtractor
from .pdf import PdfExtractor
from .rtf import RtfExtractor
from .text import TextExtractor

FORMATS = {
    ".txt": "txt", ".md": "md", ".markdown": "md", ".epub": "epub",
    ".docx": "docx", ".odt": "odt", ".rtf": "rtf", ".html": "html",
    ".htm": "html", ".pdf": "pdf", ".doc": "doc",
}

_BY_FORMAT = {
    "txt": TextExtractor, "md": MarkdownExtractor, "epub": EpubExtractor,
    "docx": DocxExtractor, "odt": OdtExtractor, "rtf": RtfExtractor,
    "html": HtmlExtractor, "pdf": PdfExtractor, "doc": DocExtractor,
}


def format_for(path) -> str:
    ext = Path(path).suffix.lower()
    if ext not in FORMATS:
        raise ValueError(f"unsupported document format: {Path(path).name}")
    return FORMATS[ext]


def extractor_for(path, doc_converter: str = "auto", runner=None) -> Extractor:
    fmt = format_for(path)
    cls = _BY_FORMAT[fmt]
    if cls is DocExtractor:
        return DocExtractor(path, cfg_mode=doc_converter, runner=runner)
    return cls(path)


__all__ = ["Chapter", "Extractor", "ConverterMissing", "FORMATS",
           "extractor_for", "format_for"]
