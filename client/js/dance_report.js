// client/js/dance_report.js — D3 live diagnostic (docs/DANCE.md "Round D3").
// The page is the only place that knows what the groove ACTUALLY wears:
// status, intensity target, the split LOWER/UPPER weights, the live move
// and the busy REASON naming which owner holds what. buildDanceReport
// packs that into a compact JSON-safe summary; the page POSTs it to
// /control/dance-state whenever it changes, the desktop prints it and
// keeps the latest at GET /dance-state on the loopback viewer server.
// Pure module: no DOM, no fetch — testable under `node --test`.

const r2 = (v) => (Number.isFinite(v) ? +v.toFixed(2) : 0);

/** Compact summary of the page's dance truth. `st` = danceState, `s` = the
 *  last sample (null when asleep/off). */
export function buildDanceReport(st, s) {
  return {
    on: !!(st && st.on),
    status: (st && st.status) || 'idle',
    it: r2(st && st.intens ? st.intens.target : 1),   // intensity target
    w: r2(s ? s.weight : 0),
    lo: r2(s ? s.weightLower : 0),                    // hips/legs half
    up: r2(s ? s.weightUpper : 0),                    // arms/hands/head half
    move: (s && s.move) || null,
    arm: (s && s.armMode) || null,
    busy: (st && st.busyReason) || '',                // '+'-joined owner names
  };
}

/** One compact console line (the desktop prints exactly this form too). */
export function danceReportLine(r) {
  return `on=${r.on ? 1 : 0} st=${r.status} it=${r.it} w=${r.w} lo=${r.lo} `
    + `up=${r.up} move=${r.move || '-'} busy=${r.busy || '-'}`;
}

/** True when a report is worth sending: identity fields change instantly;
 *  the continuously-moving weights only when one moved >= 0.05 (a fade
 *  still reports a few times, an idle groove never spams). */
export function danceReportChanged(a, b) {
  if (!a || !b) return true;
  if (a.on !== b.on || a.status !== b.status || a.move !== b.move
      || a.arm !== b.arm || a.busy !== b.busy || a.it !== b.it) return true;
  return Math.abs(a.w - b.w) >= 0.05 || Math.abs(a.lo - b.lo) >= 0.05
    || Math.abs(a.up - b.up) >= 0.05;
}
