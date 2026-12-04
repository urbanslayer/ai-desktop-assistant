// Small pure policies used by the page (unit-tested in tests/webchat/).

/**
 * Composer keydown -> "send" | "newline" | null (null = let the browser act).
 * Enter sends, Shift+Enter is a newline, IME composition never sends,
 * Escape while streaming stops.
 */
export function composerKey(e, { streaming = false } = {}) {
  if (e.isComposing || e.keyCode === 229) return null;
  if (e.key === "Escape" && streaming) return "stop";
  if (e.key !== "Enter") return null;
  if (e.shiftKey) return "newline";
  if (e.ctrlKey || e.metaKey || e.altKey) return "send";
  return "send";
}

/** May the composer send now? */
export function canSend({ text, attachments = [], streaming, uploading = 0 }) {
  if (streaming || uploading > 0) return false;
  return String(text || "").trim().length > 0 || attachments.length > 0;
}

/**
 * Prewarm limiter: at most once per `intervalMs` per chat key.
 * Returns {should(key, now) -> bool} that records the fire when true.
 */
export function createPrewarmLimiter(intervalMs = 60000) {
  const last = new Map();
  return {
    should(key, now = Date.now()) {
      const k = key || "draft";
      const t = last.get(k);
      if (t !== undefined && now - t < intervalMs) return false;
      last.set(k, now);
      return true;
    },
  };
}

/**
 * Persona picker in the chat header (owner decision 2):
 * a Main chat can't switch persona - picking another persona OPENS that
 * persona's Main chat; a normal chat PATCHes its persona; a draft (not yet
 * created) chat just changes the pending persona.
 */
export function personaPickAction(conv, personaId) {
  if (!personaId) return { type: "none" };
  if (!conv) return { type: "draft", persona: personaId };
  if (conv.persona === personaId) return { type: "none" };
  if (conv.kind === "main") return { type: "open", id: "main-" + personaId };
  return { type: "patch", persona: personaId };
}

/** Is `id` a Main chat id? */
export const isMainId = (id) => typeof id === "string" && id.startsWith("main-");

/**
 * Should a hub event refresh the open chat's messages?
 * Covers conversation_changed {id}, turn_finished/history_changed for Main
 * chats (desktop/Show turns carry `persona` and maybe no conversation_id).
 */
export function eventTouchesChat(ev, conv) {
  if (!conv || !ev) return false;
  if (ev.conversation_id) return ev.conversation_id === conv.id;
  if (ev.type === "conversation_changed") return ev.id === conv.id;
  if (conv.kind !== "main") return false;
  if (ev.type === "turn_finished" || ev.type === "history_changed") {
    return (ev.persona || ev.persona_id) === conv.persona;
  }
  return false;
}

/** Does a hub event change the sidebar list? */
export function eventTouchesList(ev) {
  return !!ev && (ev.type === "conversation_changed" || ev.type === "turn_finished" ||
    ev.type === "state_changed");
}

export const STOP_MARKER = " …(stopped)";

/** Split a stored reply into {text, stopped} (marker shown as a badge). */
export function splitStopped(content) {
  const s = String(content ?? "");
  if (s.endsWith(STOP_MARKER)) return { text: s.slice(0, -STOP_MARKER.length), stopped: true };
  if (s.endsWith("…(stopped)")) return { text: s.slice(0, -"…(stopped)".length).trimEnd(), stopped: true };
  return { text: s, stopped: false };
}

/** Index of the last message with a role (or -1). */
export function lastIndexOfRole(messages, role) {
  for (let i = messages.length - 1; i >= 0; i--) if (messages[i].role === role) return i;
  return -1;
}

/** Stable pastel-ish hue for a persona's initial circle. */
export function personaHue(id) {
  let h = 0;
  for (const ch of String(id || "")) h = (h * 31 + ch.codePointAt(0)) % 360;
  return h;
}

/** Classify a File for upload: "image" | "text" | "document" | null (unsupported). */
const TEXT_EXT = ["txt", "md", "csv", "tsv", "json", "log", "py", "js", "ts", "yaml", "yml",
  "toml", "html", "xml", "ini", "sh"];
// WC4 (docs/WEBCHAT.md "WC4: document attachments"): the hub extracts their text
export const DOCUMENT_EXT = ["pdf", "docx", "docm", "xlsx", "xlsm", "xls", "ods", "odt", "odp",
  "pptx", "epub", "rtf", "doc", "ppt"];
const SPREADSHEET_EXT = ["xlsx", "xlsm", "xls", "ods", "csv", "tsv"];
const IMAGE_MIME = ["image/png", "image/jpeg", "image/webp", "image/gif"];
const extOf = (name) => {
  const n = String(name || "").toLowerCase();
  return n.includes(".") ? n.split(".").pop() : "";
};
export function attachmentKind(file) {
  const type = String(file.type || "").toLowerCase();
  if (IMAGE_MIME.includes(type)) return "image";
  const ext = extOf(file.name);
  if (DOCUMENT_EXT.includes(ext)) return "document";
  if (TEXT_EXT.includes(ext) || type.startsWith("text/")) return "text";
  return null;
}
export const LIMITS = { text: 256 * 1024, image: 8 * 1024 * 1024, document: 20 * 1024 * 1024 };
export const LIMIT_LABELS = { text: "256 KiB", image: "8 MiB", document: "20 MiB" };

/** The file input's `accept` list: (images +) text + document extensions. */
export function acceptList(images = true) {
  return [...[...TEXT_EXT, ...DOCUMENT_EXT].map((e) => "." + e), ...(images ? IMAGE_MIME : [])].join(",");
}
export const ACCEPT = acceptList(true);

/** Chip icon for an attachment {name, kind}: 📊 spreadsheets, 📄 other documents/text. */
export function attachmentIcon(att) {
  if (att && att.kind === "image") return "🖼️";
  return SPREADSHEET_EXT.includes(extOf(att && att.name)) ? "📊" : "📄";
}
