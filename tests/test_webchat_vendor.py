"""The web chat page runs with no CDN and never injects unsanitised HTML.

  1. every vendored file under hub/webchat/vendor/ matches the SHA-256 in its
     README (and the README lists exactly the vendored js/css files), each
     library ships its licence;
  2. index.html, css and hub/webchat/js/*.js reference no http(s) URL, and
     every asset index.html loads is an absolute /webchat/... path that exists;
  3. every relative import in hub/webchat/js/*.js resolves to a file;
  4. the only HTML sink (innerHTML/outerHTML/insertAdjacentHTML/
     document.write/createContextualFragment/srcdoc) in the page JS is
     markdown.js renderInto(), which assigns DOMPurify output.
"""
import hashlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "hub" / "webchat"
VENDOR = WEB / "vendor"
PAGE = WEB / "index.html"
JS = sorted((WEB / "js").glob("*.js"))
ROW_RE = re.compile(r"^\|\s*[^|]+\|\s*[^|]+\|\s*`([^`]+)`\s*\|\s*[^|]+\|\s*`([0-9a-f]{64})`\s*\|")


def _manifest() -> list:
    rows = []
    for line in (VENDOR / "README.md").read_text(encoding="utf-8").splitlines():
        m = ROW_RE.match(line)
        if m:
            rows.append((m.group(1), m.group(2)))
    return rows


def _strip_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?<![:\\\"'`])//[^\n]*", "", src)


def test_vendored_files_match_recorded_sha256():
    manifest = _manifest()
    vendored = sorted(str(p.relative_to(VENDOR)) for p in VENDOR.rglob("*")
                      if p.suffix in (".js", ".mjs", ".css"))
    assert sorted(rel for rel, _ in manifest) == vendored, "vendor/README.md table out of sync with files"
    for rel, digest in manifest:
        actual = hashlib.sha256((VENDOR / rel).read_bytes()).hexdigest()
        assert actual == digest, f"{rel}: sha256 {actual} != recorded {digest}"


@pytest.mark.parametrize("lib", ["marked", "dompurify", "highlight"])
def test_licence_next_to_each_vendored_lib(lib):
    lic = VENDOR / lib / "LICENSE"
    assert lic.is_file(), f"{lib} has no LICENSE"
    assert len(lic.read_text(encoding="utf-8")) > 200


def test_vendor_sources_are_official_jsdelivr_npm_urls():
    text = (VENDOR / "README.md").read_text(encoding="utf-8")
    urls = re.findall(r"<(https://[^>]+)>", text)
    assert len(urls) == len(_manifest())
    for u in urls:
        assert re.match(r"https://cdn\.jsdelivr\.net/npm/(marked|dompurify|@highlightjs/cdn-assets)@\d+\.\d+\.\d+/", u), u


def test_no_remote_urls_in_page_css_and_js():
    offenders = []
    for path in [PAGE, *sorted((WEB / "css").glob("*.css")), *JS]:
        for m in re.finditer(r"https?://\S+", path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(ROOT)}: {m.group(0)}")
    assert not offenders, "runtime files reference remote URLs:\n" + "\n".join(offenders)


def test_page_assets_are_local_webchat_paths():
    html = PAGE.read_text(encoding="utf-8")
    refs = re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", html)
    assert refs, "index.html loads nothing?"
    for ref in refs:
        assert ref.startswith("/webchat/"), f"asset {ref!r} must be an absolute /webchat/ path"
        assert (WEB / ref[len("/webchat/"):]).is_file(), f"{ref} missing on disk"
    assert '<script type="module" src="/webchat/js/app.js">' in html
    assert "<script>" not in html, "no inline scripts"


def test_js_relative_imports_resolve():
    spec_re = re.compile(r"""\bimport\b[^'"]*?from\s*['"]([^'"]+)['"]|\bimport\s*['"]([^'"]+)['"]""")
    for js in JS:
        for a, b in spec_re.findall(_strip_comments(js.read_text(encoding="utf-8"))):
            spec = a or b
            assert spec.startswith("."), f"{js.name}: bare/remote import {spec!r}"
            assert (js.parent / spec).resolve().is_file(), f"{js.name}: import {spec!r} missing"


SINK_RE = re.compile(r"\.(innerHTML|outerHTML)\s*[+]?=|insertAdjacentHTML|document\.write|"
                     r"createContextualFragment|\bsrcdoc\b|DOMParser|\beval\s*\(|new\s+Function\s*\(")


def test_only_the_sanitizer_assigns_html():
    """No unsanitised HTML anywhere: the single sink is renderInto(), whose
    right-hand side is render() = DOMPurify.sanitize(marked.parse(text))."""
    sinks = []
    for js in JS:
        src = _strip_comments(js.read_text(encoding="utf-8"))
        for m in SINK_RE.finditer(src):
            line = src[src.rfind("\n", 0, m.start()) + 1: src.find("\n", m.end())]
            sinks.append((js.name, line.strip()))
    assert sinks == [("markdown.js", "node.innerHTML = render(text);")], sinks
    md = (WEB / "js" / "markdown.js").read_text(encoding="utf-8")
    assert re.search(r"function render\(text\)\s*\{\s*return String\(DOMPurify\.sanitize\(parse\(text\), PURIFY_CONFIG\)\);", md)
    # every innerHTML read elsewhere would also be suspicious; none exist
    for js in JS:
        if js.name != "markdown.js":
            assert "innerHTML" not in _strip_comments(js.read_text(encoding="utf-8")), js.name


def test_app_renders_text_via_textnodes_or_markdown():
    app = (WEB / "js" / "app.js").read_text(encoding="utf-8")
    assert "md.renderInto(" in app
    assert "createRenderer({ marked, DOMPurify })" in app
    dom = (WEB / "js" / "dom.js").read_text(encoding="utf-8")
    assert "document.createTextNode(String(c))" in dom
