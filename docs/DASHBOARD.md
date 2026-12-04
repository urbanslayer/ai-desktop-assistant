## Round HOME1: the dashboard is page 1; the clock tile takes the Home page's status (owner 2026-12-04)

**Status:** implemented on branch `home1` (Android only, no hub change); device-checked on the Show 2026-12-04 (see the
ANDROID.md rounds table row HOME1).

Owner: "the main page of the show is a bit redundant. the 2nd page, with the clock, now playing and
ticker should be the front / main page. the small extra bit of info showing that the hub is online and
which persona is loaded can go in the clock widget … the date in the clock widget should have the year
as well. it also probably doesnt need the text saying Clock."

- **Page order:** dashboard 1…N, Playlists, Photo frame, More. The Home page (big clock, persona name,
  hub state) and its layout are removed. Index 0 = dashboard 1 = the start page, the page wake/presence
  returns to and the page a Settings rebuild (page count / pane side) resets to; the dots follow.
- **Clock tile:** no "Clock" heading (the face is centred in the row-1 slot, paired face 44 sp); the
  date carries the year, locale-aware from the `EEEEdMMMMy` skeleton (`DateFormat.getBestDateTimePattern`,
  en-GB "Friday 4 December 2026"); a small muted status line `● hub: online · Riko` (old Home wording:
  hub: online / hub: offline / Hub key is wrong / hub: —; persona name in the accent colour, left out
  while unknown). Time, date and status are single-line, MATCH_PARENT and ellipsized; the status line
  has a fixed measured height, so connection/persona changes only invalidate (no pager relayout).
  Row 1 keeps its size (Show 960x480: tile 15–221 px, as in DB2).
- **Status wiring:** the page subscribes to the shell's connection + persona listeners on attach and
  removes them on detach/stop (`PageHost.removeConnectionListener/removePersonaListener`; the old Home
  page never unsubscribed). A page whose layout has no clock tile never subscribes.
- **Settings entry:** the Home page's 1.5 s long-press → Settings (PIN gate in the shell) moved to the
  clock tile (only that tile; a swipe cancels it; accessibility long-click is named "Open settings").
  The gear beside the dots stays, so Settings is reachable even when the clock tile sits on page 2.
- **Migration:** nothing persisted pointed at the Home page (no stored page index, start page or
  page-order setting; tile page choices are 1-based dashboard numbers), so no data changes; index 0
  simply means dashboard 1 now. Activity recreation restores ViewPager2's own index within the new list.

## Round DB2: strip stuck on the last lyric + song progress bar (owner 2026-12-04)

**Status:** implemented on branch `db2` (Android only, no hub change). Device check on the Show 2026-12-04 (own MA player
`idle` with BONVOYAGE kept, i.e. the owner's bug state; before install the old APK still showed the
stuck lyric "♪" + last line): after `install -r` crash log empty, dashboard strip shows the live
headlines ticker (uiautomator dump taken while the marquee ran), tile bounds unchanged (transport
buttons 136–200 px), debug-only progress fake (`DebugStripReceiver -e progress 60/214`) drew the bar
under the controls unclipped, then removed; TOTAL PSS 351 MB. Real in-app/MA progress is unit-tested
only (no music was playing).

Owner: "music was playing, but the playlist had finished. the last lyric is still on screen and no news
ticker has come up." Live facts then: hub headlines answered 5 items (configured:true, one feed added
recently while the Show had last seen configured:false), the MA players route showed the Show's own
player `idle` with the last title kept (position 0.0, duration 214), and the Show did fetch the
headlines. The hub was fine; the strip never left lyrics mode.

**Root causes (each has a failing-without-fix regression test in `DashboardStripTest`):**
1. Lyrics mode was keyed on "this track has synced lines + a position clock", not on PLAYING. Music
   Assistant keeps the metadata after a queue ends and sends the in-app player the same `stopped`
   state it uses for a pause, so the in-app snapshot stayed "paused with a title" forever and the
   held line never expired.
2. After a `configured:false` (or empty / missing) headlines answer the next fetch waited the full
   `refresh_s` (15 min default), so newly added feeds took up to 15 min to reach the ticker.
   (The marquee restart after leaving lyrics mode was checked and works; a test pins it.)

**Behaviour now:**
- Lyrics only while the source plays. A pause holds the line for at most 5 min after it stopped
  (in-app: the store stamps when playback stopped; remote MA: `position_updated_at`; else the page's
  first sight of the pause).
- The source counts as ENDED — headlines (or "No timers") at once — when the hub's MA players answer
  reports this Show's own player (matched by name) `idle`/`off`/`standby`, when the in-app player
  disconnects, or when the queue moved to another player.
- Headlines are re-asked every 60 s while the last answer was unconfigured, empty or missing; the
  feeds hint goes as soon as an answer says configured.

**Progress bar (owner: "just below the playing controls on the now playing widget, a thin progress
bar for the song"):** 3 dp, accent on a muted track, full inner width of the now-playing tile, under
the transport row. Position/duration from the in-app player's DB1 progress anchor (extrapolated while
playing) or the MA players route (`position_s`/`position_updated_at`/`duration_s`); hidden when the
duration is unknown (hub Spotify, local sessions), nothing plays, or the source ended; held while
paused; a new track brings a new anchor. Cost: one pending 1 s `postDelayed` only while the page is
visible and the source plays; invalidate only when the filled pixel width changes; fixed height, no
requestLayout (the strip's no-relayout test now covers it). The cover gives way in height (85 instead
of 87 px on the Show) so the controls and the bar fit the Show's 206 px tile; layout cases at the
Show's real qualifiers (both sides), tablet and phone run with native Robolectric graphics so text
metrics match the device.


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
