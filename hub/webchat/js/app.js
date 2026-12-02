// Riko web chat page (docs/WEBCHAT.md round WC2). Plain ES modules, no build.
// Pure logic lives in sse.js / dates.js / markdown.js / api.js / policy.js /
// stream_state.js (node-tested); this file is the DOM glue.
//
// API calls are written with LITERAL paths (api("/api/..."), apiStream(`/api/...`),
// apiBlob(`/api/...`)) so tests/test_webchat_routes.py can audit them.

import { marked } from "../vendor/marked/marked.esm.js";
import DOMPurify from "../vendor/dompurify/purify.es.mjs";
import hljs from "../vendor/highlight/highlight.min.js";
import { createClient, ApiError } from "./api.js";
import { readSse, eventJson } from "./sse.js";
import { groupConversations, shortTime } from "./dates.js";
import { createRenderer } from "./markdown.js";
import {
  composerKey, canSend, createPrewarmLimiter, personaPickAction, eventTouchesChat,
  eventTouchesList, splitStopped, lastIndexOfRole, personaHue, attachmentKind, LIMITS, isMainId,
} from "./policy.js";
import { initialStream, reduceStream, toolChipText } from "./stream_state.js";
import { el, $, copyText, toast, downloadBlob, debounce } from "./dom.js";

hljs.configure({ ignoreUnescapedHTML: true });
const md = createRenderer({ marked, DOMPurify });
const client = createClient({
  fetchFn: (...a) => window.fetch(...a),
  storage: window.localStorage,
  onUnauthorized: () => showLogin("Key rejected — enter the hub key."),
});
const { api, apiStream, apiBlob } = client;

const THEME_KEY = "riko_webchat_theme";
const PAGE = 100;            // messages per page

const S = {
  started: false,
  personas: [],              // [{id, name, has_avatar, avatar_version}]
  activePersona: "",
  convs: [],                 // non-archived list (Main chats included)
  archived: [],
  showArchived: false,
  current: null,             // conversation object, null = draft (new chat not created yet)
  draft: { persona: "", temporary: false },
  messages: [],
  hasOlder: false,
  stream: null,              // {convId, ac, state, node}
  caps: { images: false, model: "" },
  pending: [],               // uploaded attachments waiting to be sent [{id,name,kind,mime,size,url?}]
  uploading: 0,
  lastSeq: 0,
  audio: null,               // {el, url, msgId, btn}
  blobCache: new Map(),      // attachment url -> blob URL
  editing: null,             // message id being edited
};
const prewarm = createPrewarmLimiter(60000);

/* ── theme ────────────────────────────────────────────────────────── */
function applyTheme() {
  const t = localStorage.getItem(THEME_KEY) || "auto";
  const root = document.documentElement;
  if (t === "auto") delete root.dataset.theme; else root.dataset.theme = t;
  $("hl-light").media = t === "auto" ? "(prefers-color-scheme: light)" : t === "light" ? "all" : "not all";
  $("hl-dark").media = t === "auto" ? "(prefers-color-scheme: dark)" : t === "dark" ? "all" : "not all";
  const b = $("theme-toggle");
  b.title = { auto: "Theme: follow system", light: "Theme: light", dark: "Theme: dark" }[t];
  b.textContent = { auto: "◐", light: "☀", dark: "☾" }[t];
}
function cycleTheme() {
  const order = ["auto", "light", "dark"];
  const t = localStorage.getItem(THEME_KEY) || "auto";
  localStorage.setItem(THEME_KEY, order[(order.indexOf(t) + 1) % order.length]);
  applyTheme();
}

/* ── login ────────────────────────────────────────────────────────── */
function showLogin(msg = "") {
  $("login").hidden = false;
  $("login-err").textContent = msg;
  setTimeout(() => $("login-key").focus(), 0);
}
async function submitLogin(e) {
  e.preventDefault();
  const k = $("login-key").value.trim();
  client.setKey(k);
  $("login-err").textContent = "";
  try {
    await api("/api/personas");
    $("login").hidden = true;
    $("login-key").value = "";
    if (!S.started) start(); else refreshAll();
  } catch (err) {
    $("login-err").textContent = err instanceof ApiError && err.status === 401
      ? "That key was rejected." : "Hub not reachable: " + err.message;
  }
}

/* ── helpers ──────────────────────────────────────────────────────── */
const personaById = (id) => S.personas.find((p) => p.id === id);
const personaName = (id) => (personaById(id) || {}).name || id || "Assistant";

function avatarDot(personaId, size = "") {
  const name = personaName(personaId);
  const hue = personaHue(personaId);
  return el("span", {
    class: "avatar " + size, "aria-hidden": "true",
    style: `--h:${hue}`, title: name,
  }, (name.trim()[0] || "?").toUpperCase());
}

function convTitle(c) {
  if (!c) return "New chat";
  if (c.title) return c.title;
  return c.kind === "main" ? personaName(c.persona) : "New chat";
}

function setStatus(text) { $("status").textContent = text || "Enter to send · Shift+Enter for a new line"; }

function isNarrow() { return window.matchMedia("(max-width: 799px)").matches; }
function openDrawer(open) {
  $("app").classList.toggle("drawer-open", open);
  $("scrim").hidden = !open;
}

