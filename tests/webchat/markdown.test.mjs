import test from "node:test";
import assert from "node:assert/strict";
import { marked } from "../../hub/webchat/vendor/marked/marked.esm.js";
import { createRenderer, hardenNode, LINK_REL, PURIFY_CONFIG } from "../../hub/webchat/js/markdown.js";

// DOMPurify needs a DOM; node has none. These tests pin the WRAPPER's contract
// with a stub purifier (the real sanitiser is exercised in the browser by
// tests/webchat/capture.py's XSS probe).
function stubPurify() {
  const calls = [];
  const hooks = [];
  return {
    calls, hooks,
    addHook(name, fn) { hooks.push([name, fn]); },
    sanitize(html, cfg) { calls.push([html, cfg]); return "<SANITISED>" + html.length; },
  };
}

function fakeEl(tag, attrs = {}) {
  const a = { ...attrs };
  return {
    tagName: tag, attrs: a,
    getAttribute: (k) => (k in a ? a[k] : null),
    setAttribute: (k, v) => { a[k] = String(v); },
    removeAttribute: (k) => { delete a[k]; },
  };
}

test("render = DOMPurify.sanitize(marked.parse(text)) with the page config", () => {
  const p = stubPurify();
  const r = createRenderer({ marked, DOMPurify: p });
  const out = r.render("**hi** `x`\n\n```js\nlet a = 1;\n```");
  assert.equal(p.calls.length, 1);
  const [html, cfg] = p.calls[0];
  assert.match(html, /<strong>hi<\/strong>/);
  assert.match(html, /<pre><code class="language-js">/);
  assert.equal(cfg, PURIFY_CONFIG);
  assert.equal(out, "<SANITISED>" + html.length);   // output is the sanitiser's, never marked's
});

test("the link-hardening hook is installed once per DOMPurify instance", () => {
  const p = stubPurify();
  createRenderer({ marked, DOMPurify: p });
  createRenderer({ marked, DOMPurify: p });
  assert.deepEqual(p.hooks.map((h) => h[0]), ["afterSanitizeAttributes"]);
  assert.equal(p.hooks[0][1], hardenNode);
});

test("renderInto assigns only sanitised HTML", () => {
  const p = stubPurify();
  const node = {};
  createRenderer({ marked, DOMPurify: p }).renderInto(node, "<img src=x onerror=alert(1)>");
  assert.match(node.innerHTML, /^<SANITISED>/);
});

test("hardenNode: links open in a new tab without opener/referrer", () => {
  const a = fakeEl("A", { href: "https://example.com" });
  hardenNode(a);
  assert.equal(a.attrs.target, "_blank");
  assert.equal(a.attrs.rel, LINK_REL);
  assert.equal(LINK_REL, "noopener noreferrer");
  const anchor = fakeEl("a", {});           // no href: left alone
  hardenNode(anchor);
  assert.equal(anchor.attrs.target, undefined);
});

test("hardenNode: remote images in model text lose their src", () => {
  const img = fakeEl("IMG", { src: "https://tracker.example.com/p.gif" });
  hardenNode(img);
  assert.equal(img.attrs.src, undefined);
  const ok = fakeEl("IMG", { src: "blob:http://x/1" });
  hardenNode(ok);
  assert.equal(ok.attrs.src, "blob:http://x/1");
});

test("purify config forbids inline styles and form controls", () => {
  assert.ok(PURIFY_CONFIG.FORBID_ATTR.includes("style"));
  for (const t of ["style", "form", "iframe", "button"]) assert.ok(PURIFY_CONFIG.FORBID_TAGS.includes(t));
});

test("createRenderer refuses to run without a sanitiser", () => {
  assert.throws(() => createRenderer({ marked }), /DOMPurify/);
});
