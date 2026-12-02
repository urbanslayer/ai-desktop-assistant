# Vendored libraries (web chat page)

The web chat page (`hub/webchat/index.html`, docs/WEBCHAT.md round WC2) runs with
no CDN: everything it loads is served by the hub's chat listener from this
directory under `/webchat/vendor/...`.

Files were downloaded on 2026-12-02 from the pinned jsdelivr URLs of the
OFFICIAL npm packages below and are checked in verbatim (no local patches).
`tests/test_webchat_vendor.py` asserts every file's SHA-256 still matches this
table, that each library ships its licence next to it, and that the page and
`hub/webchat/js/*.js` reference no http(s) URL. To bump a version: re-download
from the same URL pattern, update the table, then run
`uv run pytest -q tests/test_webchat_vendor.py` and `tests/webchat/capture.py`.

## Contents

Paths are relative to `hub/webchat/vendor/`.

| Library | Version | File | Source URL | SHA-256 | Licence |
|---|---|---|---|---|---|
| marked | 18.4.0 | `marked/marked.esm.js` | <https://cdn.jsdelivr.net/npm/marked@18.4.0/lib/marked.esm.js> | `bf0068ef0cdeb934b4326fb2aa4fa76ef590537d967b24b9a9dd3bac38420371` | MIT (`marked/LICENSE`) |
| dompurify | 3.5.1 | `dompurify/purify.es.mjs` | <https://cdn.jsdelivr.net/npm/dompurify@3.5.1/dist/purify.es.mjs> | `28fc777156fb3fcd565e6cd6521743b8928191517ea795c8a86913bfd1c8b8d7` | MPL-2.0 OR Apache-2.0 (`dompurify/LICENSE`) |
| highlight.js (`@highlightjs/cdn-assets`, core + common languages ES build) | 11.12.0 | `highlight/highlight.min.js` | <https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/es/highlight.min.js> | `1ed8fc5256b738b8875b74e4d3f0754f60d6411fb034d618dfbc4e6e6c9999d7` | BSD-3-Clause (`highlight/LICENSE`) |
| highlight.js light theme | 11.12.0 | `highlight/styles/github.min.css` | <https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/styles/github.min.css> | `3a9a5def8b9c311e5ae43abde85c63133185eed4f0d9f67fea4b00a8308cf066` | BSD-3-Clause (`highlight/LICENSE`) |
| highlight.js dark theme | 11.12.0 | `highlight/styles/github-dark.min.css` | <https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.12.0/styles/github-dark.min.css> | `9f208d022102b1d0c7aebfecd8e42ca7997d5de636649d2b31ea63093d809019` | BSD-3-Clause (`highlight/LICENSE`) |

Licence files (`marked/LICENSE`, `dompurify/LICENSE`, `highlight/LICENSE`) come
from the same package versions (`.../npm/<pkg>@<ver>/LICENSE`).

Notes:

- The bundles end in a `//# sourceMappingURL=...` comment; the `.map` files are
  not vendored (browsers only fetch them with devtools open, a 404 is harmless).
- Strings inside the vendored bundles mention URLs (docs links, namespaces);
  none of them is fetched at runtime.