function fillPersonaSelect(sel, value) {
  sel.replaceChildren(...S.personas.map((p) => el("option", { value: p.id }, p.name)));
  if (value) sel.value = value;
}

/* ── boot ─────────────────────────────────────────────────────────── */
async function start() {
  S.started = true;
  try {
    await loadPersonas();
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 401)) toast("Hub not reachable: " + err.message, "error");
    S.started = false;
    return;
  }
  loadCaps();
  await loadList();
  const m = /^#c=([A-Za-z0-9_.-]+)(?:&m=(\d+))?$/.exec(location.hash);
  if (m) await openChat(m[1], { focus: m[2] ? Number(m[2]) : null });
  else if (S.activePersona) await openChat("main-" + S.activePersona);
  else newChat();
  eventsLoop();
}

async function refreshAll() {
  await loadPersonas().catch(() => {});
  await loadList();
  if (S.current) await openChat(S.current.id);
}

async function loadPersonas() {
  const personas = await api("/api/personas");
  S.personas = Array.isArray(personas) ? personas : (personas && personas.personas) || [];
  try {
    const st = await api("/api/state");
    S.activePersona = (st && st.active && st.active.id) || "";
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) throw err;
  }
  if (!S.activePersona && S.personas.length) S.activePersona = S.personas[0].id;
  if (!S.draft.persona) S.draft.persona = S.activePersona;
  fillPersonaSelect($("new-persona"), S.draft.persona);
}

async function loadCaps() {
  try {
    const c = await api("/api/conversations/capabilities");
    S.caps = { images: !!(c && c.images), model: (c && c.model) || "" };
  } catch { S.caps = { images: false, model: "" }; }
  updateAttachUi();
}

function updateAttachUi() {
  const b = $("attach");
  b.title = S.caps.images
    ? "Attach text files or images"
    : "Attach text files (images: the current model can't see images)";
  $("file").accept = S.caps.images
    ? ".txt,.md,.csv,.json,.log,.py,.js,.ts,.yaml,.yml,.toml,.html,.xml,.ini,.sh,image/png,image/jpeg,image/webp,image/gif"
    : ".txt,.md,.csv,.json,.log,.py,.js,.ts,.yaml,.yml,.toml,.html,.xml,.ini,.sh";
}

/* ── sidebar ──────────────────────────────────────────────────────── */
async function loadList() {
  try {
    const r = await api("/api/conversations?archived=0&limit=200");
    S.convs = (r && r.conversations) || [];
    if (S.showArchived) {
      const a = await api("/api/conversations?archived=1&limit=200");
      S.archived = ((a && a.conversations) || []).filter((c) => c.archived);
    }
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 401)) toast("Could not load chats: " + err.message, "error");
    return;
  }
  renderList();
}
const refreshListSoon = debounce(loadList, 400);

function renderList() {
  const nav = $("chat-list");
  const order = S.personas.map((p) => p.id);
  const groups = groupConversations(S.convs.filter((c) => !c.archived || c.kind === "main"), new Date(), order);
  const out = [];
  for (const g of groups) {
    out.push(el("div", { class: "group-label" }, g.label));
    for (const c of g.items) out.push(chatRow(c));
  }
  if (S.showArchived) {
    out.push(el("div", { class: "group-label" }, "Archived"));
    if (!S.archived.length) out.push(el("div", { class: "empty-note" }, "No archived chats"));
    for (const c of S.archived) out.push(chatRow(c));
  }
  nav.replaceChildren(...out);
}

function chatRow(c) {
  const active = S.current && S.current.id === c.id;
  const row = el("div", {
    class: "chat-row" + (active ? " active" : "") + (c.kind === "main" ? " is-main" : ""),
    dataset: { id: c.id },
  },
  el("button", {
    class: "chat-link", type: "button", title: convTitle(c),
    onclick: () => { openChat(c.id); if (isNarrow()) openDrawer(false); },
  },
  c.kind === "main" ? avatarDot(c.persona, "sm") : null,
  el("span", { class: "chat-title" }, convTitle(c)),
  c.temporary ? el("span", { class: "clock", title: "Temporary chat" }, "🕒") : null,
  c.pinned && c.kind !== "main" ? el("span", { class: "pin", title: "Pinned" }, "📌") : null),
  el("button", {
    class: "row-menu icon-btn", type: "button", "aria-label": "Chat options", title: "Options",
    onclick: (e) => { e.stopPropagation(); openRowMenu(c, e.currentTarget); },
  }, "⋯"));
  return row;
}

function closeMenu() {
  const m = $("menu");
  m.hidden = true;
  m.replaceChildren();
}

function openRowMenu(c, anchor) {
  const m = $("menu");
  const item = (label, fn, cls = "") => el("button", {
    class: "menu-item " + cls, type: "button", role: "menuitem",
    onclick: () => { closeMenu(); fn(); },
  }, label);
  const items = [item("Rename", () => renameRow(c))];
  if (c.kind !== "main") {
    items.push(item(c.pinned ? "Unpin" : "Pin", () => patchConv(c.id, { pinned: !c.pinned })));
    items.push(item(c.archived ? "Unarchive" : "Archive", () => patchConv(c.id, { archived: !c.archived })));
  }
  items.push(item("Export", () => exportChat(c)));
  if (c.kind !== "main") items.push(item("Delete", () => deleteChat(c), "danger"));
  m.replaceChildren(...items);
  m.hidden = false;
  const r = anchor.getBoundingClientRect();
  m.style.top = Math.min(r.bottom + 4, window.innerHeight - m.offsetHeight - 8) + "px";
  m.style.left = Math.min(r.left, window.innerWidth - m.offsetWidth - 8) + "px";
  m.querySelector("button").focus();
}

