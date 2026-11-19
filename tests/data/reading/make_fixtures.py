#!/usr/bin/env python3
"""Regenerate the binary read-aloud fixtures in this directory.

Pure stdlib (zipfile writers + a hand-built PDF). Public-domain Alice text,
same excerpt as alice.txt. Run:  python tests/data/reading/make_fixtures.py
"""
from __future__ import annotations

import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

CH1_TITLE = "Chapter 1. Down the Rabbit-Hole"
CH2_TITLE = "Chapter 2. The Pool of Tears"
P1 = ("Alice was beginning to get very tired of sitting by her sister on the "
      "bank, and of having nothing to do.")
P2 = ("Once or twice she had peeped into the book her sister was reading, but "
      "it had no pictures or conversations in it.")
P3 = ("So the thought of making a daisy-chain was still undecided when a "
      "White Rabbit with pink eyes ran close by her.")
P4 = "\"Curiouser and curiouser!\" cried Alice, quite forgetting for a " \
     "moment how to speak good English."
P5 = "Good-bye, feet! she said, opening out like the largest telescope that " \
     "ever was."

DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:body>
<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>{t1}</w:t></w:r></w:p>
<w:p><w:r><w:t>{p1}</w:t></w:r></w:p>
<w:p><w:r><w:t>{p2}</w:t></w:r><w:r><w:footnoteReference w:id="3"/></w:r></w:p>
<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>{t2}</w:t></w:r></w:p>
<w:p><w:r><w:t>{p4}</w:t></w:r></w:p>
<w:tbl><w:tr><w:tc><w:p><w:r><w:t>cat</w:t></w:r></w:p></w:tc></w:tr>
<w:tr><w:tc><w:p><w:r><w:t>hat</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
</w:body></w:document>"""

ODT = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content
 xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
<office:body><office:text>
<text:h text:outline-level="1">{t1}</text:h>
<text:p>{p1}</text:p>
<text:p>{p2}<text:note><text:note-body><text:p>an annotation to ignore</text:p></text:note-body></text:note></text:p>
<text:h text:outline-level="1">{t2}</text:h>
<text:p>{p4}</text:p>
<text:p text:style-name="Code">sudo pactl suspend-sink 0 1</text:p>
</office:text></office:body></office:document-content>"""

OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>Alice's Adventures in Wonderland (excerpt)</dc:title>
<dc:identifier id="id">urn:uuid:riko-test-reading</dc:identifier>
<dc:language>en</dc:language>
</metadata>
<manifest>
<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>
<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>
<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
</manifest>
<spine toc="ncx">
<itemref idref="c1"/><itemref idref="c2"/>
</spine>
</package>"""

NCX = """<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content="urn:uuid:riko-test-reading"/></head>
<docTitle><text>Alice (excerpt)</text></docTitle>
<navMap>
<navPoint id="n1" playOrder="1"><navLabel><text>Down the Rabbit-Hole</text></navLabel><content src="c1.xhtml"/></navPoint>
<navPoint id="n2" playOrder="2"><navLabel><text>The Pool of Tears</text></navLabel><content src="c2.xhtml"/></navPoint>
</navMap>
</ncx>"""

XHTML = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>{title}</title></head>
<body>
<h2>{title}</h2>
<p>{p_a}</p>
<p>{p_b}</p>
<p>Footnote marks like this<sup>2</sup> must vanish.</p>
</body></html>"""

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

OPENDOC = """<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">
<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>
<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
</manifest:manifest>"""

CONTAINER = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def build_docx(path: Path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr("word/document.xml",
                   DOCX.format(t1=CH1_TITLE, t2=CH2_TITLE, p1=P1, p2=P2, p4=P4))


def build_odt(path: Path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        z.writestr("META-INF/manifest.xml", OPENDOC)
        z.writestr("content.xml",
                   ODT.format(t1=CH1_TITLE, t2=CH2_TITLE, p1=P1, p2=P2, p4=P4))


def build_epub(path: Path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("OEBPS/content.opf", OPF)
        z.writestr("OEBPS/toc.ncx", NCX)
        z.writestr("OEBPS/c1.xhtml",
                   XHTML.format(title="Down the Rabbit-Hole", p_a=P1, p_b=P2))
        z.writestr("OEBPS/c2.xhtml",
                   XHTML.format(title="The Pool of Tears", p_a=P4, p_b=P5))


def _write_pdf(pages, header, path: Path):
    # object numbering: 1 catalog, 2 pages, 3 font, then per page: page, content
    objs: dict[int, str] = {}
    page_ids, content_ids = [], []
    nid = 4
    for text in pages:
        lines = ([header] if header else []) + text.split("\n") + ["7"]
        parts = ["BT /F1 12 Tf 72 720 Td 18 TL"]
        for ln in lines:
            esc = ln.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
            parts.append(f"({esc}) Tj T*")
        parts.append("ET")
        stream = "\n".join(parts)
        page_ids.append(nid)
        content_ids.append(nid + 1)
        objs[nid] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                     f"/Contents {nid + 1} 0 R /Resources << /Font "
                     f"<< /F1 3 0 R >> >> >>")
        objs[nid + 1] = f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"
        nid += 2
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    objs[1] = "<< /Type /Catalog /Pages 2 0 R >>"
    objs[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>"
    objs[3] = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n{objs[num]}\nendobj\n".encode()
    xref_at = len(out)
    out += f"xref\n0 {max(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for num in sorted(objs):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {max(objs) + 1} /Root 1 0 R >>\nstartxref\n"
            f"{xref_at}\n%%EOF\n").encode()
    path.write_bytes(bytes(out))


def main():
    build_docx(HERE / "alice.docx")
    build_odt(HERE / "alice.odt")
    build_epub(HERE / "alice.epub")
    _write_pdf([f"{CH1_TITLE}\n{P1}\n{P2}", f"{P3}", f"{CH2_TITLE}\n{P4}"],
               "Alice's Adventures in Wonderland", HERE / "alice.pdf")
    _write_pdf([], None, HERE / "blank.pdf")
    (HERE / "fake.doc").write_bytes(b"\xd0\xcf\x11\xe0 legacy .doc stub for tests")
    rtf = (r"{\rtf1\ansi{\footnote ignore me}\par "
           + "{\\pard " + CH1_TITLE.replace(".", "") + r"\par "
           + P1 + r"\par " + CH2_TITLE.replace(".", "") + r"\par " + P4
           + r"\par}}")
    (HERE / "alice.rtf").write_text(rtf, encoding="utf-8")
    print("wrote", sorted(p.name for p in HERE.iterdir()))


if __name__ == "__main__":
    main()
