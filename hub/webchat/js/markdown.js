// Markdown -> sanitised HTML, and the ONLY place in the page that assigns
// innerHTML (tests/test_webchat_vendor.py greps for any other). Every piece
// of model/user text goes marked -> DOMPurify; links get
// target="_blank" rel="noopener noreferrer".
//
// The libraries are injected (createRenderer({marked, DOMPurify})) so this
// module has no imports and node tests can drive it with stubs.

export const LINK_REL = "noopener noreferrer";

/** DOMPurify hook body: harden one sanitised element (exported for tests). */
export function hardenNode(node) {
  if (!node || !node.tagName) return;
  const tag = String(node.tagName).toUpperCase();
  if (tag === "A" && node.getAttribute && node.getAttribute("href") != null) {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", LINK_REL);
  }
  if (tag === "IMG") {
    // never load remote images from model text (tracking pixels, mixed content)
    const src = node.getAttribute && node.getAttribute("src");
    if (src && !/^(blob:|data:image\/)/i.test(src)) node.removeAttribute("src");
    node.setAttribute("loading", "lazy");
  }
}

export const PURIFY_CONFIG = {
  USE_PROFILES: { html: true },
  FORBID_TAGS: ["style", "form", "input", "button", "textarea", "select", "iframe", "object", "embed"],
  FORBID_ATTR: ["style"],
  ADD_ATTR: ["target"],
};

const hooked = new WeakSet();

export function createRenderer({ marked, DOMPurify }) {
  if (!marked || !DOMPurify) throw new Error("createRenderer needs marked and DOMPurify");
  if (!hooked.has(DOMPurify)) {
    DOMPurify.addHook("afterSanitizeAttributes", hardenNode);
    hooked.add(DOMPurify);
  }
  const parse = (text) => (typeof marked.parse === "function" ? marked.parse : marked)(
    String(text ?? ""), { gfm: true, breaks: true, async: false });

  /** markdown text -> sanitised HTML string */
  function render(text) {
    return String(DOMPurify.sanitize(parse(text), PURIFY_CONFIG));
  }

  /** Render markdown into `node` (the one sanctioned innerHTML sink). */
  function renderInto(node, text) {
    node.innerHTML = render(text);
    return node;
  }

  return { render, renderInto };
}