function renameRow(c) {
  const row = document.querySelector(`.chat-row[data-id="${CSS.escape(c.id)}"]`);
  if (!row) return;
  const input = el("input", { class: "rename-input", type: "text", value: convTitle(c), "aria-label": "Rename chat" });
  const finish = async (save) => {
    if (input.dataset.done) return;
    input.dataset.done = "1";
    const t = input.value.trim();
    if (save && t && t !== convTitle(c)) await patchConv(c.id, { title: t });
    else renderList();
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
  row.replaceChildren(input);
  input.focus();
  input.select();
}

async function patchConv(id, body) {
  try {
    const c = await api(`/api/conversations/${encodeURIComponent(id)}`, { method: "PATCH", json: body });
    if (c && S.current && S.current.id === id) { S.current = { ...S.current, ...c }; renderHeader(); }
    await loadList();
    return c;
  } catch (err) {
    toast(err.message, "error");
    return null;
  }
}

async function deleteChat(c) {
  if (!window.confirm(`Delete "${convTitle(c)}"? Its messages and attachments are removed; facts already remembered stay in Memory.`)) return;
  try {
    await api(`/api/conversations/${encodeURIComponent(c.id)}`, { method: "DELETE" });
  } catch (err) { toast(err.message, "error"); return; }
  if (S.current && S.current.id === c.id) {
    if (S.activePersona) await openChat("main-" + S.activePersona); else newChat();
  }
  await loadList();
}

async function exportChat(c) {
  try {
    const r = await apiBlob(`/api/conversations/${encodeURIComponent(c.id)}/export.md`);
    downloadBlob(r.blob, r.filename || "chat.md");
  } catch (err) { toast("Export failed: " + err.message, "error"); }
}

/* ── search ───────────────────────────────────────────────────────── */
const runSearch = debounce(async (q) => {
  const box = $("search-results");
  if (!q) { box.hidden = true; box.replaceChildren(); return; }
  let r;
  try {
    r = await api(`/api/conversations/search?q=${encodeURIComponent(q)}&limit=20`);
  } catch (err) { box.hidden = false; box.replaceChildren(el("div", { class: "empty-note" }, err.message)); return; }
  if ($("search").value.trim() !== q) return;   // stale
  const results = (r && r.results) || [];
  box.hidden = false;
  if (!results.length) { box.replaceChildren(el("div", { class: "empty-note" }, "No matches")); return; }
  box.replaceChildren(...results.map((h) => el("button", {
    class: "search-hit", type: "button",
    onclick: () => {
      openChat(h.conversation_id, { focus: h.message_id || null });
      if (isNarrow()) openDrawer(false);
    },
  },
  el("span", { class: "hit-title" }, h.title || "Untitled"),
  h.snippet ? el("span", { class: "hit-snippet" }, String(h.snippet).replace(/<\/?b>|\[|\]/g, "")) : null)));
}, 250);

/* ── open / new chat ──────────────────────────────────────────────── */
async function openChat(id, { focus = null } = {}) {
  closeMenu();
  let r;
  try {
    r = focus
      ? await api(`/api/conversations/${encodeURIComponent(id)}/messages?after=${Math.max(0, focus - 1)}&limit=${PAGE}`)
      : await api(`/api/conversations/${encodeURIComponent(id)}/messages?limit=${PAGE}`);
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 401)) toast("Could not open chat: " + err.message, "error");
    return;
  }
  stopAudio();
  S.current = (r && r.conversation) || { id, kind: isMainId(id) ? "main" : "chat", persona: id.replace(/^main-/, "") };
  S.messages = (r && r.messages) || [];
  S.hasOlder = S.messages.length >= PAGE || (!!focus && S.messages.length > 0 && S.messages[0].id > 1);
  S.editing = null;
  clearPending();
  history.replaceState(null, "", `#c=${S.current.id}`);
  renderHeader();
  renderMessages();
  renderList();
  if (focus) {
    const n = document.querySelector(`.msg[data-id="${focus}"]`);
    if (n) { n.scrollIntoView({ block: "center" }); n.classList.add("flash"); setTimeout(() => n.classList.remove("flash"), 2000); }
  } else scrollToBottom(true);
}

function newChat() {
  closeMenu();
  stopAudio();
  S.current = null;
  S.messages = [];
  S.hasOlder = false;
  S.editing = null;
  S.draft = { persona: $("new-persona").value || S.activePersona, temporary: false };
  clearPending();
  history.replaceState(null, "", "#");
  renderHeader();
  renderMessages();
  renderList();
  $("input").focus();
}

async function ensureConversation() {
  if (S.current) return S.current;
  const c = await api("/api/conversations", {
    method: "POST",
    json: { persona: S.draft.persona || undefined, temporary: !!S.draft.temporary },
  });
  S.current = c;
  history.replaceState(null, "", `#c=${c.id}`);
  renderHeader();
  loadList();
  return c;
}

