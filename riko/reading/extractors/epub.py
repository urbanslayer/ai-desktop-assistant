"""EPUB extractor: zipfile + ElementTree over OPF spine + TOC.

Chapters = TOC entries mapped onto spine documents (falling back to one
chapter per spine document). Paragraphs are read lazily per spine document
with the HTML block parser; footnotes links and nav elements skipped.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

from ._base import Chapter, Extractor, para
from .html import _BlockParser

_CONTAINER_NS = "{urn:oasis:names:tc:opendocument:xmlns:container}"
_OPF = "{http://www.idpf.org/2007/opf}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_NCX = "{http://www.daisy.org/z3986/2005/ncx/}"
_XHTML = "{http://www.w3.org/1999/xhtml}"


class _NavParser(_BlockParser):
    """Block parser that drops nav/script and footnote links' marks."""

    def handle_starttag(self, tag, attrs):
        if tag == "nav" or (tag == "aside" and
                            any(k == "epub:type" and v == "footnote"
                                for k, v in attrs)):
            self._skip_depth += 1
            return
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in ("nav", "aside"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        super().handle_endtag(tag)


class EpubExtractor(Extractor):
    format = "epub"

    def _opf_dir_and_root(self, zf):
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfile = container.find(f"{_CONTAINER_NS}rootfiles/"
                                  f"{_CONTAINER_NS}rootfile")
        path = (rootfile.get("full-path") if rootfile is not None else "") or ""
        return posixpath.dirname(path), path

    def _manifest(self, zf):
        opf_dir, opf_path = self._opf_dir_and_root(zf)
        root = ET.fromstring(zf.read(opf_path))
        manifest, spine, metadata = {}, [], root.find(_OPF + "metadata")
        manifest_el = root.find(_OPF + "manifest")
        for item in () if manifest_el is None else manifest_el:
            href = item.get("href") or ""
            manifest[item.get("id")] = (posixpath.normpath(
                posixpath.join(opf_dir, href)),
                item.get("media-type", ""), item.get("properties", ""))
        spine_el = root.find(_OPF + "spine")
        for item in () if spine_el is None else spine_el:
            idref = item.get("idref")
            if idref and idref in manifest:
                spine.append(idref)
        title = ""
        if metadata is not None:
            t = metadata.find(_DC + "title")
            title = ((t.text or "").strip() if t is not None else "")
        return manifest, spine, title

    def _toc(self, zf, manifest):
        """[(title, href)] from nav.xhtml, else toc.ncx."""
        entries: list[tuple[str, str]] = []
        nav_href = next((h for h, _mt, props in manifest.values()
                         if "nav" in props), None)
        if nav_href is None:
            for h, mt, _p in manifest.values():
                if h.endswith("nav.xhtml") or h.endswith("nav.xhtml".upper()):
                    nav_href = h
                    break
        if nav_href is not None:
            try:
                root = ET.fromstring(zf.read(nav_href))
                base = posixpath.dirname(nav_href)
                for li in root.iter(f"{_XHTML}li"):
                    a = li.find(f"{_XHTML}a")
                    if a is None or not (a.text or "").strip():
                        continue
                    entries.append((a.text.strip(), posixpath.normpath(
                        posixpath.join(base, a.get("href", "")))))
            except (KeyError, ET.ParseError):
                entries = []
        if entries:
            return entries
        ncx = next((h for h, mt, _p in manifest.values()
                    if mt.endswith("ncx+xml") or h.endswith(".ncx")), None)
        if ncx:
            try:
                root = ET.fromstring(zf.read(ncx))
                base = posixpath.dirname(ncx)
                for point in root.iter(_NCX + "navPoint"):
                    label = point.find(f"{_NCX}navLabel/{_NCX}text")
                    content = point.find(_NCX + "content")
                    if label is None or content is None:
                        continue
                    text = (label.text or "").strip()
                    if text:
                        entries.append((text, posixpath.normpath(posixpath.join(
                            base, content.get("src", "")))))
            except (KeyError, ET.ParseError):
                pass
        return entries

    def title(self):
        with zipfile.ZipFile(self.path) as zf:
            _m, _s, title = self._manifest(zf)
        return title or self.path.stem

    def chapters(self):
        with zipfile.ZipFile(self.path) as zf:
            manifest, spine, _title = self._manifest(zf)
            toc = self._toc(zf, manifest)
        # spine documents, de-duplicated
        docs: list[str] = []
        for idref in spine:
            href = manifest[idref][0]
            if href not in docs:
                docs.append(href)
        toc_clean = [(t, h.split("#")[0]) for t, h in toc
                     if h.split("#")[0] in docs]
        chapters: list[Chapter] = []
        if toc_clean:
            # group spine docs under their TOC entry
            doc_index = {d: i for i, d in enumerate(docs)}
            bounds = sorted(
                {(doc_index[h], t) for t, h in toc_clean
                 if h in doc_index}.union({(0, "Front matter")}))
            # drop the placeholder if a real entry owns the first doc
            if any(i == 0 and t != "Front matter" for i, t in bounds):
                bounds = [(i, t) for i, t in bounds if t != "Front matter"]
            entries = [(i, t) for i, t in bounds]
            for n, (start, title) in enumerate(entries):
                end = entries[n + 1][0] if n + 1 < len(entries) else len(docs)
                seg = docs[start:end]
                if not seg:
                    continue
                chapters.append(Chapter(
                    len(chapters), title,
                    lambda segs=seg: _paras_many(self.path, segs, chapters=False)))
        else:
            for doc in docs:
                chapters.append(Chapter(
                    len(chapters), posixpath.basename(doc),
                    lambda d=doc: _paras_many(self.path, [d], title_fallback=True)))
        if not chapters:
            raise ValueError("epub has no readable documents")
        return chapters


def _doc_title(path, href):
    try:
        with zipfile.ZipFile(path) as zf:
            root = ET.fromstring(zf.read(href))
        t = root.find(f".//{_XHTML}title")
        if t is not None and (t.text or "").strip():
            return t.text.strip()
    except Exception:
        pass
    return posixpath.basename(href)


def _paras_many(path, hrefs, chapters=False, title_fallback=False):
    for href in hrefs:
        parser = _NavParser()
        with zipfile.ZipFile(path) as zf:
            chunk = zf.read(href)  # spine docs are small; zip random access
        parser.feed(chunk.decode("utf-8", errors="replace"))
        parser.close()
        parser._flush()
        for kind, text in parser.items:
            yield para(text, "heading" if kind == "h" else "para")
