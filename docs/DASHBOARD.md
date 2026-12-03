
## Round DB1: the full-width info strip (owner request 2026-12-03)

**Status:** implemented 2026-12-03 on branch `db1` (hub + Android; not deployed). Hub: strip
settings `GET/PUT /api/dashboard/strip` + web Settings card "Dashboard strip", `GET
/api/dashboard/headlines`, `GET /api/dashboard/lyrics`, MA players `position_s` /
`position_updated_at` / `duration_s` (docs/API.md "Dashboard info strip"). Android: the strip
replaced the Timers tile (saved `timers=N` layouts read as `strip=N`; Settings row "Info strip").
Device check on the Show with the OLD hub (routes 404 → "No timers", logged once, retried every
5 min): crash-free; debug A/B (DebugStripReceiver, fake headlines vs empty) fps 15 both, PSS
within ±3 MB, app RenderThread 6 → 18 % and main 12 → 16 % of one core while the ticker runs.
Lyrics and live headlines still need the hub deploy and a device re-check.

**Implementation notes (deviations, reviewer please confirm):**
- The marquee is ONE TextView moved by ONE ValueAnimator, but stepped at 30 steps/s through a
  draw-time canvas offset instead of `translationX`. On the device, `setTranslationX` notifies
  accessibility on every change, so `uiautomator dump` never reached idle ("could not get idle
  state"), which broke the dump-before-screencap rule. Per-vsync translationX also cost the
  RenderThread ~20 % of a core, against ~12 % at 30 steps/s. Neither version ever lays out.
- The strip row has a fixed height (76 dp); chips have a fixed width per timer set, and lyric
  lines are fixed-size single lines. A Robolectric test counts global layouts while the strip
  animates and swaps lyrics (≤ 1, with a live-counter sanity check).
- The Show had no timer stop before DB1, so a chip tap calls the hub's existing `DELETE
  /api/timers/{id}` (pending or ringing).
- In-app lyrics query without a duration (lrclib `/api/get` takes it as optional). Spotify/local
  sessions carry no position, so they fall through to headlines.

Owner: "change the timers widget, since it doesnt even fit the screen properly, so have it run across
both the time/date and the now playing widget and put lyrics in it if something is playing, something
set from the hub - a scrolling ticker of headlines etc from specific configured websites or something
similar … that needs fixing now."

### Today (Show, 960x480 @195dpi, avatar on the left)

- Row 1: Clock tile and Now-playing tile.
- Row 2: the Timers tile. It stops ~135 px short of the Now-playing tile's right edge, because it keeps
  clear of the floating mic (96 dp, bottom-right corner).
- The mic actually sits BELOW row 2, next to the gear/dots row, so the reserve is wasted. The tile
  looks broken.

### Layout

- Row 2 becomes ONE **info strip** spanning the full width of row 1: the left edge of Clock to the
  right edge of Now-playing, identical edges.
- The mic, gear and dots stay where they are, with no overlap. Pairwise-disjoint rects are checked at
  the Show's real density for both avatar sides, plus the tablet and the phone.
- The strip replaces the Timers tile everywhere the dashboard layout used it. The tile picker offers
  "Info strip" (old saved layouts with TIMERS migrate to it).

### What the strip shows, by priority

1. **Timers.** Running or ringing timers sit as compact chips at the strip's left ("Pasta 4:12"; a
   ringing chip highlighted, tap = existing stop behaviour). The rest of the strip shows 2 or 3.
2. **Lyrics,** while the tile's now-playing source is playing and synced lyrics exist.
   - Show the current line large and the next line dim, timed to the playback position.
   - Paused: hold the line. A track change fetches new lyrics.
   - Instrumental, no synced lyrics, or the lyrics are off: fall through to 3.
3. **Headlines ticker:** one continuous right-to-left marquee of "Source · Headline" from the feeds
   configured on the hub. Pause it while the page is hidden.
4. **Nothing to show:** "No timers" in muted text (with a hint to add feeds on the hub page when none
   are configured).

### Hub

- Settings page section "Dashboard strip":
  - RSS/Atom feed URLs (list), headlines per feed (default 5) and refresh interval (default 15 min).
  - Lyrics on/off (default on).
  - Rows show stored values.
- `GET /api/dashboard/headlines` returns `{items:[{source,title}], updated}`.
  - Fetch per feed with the existing fetch_page SSRF guard: public hosts only unless
    RIKO_ALLOW_PRIVATE_FETCH; no redirect to private hosts.
  - Size cap 1 MB; timeout 10 s.
  - Safe XML parse with no entity expansion (defusedxml if already a dependency, else a stdlib parser
    with DTDs rejected).
  - Titles are stripped of HTML and capped at 200 characters.
  - A failed feed keeps its last good items and logs once.
- `GET /api/dashboard/lyrics?title=&artist=&album=&duration=` returns
  `{found, instrumental, synced:[{t_ms,line}], source:"lrclib"}`.
  - Uses lrclib.net (`/api/get`, then `/api/search` fallback). Checked live: FUBUKI, One Last Kiss
    and Lion all have synced lyrics.
  - Send a descriptive User-Agent; never send the hub key or HA token.
  - Cache per normalised track: hits 30 days, misses 1 day, held in the hub store.
  - Honour the lyrics on/off setting.
- The MA players route gains `position_s` + `position_updated_at` + `duration_s` for the lyrics timing
  of non-Show players.

### Android

- The strip takes its playback position from the Show's in-app Sendspin player (its metadata
  progress, extrapolated while playing) or from the MA players route for a remote player.
- Animation stays cheap on a 1 GB Show:
  - The marquee is one TextView animated via translationX (GPU-composited); no per-frame layout.
  - Lyric lines swap at their timestamps with no per-frame text work.
  - Everything stops when the page is hidden.
- Measure on the device: page fps, TOTAL PSS and CPU with the strip on (lyrics plus headlines) and
  off. PSS should stay within +10 MB of off, and fps must not drop by more than ~20%.