async function loadOlder() {
  if (!S.current || !S.messages.length) return;
  const first = S.messages[0].id;
  const r = await api(`/api/conversations/${encodeURIComponent(S.current.id)}/messages?before=${first}&limit=${PAGE}`);
  const older = ((r && r.messages) || []).filter((m) => m.id < first);
  S.hasOlder = older.length >= PAGE;
  const box = $("messages");
  const h = box.scrollHeight;
  S.messages = [...older, ...S.messages];
  renderMessages();
  box.scrollTop = box.scrollHeight - h;
}

/* ── header ───────────────────────────────────────────────────────── */
function renderHeader() {
  const c = S.current;
  const main = !!c && c.kind === "main";
  $("title").value = c ? convTitle(c) : "";
  $("title").placeholder = "New chat";
  $("main-badge").hidden = !main;
  fillPersonaSelect($("persona-pick"), c ? c.persona : S.draft.persona);
  $("persona-pick").title = main ? "Open another persona's Main chat" : "Persona for this chat";
  const temp = c ? !!c.temporary : !!S.draft.temporary;
  $("temp-toggle").checked = temp;
  $("temp-label").hidden = main;       // Main chats feed the desktop/Show memory: never temporary
  $("temp-hint").hidden = !temp;
  $("export-btn").hidden = !c;
  $("delete-btn").hidden = !c || main;
  document.title = (c ? convTitle(c) : "New chat") + " · Riko chat";
}

async function onTitleCommit() {
  const t = $("title").value.trim();
  if (!S.current) return;
  if (!t || t === convTitle(S.current)) { $("title").value = convTitle(S.current); return; }
  await patchConv(S.current.id, { title: t });
}

async function onPersonaPick() {
  const pid = $("persona-pick").value;
  const act = personaPickAction(S.current, pid);
  if (act.type === "open") await openChat(act.id);
  else if (act.type === "patch") {
    const c = await patchConv(S.current.id, { persona: act.persona });
    if (!c) renderHeader();
    else toast(`Later replies in this chat come from ${personaName(act.persona)}.`);
  } else if (act.type === "draft") {
    S.draft.persona = act.persona;
    $("new-persona").value = act.persona;
  }
}

async function onTempToggle() {
  const on = $("temp-toggle").checked;
  if (!S.current) { S.draft.temporary = on; renderHeader(); return; }
  const c = await patchConv(S.current.id, { temporary: on });
  if (!c) { renderHeader(); return; }
  toast(on ? "Temporary: this chat no longer writes memory (nothing already written is deleted)."
    : "This chat writes shared memory again from now on.");
}

/* ── messages ─────────────────────────────────────────────────────── */
function scrollToBottom(force = false) {
  const box = $("messages");
  const near = box.scrollHeight - box.scrollTop - box.clientHeight < 160;
  if (force || near) box.scrollTop = box.scrollHeight;
}

function renderMessages() {
  const inner = $("msg-inner");
  const nodes = [];
  if (S.hasOlder) {
    nodes.push(el("div", { class: "older" }, el("button", { class: "ghost", type: "button", onclick: () => loadOlder().catch((e) => toast(e.message, "error")) }, "Load older messages")));
  }
  if (!S.messages.length && !(S.stream && streamVisible())) {
    const pid = S.current ? S.current.persona : S.draft.persona;
    nodes.push(el("div", { class: "empty-chat" },
      avatarDot(pid, "lg"),
      el("h2", {}, S.current && S.current.kind === "main" ? `${personaName(pid)} — Main chat` : "How can I help?"),
      el("p", {}, S.current && S.current.kind === "main"
        ? "The desktop app and the Show talk in this chat too."
        : `Chatting with ${personaName(pid)}.`)));
  }
  const lastUser = lastIndexOfRole(S.messages, "user");
  const lastAsst = lastIndexOfRole(S.messages, "assistant");
  const lastIdx = S.messages.length - 1;
  S.messages.forEach((m, i) => {
    nodes.push(messageNode(m, {
      canEdit: i === lastUser && !S.stream,
      canRegen: i === lastAsst && i === lastIdx && !S.stream,
    }));
  });
  if (S.stream && streamVisible()) {
    S.stream.node = streamNode();
    nodes.push(S.stream.node);
  }
  inner.replaceChildren(...nodes);
  updateComposer();
}

function streamVisible() { return S.stream && S.current && S.stream.convId === S.current.id; }

function attachmentNodes(m) {
  const atts = Array.isArray(m.attachments) ? m.attachments : [];
  if (!atts.length) return null;
  const convId = m.conversation_id || (S.current && S.current.id);
  return el("div", { class: "atts" }, atts.map((a) => {
    const att = typeof a === "string" ? { id: a, name: a, kind: "text" } : a;
    if (att.kind === "image") {
      const img = el("img", { class: "att-thumb", alt: att.name || "image", title: att.name || "" });
      loadAttachment(convId, att.id).then((u) => { if (u) img.src = u; });
      img.addEventListener("click", () => img.src && window.open(img.src, "_blank", "noopener"));
      return img;
    }
    return el("button", {
      class: "att-chip", type: "button", title: "Download " + (att.name || ""),
      onclick: async () => {
        try {
          const r = await apiBlob(`/api/conversations/${encodeURIComponent(convId)}/attachments/${encodeURIComponent(att.id)}`);
          downloadBlob(r.blob, att.name || r.filename || "attachment.txt");
        } catch (err) { toast(err.message, "error"); }
      },
    }, "📄 ", att.name || "attachment");
  }));
}

