// Sidebar grouping (docs/WEBCHAT.md "Sidebar"): Main chats first, then
// Pinned, Today, Yesterday, Previous 7 days, Previous 30 days, Older.
// Pure: `now` is injected so tests are deterministic. Day boundaries are in
// the browser's LOCAL time zone (what "today" means to the owner).

export const GROUPS = ["Main chats", "Pinned", "Today", "Yesterday",
  "Previous 7 days", "Previous 30 days", "Older"];

function startOfDay(d) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

/** The timestamp a chat is sorted/grouped by. */
export function chatTime(c) {
  return c.last_message_at || c.updated_at || c.created_at || "";
}

/** Group label for a timestamp (ISO string) relative to `now` (Date). */
export function dateGroup(iso, now = new Date()) {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "Older";
  const today = startOfDay(now);
  const day = 86400000;
  // whole local days between the two calendar dates (DST-safe via rounding)
  const diff = Math.round((today - startOfDay(new Date(t))) / day);
  if (diff <= 0) return "Today";
  if (diff === 1) return "Yesterday";
  if (diff <= 7) return "Previous 7 days";
  if (diff <= 30) return "Previous 30 days";
  return "Older";
}

/**
 * conversations -> [{label, items}] in GROUPS order, empty groups dropped.
 * Within a group: newest first (Main chats keep persona order given by `personaOrder`).
 */
export function groupConversations(convs, now = new Date(), personaOrder = []) {
  const buckets = new Map(GROUPS.map((g) => [g, []]));
  for (const c of convs) {
    let g;
    if (c.kind === "main") g = "Main chats";
    else if (c.pinned) g = "Pinned";
    else g = dateGroup(chatTime(c), now);
    buckets.get(g).push(c);
  }
  const byTime = (a, b) => (chatTime(b) > chatTime(a) ? 1 : chatTime(b) < chatTime(a) ? -1 : 0);
  for (const [g, items] of buckets) {
    if (g === "Main chats") {
      const idx = (c) => { const i = personaOrder.indexOf(c.persona); return i < 0 ? 1e9 : i; };
      items.sort((a, b) => idx(a) - idx(b) || String(a.persona).localeCompare(String(b.persona)));
    } else items.sort(byTime);
  }
  return GROUPS.map((label) => ({ label, items: buckets.get(label) }))
    .filter((g) => g.items.length);
}

/** Short time for a message ("14:05", or "3 Dec 14:05" when not today). */
export function shortTime(iso, now = new Date()) {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "";
  const d = new Date(t);
  const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  if (startOfDay(d) === startOfDay(now)) return hm;
  const mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.getMonth()];
  const y = d.getFullYear() === now.getFullYear() ? "" : ` ${d.getFullYear()}`;
  return `${d.getDate()} ${mon}${y} ${hm}`;
}