async function loadAttachment(convId, attId) {
  const k = convId + "/" + attId;
  if (S.blobCache.has(k)) return S.blobCache.get(k);
  try {
    const r = await apiBlob(`/api/conversations/${encodeURIComponent(convId)}/attachments/${encodeURIComponent(attId)}`);
    const u = URL.createObjectURL(r.blob);
    S.blobCache.set(k, u);
    return u;
  } catch { return null; }
}

function toolChips(tools) {
  if (!tools || !tools.length) return null;
  const list = tools.map((t) => ({
    label: t.label || t.tool || t.name, name: t.tool || t.name,
    status: t.status || (t.error ? "error" : "done"),
  }));
  const det = el("details", { class: "tools" },
    el("summary", {}, list.length === 1 ? toolChipText(list[0]) : `🔧 ${list.length} tools used`),
    el("div", { class: "tool-list" }, list.map((t) => el("span", { class: "chip " + t.status }, toolChipText(t)))));
  return det;
}

function enhanceCode(root) {
  root.querySelectorAll("pre > code").forEach((code) => {
    try { hljs.highlightElement(code); } catch { /* unknown language: plain */ }
    const pre = code.parentElement;
    const lang = ((code.className.match(/language-([\w+#-]+)/) || [])[1]) || "";
    const btn = el("button", {
      class: "copy-code", type: "button", "aria-label": "Copy code",
      onclick: async () => {
        const ok = await copyText(code.textContent);
        btn.textContent = ok ? "Copied" : "Copy failed";
        setTimeout(() => { btn.textContent = "Copy"; }, 1500);
      },
    }, "Copy");
    const head = el("div", { class: "code-head" }, el("span", { class: "lang" }, lang), btn);
    const wrap = el("div", { class: "code-block" });
    pre.replaceWith(wrap);
    wrap.append(head, pre);
  });
}

function markdownNode(text, cls = "prose") {
  const n = el("div", { class: cls });
  md.renderInto(n, text);
  enhanceCode(n);
  return n;
}

function actionBtn(label, title, onclick, cls = "") {
  return el("button", { class: "act " + cls, type: "button", title, "aria-label": title, onclick }, label);
}

function messageNode(m, { canEdit, canRegen }) {
  if (m.role === "system") {
    return el("div", { class: "msg note", dataset: { id: m.id } }, el("span", {}, m.content), el("time", {}, shortTime(m.created_at)));
  }
  const { text, stopped } = splitStopped(m.content);
  if (m.role === "user") {
    if (S.editing === m.id) return editNode(m);
    return el("div", { class: "msg user", dataset: { id: m.id } },
      el("div", { class: "bubble" }, attachmentNodes(m), text ? markdownNode(text) : null),
      el("div", { class: "actions" },
        el("time", { datetime: m.created_at || "" }, shortTime(m.created_at)),
        m.voice ? el("span", { class: "tag", title: "spoken" }, "🎙") : null,
        actionBtn("⧉", "Copy", () => copyText(m.content).then((ok) => toast(ok ? "Copied" : "Copy failed"))),
        canEdit ? actionBtn("✎", "Edit", () => { S.editing = m.id; renderMessages(); }) : null));
  }
  const pid = m.persona || (S.current && S.current.persona);
  const speakBtn = actionBtn("🔊", "Speak", (e) => speak(m, e.currentTarget), "speak");
  if (S.audio && S.audio.msgId === m.id) speakBtn.classList.add("on");
  return el("div", { class: "msg assistant", dataset: { id: m.id } },
    el("div", { class: "who" }, avatarDot(pid, "sm"), el("span", { class: "name" }, personaName(pid))),
    toolChips(m.tools_used),
    markdownNode(text),
    stopped ? el("span", { class: "stopped" }, "■ stopped") : null,
    el("div", { class: "actions" },
      el("time", { datetime: m.created_at || "" }, shortTime(m.created_at)),
      actionBtn("⧉", "Copy", () => copyText(m.content).then((ok) => toast(ok ? "Copied" : "Copy failed"))),
      speakBtn,
      canRegen ? actionBtn("↻", "Regenerate", regenerate) : null));
}

function editNode(m) {
  const ta = el("textarea", { class: "edit-area", rows: 3, "aria-label": "Edit message" });
  ta.value = m.content;
  const save = () => {
    const t = ta.value.trim();
    if (!t) return;
    S.editing = null;
    editLast(m, t);
  };
  ta.addEventListener("keydown", (e) => {
    const k = composerKey(e);
    if (k === "send") { e.preventDefault(); save(); }
    if (e.key === "Escape") { S.editing = null; renderMessages(); }
  });
  setTimeout(() => { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); autoGrow(ta); }, 0);
  ta.addEventListener("input", () => autoGrow(ta));
  return el("div", { class: "msg user editing", dataset: { id: m.id } },
    el("div", { class: "edit-box" }, ta,
      el("div", { class: "edit-bar" },
        el("span", { class: "hint" }, "Saving reruns the reply."),
        el("button", { class: "ghost", type: "button", onclick: () => { S.editing = null; renderMessages(); } }, "Cancel"),
        el("button", { class: "primary", type: "button", onclick: save }, "Save & send"))));
}

/* the live (streaming) assistant bubble */
function streamNode() {
  const st = S.stream.state;
  const pid = st.persona || (S.current && S.current.persona);
  const node = el("div", { class: "msg assistant streaming" },
    el("div", { class: "who" }, avatarDot(pid, "sm"), el("span", { class: "name" }, personaName(pid))));
  if (st.tools.length) {
    node.append(el("div", { class: "tool-list live" }, st.tools.map((t) => el("span", { class: "chip " + t.status }, toolChipText(t)))));
  }
  if (st.thinking.length) {
    node.append(el("details", { class: "thinking" }, el("summary", {}, "Thinking aloud"),
      ...st.thinking.map((t) => markdownNode(t, "prose dim"))));
  }
  if (st.text) node.append(markdownNode(st.text));
  else if (st.status === "waiting" || st.status === "streaming") node.append(el("div", { class: "typing", "aria-label": "Thinking" }, el("span"), el("span"), el("span")));
  if (st.status === "stopped") node.append(el("span", { class: "stopped" }, "■ stopped"));
  if (st.status === "error") node.append(el("div", { class: "error-box", role: "alert" }, "⚠ " + (st.error || "error")));
  return node;
}

let rafPending = false;
function paintStream() {
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => {
    rafPending = false;
    if (!S.stream || !streamVisible()) return;
    const n = streamNode();
    if (S.stream.node && S.stream.node.isConnected) S.stream.node.replaceWith(n);
    else $("msg-inner").append(n);
    S.stream.node = n;
    scrollToBottom();
  });
}

/* ── sending / streaming ──────────────────────────────────────────── */
async function runStream(convId, open) {
  const ac = new AbortController();
  S.stream = { convId, ac, state: { ...initialStream(), persona: S.current && S.current.persona }, node: null };
  renderMessages();
  scrollToBottom(true);
  let failed = null;
  try {
    const resp = await open(ac.signal);
    await readSse(resp, (ev) => {
      if (!ev.event || ev.event === "message") return;
      S.stream.state = reduceStream(S.stream.state, { event: ev.event, data: eventJson(ev) });
      if (ev.event === "start" && S.stream.state.userMessageId) {
        const pend = S.messages.find((m) => m._pending);
        if (pend) { pend.id = S.stream.state.userMessageId; delete pend._pending; }
      }
      paintStream();
    });
  } catch (err) {
    if (err && err.name === "AbortError") S.stream.state = reduceStream(S.stream.state, { event: "abort", data: {} });
    else failed = err;
  }
  const st = S.stream.state;
  if (failed && !(failed instanceof ApiError && failed.status === 401)) {
    S.stream.state = reduceStream(st, { event: "error", data: { error: failed.message, code: failed.status || null } });
  }
  const final = S.stream.state;
  if (final.title && S.current && S.current.id === convId) {
    S.current = { ...S.current, title: final.title, title_source: "auto" };
    renderHeader();
  }
  // the stopped text is stored hub-side a moment after the disconnect
  if (final.status === "stopped") await new Promise((r) => setTimeout(r, 700));
  const keepError = final.status === "error" ? final : null;
  S.stream = null;
  if (S.current && S.current.id === convId) {
    await reloadTail();
    if (keepError) {
      $("msg-inner").append(el("div", { class: "msg assistant" }, el("div", { class: "error-box", role: "alert" },
        "⚠ " + (keepError.error || "The reply failed."))));
      scrollToBottom(true);
    }
  }
  loadList();
}

async function reloadTail() {
  if (!S.current) return;
  try {
    const r = await api(`/api/conversations/${encodeURIComponent(S.current.id)}/messages?limit=${PAGE}`);
    if (r && r.conversation) S.current = { ...S.current, ...r.conversation };
    S.messages = (r && r.messages) || [];
    S.hasOlder = S.messages.length >= PAGE;
  } catch { /* keep what we have */ }
  renderHeader();
  renderMessages();
  scrollToBottom(true);
}

async function send() {
  const ta = $("input");
  const text = ta.value;
  if (!canSend({ text, attachments: S.pending, streaming: !!S.stream, uploading: S.uploading })) return;
  let conv;
  try { conv = await ensureConversation(); } catch (err) { toast("Could not create the chat: " + err.message, "error"); return; }
  const atts = S.pending.map(({ id, name, kind, mime, size }) => ({ id, name, kind, mime, size }));
  ta.value = "";
  autoGrow(ta);
  clearPending();
  S.messages.push({
    id: -Date.now(), _pending: true, role: "user", content: text.trim(), attachments: atts,
    created_at: new Date().toISOString(), conversation_id: conv.id, persona: conv.persona,
  });
  const json = { text: text.trim() };
  if (atts.length) json.attachments = atts.map((a) => a.id);
  await runStream(conv.id, (signal) => apiStream(`/api/conversations/${encodeURIComponent(conv.id)}/chat`, { method: "POST", json, signal }));
}

async function regenerate() {
  if (!S.current || S.stream) return;
  const i = lastIndexOfRole(S.messages, "assistant");
  if (i === S.messages.length - 1) S.messages.pop();
  const id = S.current.id;
  await runStream(id, (signal) => apiStream(`/api/conversations/${encodeURIComponent(id)}/regenerate`, { method: "POST", signal }));
}

async function editLast(m, text) {
  if (!S.current || S.stream) return;
  const i = S.messages.findIndex((x) => x.id === m.id);
  if (i >= 0) S.messages = S.messages.slice(0, i);
  S.messages.push({ ...m, content: text, _pending: true });
  const id = S.current.id;
  await runStream(id, (signal) => apiStream(`/api/conversations/${encodeURIComponent(id)}/edit`, {
    method: "POST", json: { message_id: m.id, text }, signal,
  }));
}

function stopStream() {
  if (S.stream) S.stream.ac.abort();
}

/* ── speak ────────────────────────────────────────────────────────── */
function stopAudio() {
  if (!S.audio) return;
  try { S.audio.el.pause(); } catch { /* ignore */ }
  URL.revokeObjectURL(S.audio.url);
  if (S.audio.btn) S.audio.btn.classList.remove("on");
  S.audio = null;
}

async function speak(m, btn) {
  if (S.audio && S.audio.msgId === m.id) { stopAudio(); return; }   // click again stops
  stopAudio();
  const text = m.speech || splitStopped(m.content).text;
  const persona = (S.current && S.current.persona) || m.persona;
  btn.classList.add("busy");
  try {
    const r = await apiBlob("/api/tts", { method: "POST", json: { text, persona } });
    const url = URL.createObjectURL(r.blob);
    const audio = new Audio(url);
    S.audio = { el: audio, url, msgId: m.id, btn };
    btn.classList.add("on");
    audio.addEventListener("ended", () => { if (S.audio && S.audio.el === audio) stopAudio(); });
    await audio.play();
  } catch (err) {
    stopAudio();
    toast("Speak failed: " + err.message, "error");
  } finally {
    btn.classList.remove("busy");
  }
}

/* ── composer / attachments ───────────────────────────────────────── */
function autoGrow(ta) {
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 240) + "px";
}

function updateComposer() {
  const streaming = !!S.stream;
  $("send").hidden = streaming;
  $("stop").hidden = !streaming;
  $("send").disabled = !canSend({ text: $("input").value, attachments: S.pending, streaming, uploading: S.uploading });
  setStatus(S.uploading ? "Uploading…" : streaming ? "Replying… (Esc to stop)" : "");
}

function clearPending() {
  for (const p of S.pending) if (p.url) URL.revokeObjectURL(p.url);
  S.pending = [];
  renderPending();
}

function renderPending() {
  $("pending").replaceChildren(...S.pending.map((p, i) => el("span", { class: "pend " + p.kind, title: p.name },
    p.kind === "image" && p.url ? el("img", { src: p.url, alt: "" }) : el("span", { class: "ico" }, "📄"),
    el("span", { class: "pend-name" }, p.name),
    el("button", { class: "x", type: "button", "aria-label": "Remove " + p.name, onclick: () => {
      const [gone] = S.pending.splice(i, 1);
      if (gone && gone.url) URL.revokeObjectURL(gone.url);
      renderPending();
    } }, "✕"))));
  updateComposer();
}

async function addFiles(files) {
  for (const f of files) {
    const kind = attachmentKind(f);
    if (!kind) { toast(`${f.name}: unsupported file type`, "error"); continue; }
    if (kind === "image" && !S.caps.images) { toast("The current model can't see images.", "error"); continue; }
    if (f.size > LIMITS[kind]) { toast(`${f.name}: too large (max ${kind === "image" ? "8 MiB" : "256 KiB"})`, "error"); continue; }
    let conv;
    try { conv = await ensureConversation(); } catch (err) { toast(err.message, "error"); return; }
    const fd = new FormData();
    fd.append("file", f, f.name);
    S.uploading++;
    updateComposer();
    try {
      const a = await api(`/api/conversations/${encodeURIComponent(conv.id)}/attachments`, { method: "POST", body: fd });
      S.pending.push({ ...a, url: kind === "image" ? URL.createObjectURL(f) : null });
    } catch (err) {
      toast(`${f.name}: ${err.message}`, "error");
    } finally {
      S.uploading--;
      renderPending();
    }
  }
}

function onComposerFocus() {
  if (!S.current || !prewarm.should(S.current.id)) return;
  api("/api/chat/prewarm", { method: "POST", json: { conversation_id: S.current.id } }).catch(() => {});
}

/* ── live updates (events long-poll) ──────────────────────────────── */
async function fetchNew() {
  if (!S.current || S.stream) return;
  const real = S.messages.filter((m) => m.id > 0);
  const last = real.length ? real[real.length - 1].id : 0;
  const id = S.current.id;
  try {
    const r = await api(`/api/conversations/${encodeURIComponent(id)}/messages?after=${last}&limit=${PAGE}`);
    if (!S.current || S.current.id !== id || S.stream) return;
    if (r && r.conversation) { S.current = { ...S.current, ...r.conversation }; renderHeader(); }
    const have = new Set(S.messages.map((m) => m.id));
    const fresh = ((r && r.messages) || []).filter((m) => !have.has(m.id));
    if (fresh.length) {
      S.messages = [...S.messages.filter((m) => m.id > 0), ...fresh];
      renderMessages();
      scrollToBottom();
    }
  } catch { /* next event retries */ }
}

async function eventsLoop() {
  try {
    const boot = await api("/api/events?after=0&wait=0");
    S.lastSeq = (boot && boot.last) || 0;
  } catch { /* fall into the loop; it retries */ }
  for (;;) {
    let r;
    try {
      r = await api(`/api/events?after=${S.lastSeq}&wait=25`);
    } catch (err) {
      await new Promise((res) => setTimeout(res, err instanceof ApiError && err.status === 401 ? 15000 : 3000));
      continue;
    }
    if (!r) continue;
    if (typeof r.last === "number") {
      if (r.last < S.lastSeq) S.lastSeq = 0;   // hub restarted: seq starts again
      else S.lastSeq = r.last;
    }
    let listDirty = false;
    let chatDirty = false;
    let chatReload = false;
    for (const ev of r.events || []) {
      if (eventTouchesList(ev)) listDirty = true;
      if (eventTouchesChat(ev, S.current)) {
        chatDirty = true;
        if (ev.type === "history_changed") chatReload = true;
      }
    }
    if (listDirty) refreshListSoon();
    if (chatDirty && !S.stream) { if (chatReload) reloadTail(); else fetchNew(); }
  }
}

/* ── wiring ───────────────────────────────────────────────────────── */
function wire() {
  $("login-form").addEventListener("submit", submitLogin);
  $("key-btn").addEventListener("click", () => showLogin(""));
  $("theme-toggle").addEventListener("click", cycleTheme);
  $("new-chat").addEventListener("click", () => { newChat(); if (isNarrow()) openDrawer(false); });
  $("new-persona").addEventListener("change", () => { if (!S.current) { S.draft.persona = $("new-persona").value; renderHeader(); renderMessages(); } });
  $("search").addEventListener("input", () => runSearch($("search").value.trim()));
  $("show-archived").addEventListener("change", () => { S.showArchived = $("show-archived").checked; loadList(); });
  $("menu-btn").addEventListener("click", () => openDrawer(true));
  $("side-close").addEventListener("click", () => openDrawer(false));
  $("scrim").addEventListener("click", () => openDrawer(false));
  $("title").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); $("title").blur(); }
    if (e.key === "Escape") { $("title").value = convTitle(S.current); $("title").blur(); }
  });
  $("title").addEventListener("blur", onTitleCommit);
  $("persona-pick").addEventListener("change", onPersonaPick);
  $("temp-toggle").addEventListener("change", onTempToggle);
  $("export-btn").addEventListener("click", () => S.current && exportChat(S.current));
  $("delete-btn").addEventListener("click", () => S.current && deleteChat(S.current));
  const ta = $("input");
  ta.addEventListener("input", () => { autoGrow(ta); updateComposer(); });
  ta.addEventListener("focus", onComposerFocus);
  ta.addEventListener("keydown", (e) => {
    const k = composerKey(e, { streaming: !!S.stream });
    if (k === "send") { e.preventDefault(); send(); }
    else if (k === "stop") { e.preventDefault(); stopStream(); }
  });
  ta.addEventListener("paste", (e) => {
    const files = [...(e.clipboardData ? e.clipboardData.files : [])];
    if (files.length) { e.preventDefault(); addFiles(files); }
  });
  $("send").addEventListener("click", send);
  $("stop").addEventListener("click", stopStream);
  $("attach").addEventListener("click", () => $("file").click());
  $("file").addEventListener("change", () => { addFiles([...$("file").files]); $("file").value = ""; });
  const main = document.querySelector(".main");
  main.addEventListener("dragover", (e) => { if (e.dataTransfer && [...e.dataTransfer.types].includes("Files")) { e.preventDefault(); main.classList.add("dropping"); } });
  main.addEventListener("dragleave", (e) => { if (e.target === main || !main.contains(e.relatedTarget)) main.classList.remove("dropping"); });
  main.addEventListener("drop", (e) => {
    main.classList.remove("dropping");
    if (e.dataTransfer && e.dataTransfer.files.length) { e.preventDefault(); addFiles([...e.dataTransfer.files]); }
  });
  document.addEventListener("click", (e) => { if (!$("menu").hidden && !$("menu").contains(e.target)) closeMenu(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeMenu(); if (isNarrow()) openDrawer(false); }
    if (e.key.toLowerCase() === "o" && e.shiftKey && (e.ctrlKey || e.metaKey)) { e.preventDefault(); newChat(); }
  });
  window.matchMedia("(max-width: 799px)").addEventListener("change", () => openDrawer(false));
  window.addEventListener("hashchange", () => {
    const m = /^#c=([A-Za-z0-9_.-]+)/.exec(location.hash);
    if (m && (!S.current || S.current.id !== m[1])) openChat(m[1]);
  });
}

applyTheme();
wire();
if (!client.getKey()) {
  // a hub without a key is open: try once before asking
  api("/api/personas").then(() => start()).catch(() => showLogin(""));
} else start();

// test hook for tests/webchat/capture.py (read-only view of page state)
window.__webchat = { state: S };
