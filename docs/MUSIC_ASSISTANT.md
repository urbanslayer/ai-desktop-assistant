# Music Assistant: full TIDAL playback on the Show without the TIDAL app

Status: DONE 2026-12-02 (MA1, MA1b, MA1c hub, deployed; MA2, MA2b Android on the Show). Reviewer live
check: a full TIDAL track played on "Riko Show" through HA `music_assistant.play_media` (state playing,
title matched, pause OK), and the chat "play … on the Show" played through MA. MA1c redirects
spotify_play/control/transfer that name the Show (or come from it) to MA. Pending: the owner hears
ducking on real music, then uninstalls the TIDAL app from the Show.
Round MA1d (hub, 2026-12-03): Music Assistant searches first for the Show (library playlists, catalogue
best match), the TIDAL catalogue is the fallback; shuffle/repeat verified. Merged-ready, not deployed.
Round MA2d (Android, 2026-12-03, branch `ma2d-android`): the tile's cover follows the TRACK, not the stream (owner bug: pause wiped the cover and play never brought it back). Captured on the Show: MA pauses with server state `stopped` (track metadata kept) + `stream/end roles=[player]` (artwork stream NOT ended), resumes with `server/activate activities=[PLAYBACK]` + a player-only `stream/start` and never re-sends the image; a new connection gets the image ~0.5 s after its `stream/start`. The cover now survives stream end/start, artwork-cleared and brief reconnects, is replaced by new art, and drops only on a track change without fresh art (5 s grace), a stop with no track, or player stop/disable. No explicit artwork re-request exists in the protocol (only a client/state channel-config change would trigger one), so none is sent. Verified on the Show (pause 3 s / resume: cover kept), crash-free, PSS 341 MB.
Round MA2c (Android, 2026-12-03, branch `ma2c-android`): the Show's dashboard now-playing tile shows the
in-app Sendspin player (owner bug: MA played on "Riko Show" while the tile said nothing). `music/InAppNowPlaying.kt`
holds title/artist/album, the server's playback state and a tile-sized RGB_565 cover (raw bytes never kept);
source order in-app playing > local playing > hub playing > in-app paused > local paused > hub paused > empty;
tile buttons use the Sendspin controller role (no hub); a track skip re-renders at once. The vendored client now
claims `artwork@v1` in low-memory mode at 160 px, album channel only (third_party README). On the Show: title,
artist, album, cover and pause icon matched MA's track after a restart, and the next track replaced it on its own; TOTAL PSS 357 MB. Buttons not pressed on
the device (owner listening) — covered by unit tests only.

Round MA4 (desktop + hub, 2026-12-03, branch `ma4`): the PC plays TIDAL through Music Assistant via the
official MA desktop companion's player, TIDAL Hi-Fi is the fallback. Implemented and tested, not deployed;
owner live check pending (details in "Round MA4" below).

Round MA6a (hub + desktop, 2026-12-03, branch `ma6a`): TIDAL-preferred provider ranking in Music Assistant
picks (Spotify when the owner says Spotify), Spotify requests for any MA player go through MA, and the
desktop's own Spotify player (Soloist/spotifyd) is removed. Implemented and tested, not deployed; owner live
check pending (details in "MA6a status" below).

## Why

The TIDAL Android app (T2 hand-off) costs 50–135 MB on the 1 GB Echo Show 5. It took part in the
MEM1 lmkd kill (docs/ANDROID.md "MEM1"), and its portrait UI takes over the screen. TIDAL's
third-party Player SDK has historically played 30 s previews only.

The new path moves TIDAL off the Show:

- **Music Assistant (MA)** runs as a Home Assistant add-on. Its TIDAL provider logs in with the
  owner's account and streams full tracks.
- The Show becomes a thin **Sendspin** player inside Riko's own app (Sendspin is MA's native
  streaming protocol).
- Riko's hub keeps its TIDAL catalog search (hub/tidal.py, unchanged) and tells MA what to play,
  through Home Assistant's `music_assistant.*` actions with the HA token the hub already holds.

## Owner decisions (2026-12-02)

- The Show plays through Music Assistant. **The TIDAL-app hand-off is removed from the Android app**
  (TidalHandoff, the `com.aspiro.tidal` package query, the TIDAL status row/chip, and
  `tidal_play_local` on Android). The owner uninstalls the TIDAL app from the Show once a full track
  has played through MA.
- Search stays in Riko (hub TIDAL catalog search). MA search is only a fallback. *(Superseded for
  MA targets by round MA1d: Music Assistant searches first, the TIDAL catalogue is the fallback.)*
- The desktop keeps TIDAL Hi-Fi and its `tidal_play_local` (round T3), unchanged.

## Owner setup (HA UI, not code)

1. HA Settings → Add-ons → Music Assistant → install and start.
2. In the MA web UI: Settings → Providers → add **TIDAL** and log in.
3. HA Settings → Devices & services: add the **Music Assistant** integration (usually auto-discovered).
4. The Show's player appears in MA (Settings → Players) as **"Riko Show"**. Enable it if MA lists it
   as disabled. Its HA entity then appears as `media_player.riko_show` (or similar).

**The Show needs no owner step (MA2, verified live 2026-12-02 against MA 2.10.15).** Riko advertises
`_sendspin._tcp` ("Riko Show", port 8928, TXT `path=/sendspin`). MA's Sendspin provider finds it and
connects within about a second. The Noise handshake runs with the sentinel PSK. The Show's
`client/hello` offers `unpaired_access.enabled: true`, so MA's `_auto_trust_guest_access` approves the
playback-only player itself (admission `AWAITING_APPROVAL` → `READY`, roles player/controller/
metadata). No pairing and no PIN are needed. The player id is the Show's Sendspin public key, kept in
the app's encrypted store, so MA sees the same player after restarts and reinstalls (`-r`).

- If mDNS doesn't cross the network, set the Show's Settings → Music → "Music Assistant server" to
  `ws://<MA host>:8927/sendspin`. The Show then dials MA instead of advertising (verified live too).
- If a SECOND Sendspin server takes the Show over (e.g. a `sendspin serve` test party), MA is told
  `another_server`. MA then does not reconnect on mDNS, and per the Sendspin spec a client that said
  `another_server` should not be waited for either way. Since round MA2b the Show fixes this itself: when
  the displacing server goes away, the Show dials MA back (see "Round MA2b" below). Before MA2b it sat at
  "searching for Music Assistant" until the owner restarted MA.

Nothing new goes into eve's `.env`: the hub reuses `RIKO_HA_URL` / `RIKO_HA_TOKEN`.

**Verified live 2026-12-02 (reviewer probe):**

- The MA add-on is server 2.10.15 (schema 65), with the TIDAL provider configured by the owner.
- MA advertises over mDNS on the LAN: `_mass._tcp` (API/web :8095, `homeassistant_addon=True`) and
  `_sendspin-server._tcp` (port 8927, TXT `path=/sendspin`). So the Show can DIAL the server it
  discovers, as well as being found through its own NSD advert.
- The HA **integration** (step 3) was NOT added yet: `music_assistant` is absent from
  `GET /api/config` components, `integration_entities('music_assistant')` is empty, and HA exposes no
  `music_assistant` services. MA1's real-capture fixtures follow once it is added.
- Real host addresses stay out of tracked files (public fork).

## Round MA1 (hub)

Files: new `hub/music_assistant.py`, `hub/tools/tidal_tools.py` (routing hook), `hub/server.py`
(status route + registration field passthrough only), `hub/static/index.html` (status line in the
TIDAL card), `docs/API.md`, `tests/test_hub_music_assistant*.py`, fake under `tests/`.

1. **MA client over HA REST** (`hub/music_assistant.py`):
   - **Available** = HA configured AND `music_assistant` in `GET /api/config` `components` (cache 60 s).
   - **Players:** read from `GET /api/states`. Prefer the HA template `integration_entities('music_assistant')`
     through `POST /api/template` if it works; otherwise use an attribute MA sets. Each player has
     `entity_id`, `name` (friendly_name), `state`, and `media_title`/`media_artist`.
   - **Play:** `POST /api/services/music_assistant/play_media` with `{entity_id, media_id, media_type,
     enqueue: "replace"}`.
     - `media_id`: the form MA resolves for TIDAL items. Verify it in the MA server source
       (`music_assistant/helpers/uri.py` and the TIDAL provider) at the current release tag. Candidates are
       `tidal://track/<id>` and the `https://tidal.com/browse/<kind>/<id>` URL. Pin the chosen form with a
       comment citing the source file + tag.
     - Artist → play the artist's top tracks/radio as MA supports it (`radio_mode` where valid), else
       the plain "can't play an artist directly" line.
   - **Fallback:** if TIDAL catalog search is unavailable, MA's own search through
     `music_assistant.search` (`?return_response`).
   - **Transport:** HA `media_player.media_play`/`media_pause`/`media_next_track`/`media_previous_track`
     /`volume_set` on the player entity.
   - **Effects are verified:** read the entity state ~2 s after play. The tool result says "Playing <title>
     on Riko Show" only when `state == playing` and the title matches; otherwise "Sent to Music
     Assistant, not confirmed playing yet."
2. **Routing in `tidal_play`:** a client may register `music_player: {"kind": "sendspin", "name":
   "<player name>"}` (the Show does from MA2 on).
   - Target choice stays as T3 defines it (the asking client, then a named device, then the most recent).
   - If the chosen client carries `music_player` AND MA is available, find the MA player whose
     friendly_name equals that name (case/space-insensitive) and play there.
   - If MA is available but no player matches, the plain line is "Music Assistant doesn't see the
     Show's player yet — check Settings → Players in Music Assistant."
   - Clients with `tidal_play_local` (the desktop) are unchanged.
   - "Play X on the Show" while the Show app is offline but its MA player exists still plays through
     MA (the player name is remembered from the last registration).
3. **Pause/next on the Show:** extend whichever music-control tool the hub already offers for
   "pause"/"skip". When the target is a `music_player` client, use the HA transport above.
4. **`GET /api/music-assistant/status`** returns `{configured, available, players:[{entity_id, name,
   state}]}`, read-only and behind the hub key. The web TIDAL card shows one line: "Music Assistant:
   not installed / ready — players: …".
5. **Tests:**
   - Build a fake HA from HA's documented service/REST shapes and MA's action docs.
   - Mark it "contract-built, replace with a real capture after the owner installs MA" in a comment.
     The reviewer captures real responses after install.
   - Assert the exact `play_media` body, the media_id form, routing, the not-installed/no-player lines,
     and that no token goes to a non-HA host.

## Round MA2 (Android)

**Status (2026-12-02, branch `ma2-android`): implemented and on the Show; MA playback driven from
MA/HA is still to be checked by the reviewer (MA's API needs a token this round did not have).**

- Toolchain: AGP 8.13.1, Kotlin 2.2.21, Gradle 8.14.3, compileSdk 36. targetSdk stays 30.
- Library: SendSpinDroid `:shared` + `:player` vendored under `android/third_party/sendspin/`. Its
  README lists the local changes (build scripts, a quiet-DEBUG logging shim). No native code.
- `music/SendspinPlayer.kt` is hosted in the kiosk process with no service, focus or MediaSession.
  `RikoSendspinHost` keeps the identity, pairing PSK and trust records in the encrypted store.
  `LocalDuck` ducks the player while her clips play (FocusGuard → 0.2 × gain) and restores on every
  clip terminal and on a persona switch.
- Registration: `music_player: {"kind":"sendspin","name":"Riko Show"}`. `music_default` is "tidal"
  for Music Assistant (the hub's TIDAL catalogue played through MA) or "spotify". The hub's current
  `music_default_prompt` only speaks the TIDAL line while a `tidal_play_local` tool is offered, so MA1
  must relax that.
- Removed: TidalHandoff and its tests, `tidal_play_local`, the `com.aspiro.tidal` query, the TIDAL
  status row/strings/chip, and the reclaim hand-off grace.
- Settings → Music shows stored values on every row: Music Assistant player (on/off plus a live
  status line), player name, optional server URL, stream codec (FLAC default / Opus), default service
  (Music Assistant / Spotify).
- Device results: see docs/ANDROID.md "Music Assistant player (MA2)".

Files: `android/**` only (plus `docs/ANDROID.md` "Music Assistant" status lines).

1. **Sendspin player library:** vendor SendspinDroid's `:shared` + `:player` modules (MIT,
   github.com/chrisuthe/SendSpinDroid, pin commit `67b9dac07c052ae319d5b22b01f235ab0ab0c7e3`).
   - Put them under `android/third_party/sendspin/` with its LICENSE and a README naming the commit
     and any local changes. Don't take its `:app`.
   - Toolchain: it needs Kotlin 2.x/KMP, compileSdk 36 and JDK 21 (installed). Bump the app's toolchain
     (AGP/Kotlin/Gradle wrapper/compileSdk; **targetSdk stays 30**) as its OWN first commit, with the
     full existing gate green before any feature code.
   - Check every native/JNI piece is armeabi-v7a-safe (the Show is 32-bit only). Its decoders appear to
     be Kotlin + MediaCodec.
2. **`music/SendspinPlayer.kt`:** host the engine in the kiosk process, started by KioskSession when
   Settings → Music → "Music Assistant player" is on (default on).
   - Player name "Riko Show" (editable, fixed default; never the persona name).
   - Discovery: advertise over NSD (the library's `NsdAdvertiser`, server-initiated) so MA finds the
     Show with no config. An optional "Music Assistant server" URL row covers networks where mDNS fails.
   - Find out from the library + Sendspin spec + MA source whether MA requires pairing/Noise keys,
     and document any owner step in this doc's "Owner setup".
   - Codec preference FLAC; record CPU for FLAC vs Opus on the device and keep the cheaper one.
   - Must not request audio focus in a way that pauses on her clips.
3. **Ducking:** while any of her clips plays, the Sendspin player's local output volume drops to the
   same duck level the app uses today, and is restored in a `finally` on ended/error/stopped/persona
   switch. Report volume/mute to the server as the protocol expects.
4. **Registration:**
   - Register `music_player: {"kind":"sendspin","name":<player name>}` while the player is enabled.
   - **Remove** `tidal_play_local` from Android, plus TidalHandoff, the `<queries>` TIDAL entry, the
     TIDAL status row/strings/chip, and the TidalHandoff tests.
   - Keep the generic MediaWatch layer and IdlePlayerReaper (other apps like Spotify may still exist);
     drop only TIDAL-specific hand-off markers. Update KioskReclaimPolicy tests accordingly.
   - `prefs.music_default` options become Music Assistant / Spotify.
5. **Dashboard:** no new tile. The owner can pin the MA player entity as an HA media tile (existing
   dashboard pinning). Note this in the docs.
6. **Device acceptance (Show on USB), against the owner's REAL Music Assistant** (discovered over mDNS):
   - The "Riko Show" player must appear in MA (check through the MA web API/UI or, once the HA
     integration exists, `GET /api/states` through the hub probe recipe).
   - Playback checks: play a full track, pause/resume, stay ducked while Riko speaks and then restore,
     and recover after the connection drops (toggle the player off/on in Riko's Settings; never restart
     the owner's add-on).
   - Audible tests play at MA player volume ≤ 15 %, a few short runs only (it sounds in the owner's
     home). If driving playback needs an MA API token you don't have, stop at "player discovered and
     connected" and report. The reviewer runs the audible check through HA.
   - Measure `dumpsys meminfo dev.riko.companion` TOTAL PSS idle vs playing for 5 min with the live
     avatar, and CPU% from `top`. No lmkd kills in `logcat -b events`.
   - Report the numbers.
   - Never uninstall apps, clear app data, or change device settings.

## Round MA2b (Android)

Follow-up round, 2026-12-02, after the reviewer's live session: MA (2.10.15, HA add-on) stopped dialing the
Show's `_sendspin._tcp` advert for good after a test `sendspin serve` server had taken the player over —
the Show advertised, MA saw it, and nothing connected. So the Show cannot depend on a server finding it;
it now finds the server itself.

**Policy** — `app/src/main/java/dev/riko/companion/music/ServerLink.kt` (pure policy, no Android, unit-tested
with a fake clock and fake I/O) driven by `SendspinPlayer`; `ServerBrowser.kt` is its mDNS half:

- Browse `_sendspin-server._tcp` (Sendspin `connection.md` "Client Initiated Connections"). The owner's MA
  advertises it itself — no owner config. Several servers: prefer a name/TXT saying "Music Assistant",
  then the lowest instance name, so the choice is stable.
- First 10 s: advertise `_sendspin._tcp` and let MA dial (the MA2 behavior, unchanged). Nothing came by
  ~10 s: withdraw the advert and dial the found server (`ServerBrowser` → `SendSpin.connect(host, port,
  path)`, same client-initiated path as the manual URL).
- Reconnect: a dial refused/failed/dropped retries with 5 s doubling to a 60 s cap; a server appearing on
  mDNS cuts the wait short. After ~3 min with nothing found (or after a server went away with nothing left
  to dial) the advert goes back up so a server can still find us.
- `another_server`: when a server we hold goes away and MA is known, the policy returns to dialing — the
  client comes back to MA itself instead of waiting for MA to notice it (spec: after
  `client/goodbye another_server` the server SHOULD NOT auto-reconnect).
- One connection at a time (spec: "Clients MUST use exactly one of the two methods at a time"): the
  inbound acceptor is closed whenever we dial, and the advert is down while a client-initiated connection
  is in use; if both a dial and an inbound connection come up at once, the first is kept and the other is
  told `client/goodbye another_server`.
- Settings → Music → "Music Assistant server" set → that URL only (MA2 behavior unchanged, no browse/
  advert); empty → everything above. Status row: `searching for Music Assistant`,
  `dialling <server>`, `connected to <server>` / `disconnected — dialling <server> in Ns`, truthful.

**Verified live 2026-12-02 (device, owner's MA 2.10.15, no `sendspin serve` running):** after
`am force-stop` + start at 21:43 UTC the log shows — 21:43:06 `browsing _sendspin-server._tcp.`, 21:43:07
`found server 'Music Assistant (...)' at :8927/sendspin`, 21:43:09 advert up, 21:43:16 (grace over)
`dialling Music Assistant (...)` → Noise handshake → `server/hello: name=Music Assistant (...)` →
`server/activate accepted ... roles=[player@v1, controller@v1, metadata@v1]` → `Admission state: READY`;
`_sendspin._tcp` browse then shows no Riko advert (withdrawn, as spec'd); still the same connection with
no retries 3 min later; crash buffer empty; TOTAL PSS 338 MB idle (GL avatar unchanged, same as MA2).
"Riko Show" availability in Home Assistant + audible playback are the reviewer's checks.

## Round MA1d (hub)

Live evidence, 2026-12-03 (Show player `media_player.riko_show`, MA 2.10.15, owner's TIDAL account in MA):

- "play hide and seek by i-dle on the show" → `tidal_play {query_or_id: 'Hide and Seek (G)I-DLE', device:
  'the Show'}`. The hub's TIDAL developer catalogue found only Imogen Heap and covers; retries then hit
  `TidalQuota` three times. MA's own `music_assistant.search` with the same name finds `HIDE AND SEEK` by
  `i-dle` (`tidal--<instance>://track/<id>`) first time, and so does `{name: 'hide and seek', artist:
  'i-dle'}`.
- "shuffle my anime playlist on the show" → `find_tools('shuffle TIDAL playlist playback control')`
  found no shuffle, so she said only Spotify can shuffle. The playlist is in MA's library
  (`music_assistant.get_library {media_type: playlist, search: 'anime'}` → `library://playlist/13`
  "Anime"), and the HA player supports `SHUFFLE_SET`/`REPEAT_SET` (attributes `shuffle`, `repeat`).

**Search order for Music Assistant targets** (`MusicAssistant.ma_resolve`, hub/music_assistant.py):

1. Exact TIDAL ids (4–12 digits, playlist UUID) skip MA and go to the TIDAL catalogue as before
   (`tidal://<kind>/<id>`).
2. A playlist request (`kind=playlist`, or the word "playlist(s)" in the query) → `music_assistant.get_library`
   `{config_entry_id, media_type: "playlist", search: <name with my/the/playlist dropped>, limit: 5}`
   (`?return_response`; answer `service_response.items`). The pick is by normalised name: an exact match
   first, else the shortest name containing the request. Its `uri` (`library://playlist/<n>`) goes to
   `play_media` verbatim, and the line says "your playlist “Anime”". If the library has no match, MA's
   catalogue `search` with `media_type: ["playlist"]` is tried next.
3. Everything else → one `music_assistant.search` `{config_entry_id, name, media_type: [<kind or track>],
   limit: 5}`, plus `artist` as a separate field when the query reads "X by Y" or the model passed `artist`.
   `pick_hit` takes the best row. The title must match (the hit's title words, also without its
   `(…)`/`[…]` parts, all in the query, or the query's title words all in the hit's title + version).
   Every leftover query word must then be explained by the hit's version or artist: compact
   comparison, so "(G)I-DLE" ≈ "i-dle". Filler words or one stray letter are also allowed. An artist
   match ranks higher, and an explicit artist that doesn't match rejects the row. So a same-title cover
   is never picked over the asked-for artist, and with only covers MA gives no confident match.
4. No confident MA match → the TIDAL developer catalogue (`resolve_play`) as before. If the catalogue is
   unavailable (not configured / upstream / **quota** / not connected), MA's top hit plays instead, so a
   TIDAL quota error is never the final answer while MA can search. "TIDAL found nothing" with no MA
   match stays a plain error.

The desktop's TIDAL Hi-Fi (`tidal_play_local`) is unchanged: it needs numeric TIDAL ids, so the
catalogue stays primary there and no HA call is made.

**Shuffle / repeat.** `tidal_play` takes optional `shuffle` (bool), `repeat` (`off|all|one`) and `artist`.
For an MA target the hub sends `media_player.shuffle_set {entity_id, shuffle: true}` and/or
`media_player.repeat_set {entity_id, repeat}` BEFORE `play_media` (MA's queue keeps the setting and shuffles
the replaced queue). After the settle it reads the entity's `shuffle`/`repeat` attributes: the line says
", shuffled" / ", repeat one" only when they confirm it, otherwise "(shuffle not confirmed)". Result fields
`shuffle` (verified bool) and `repeat`. **Hub-side backstop:** if the owner's own words this turn
(`user_text`) ask for shuffle ("shuffle", "shuffled", "on random", "random order", without a negation like
"don't shuffle"/"shuffle off"), shuffle is applied even when the model didn't pass it. Only `shuffle: true`
is acted on (a model-filled `false` never un-shuffles the owner's queue). `spotify_control` gains
`shuffle` and `repeat` on the MA path: a named Show (any non-unavailable state) or the asking client's
playing/paused player. `value` true/false (missing = on: a bare "shuffle" turns it on) or off/all/one
(missing = all). Verified lines: "Shuffle is on on Riko Show.", "Repeat this track is on for Riko Show.".
Spotify itself has no repeat action here (plain line).

**Discoverability.** The `tidal_play` description starts "Play on TIDAL (your library playlists too;
shuffle/repeat)" and the `spotify_control` description starts "Control playback: pause, resume, next, prev,
shuffle, repeat, …". find_tools' signature line therefore shows shuffle for both. `shuffle`, `shuffled`,
`shuffling`, `unshuffle` and `repeat` open the music group, and the music anchor mentions shuffle/repeat.

**Tests:** `tests/test_hub_music_assistant_ma1d.py`. The fake HA (`tests/fake_ha_music_assistant.py`)
gained the real `get_library` and i-dle `search` shapes plus `shuffle_set`/`repeat_set` updating the
attributes. Both live requests run through a real chat turn and end in `play_media` on
`media_player.riko_show` with the right uri; the shuffle request has verified shuffle.

## Shared rules for both rounds

- Public fork: only example hosts (`192.0.2.x`, `example.com`) in tracked files.
- One heavy job at a time (Gradle, MA docker, full pytest): wrap in `flock
  $TMPDIR/riko-heavy.lock`.
- Commit after each green milestone.

## Round MA3: favourite-playlists page + output picker (owner request 2026-12-03)

Owner decisions:
- The Show gets a **Playlists** page right after the dashboard. It shows the owner's
  Music Assistant FAVOURITE playlists as a cover grid. Tapping one plays it on Riko Show at once.
- A shuffle switch at the top of the page decides how a tapped playlist starts. It defaults to on and
  is remembered.
- The now-playing tile gets a small **output** button. It opens a popup listing the Music Assistant
  players (Riko Show, plus other MA players such as the TV/Roku and later the PC). Picking one moves
  the current queue there with `music_assistant.transfer_queue`.
- Once the music has moved elsewhere, the tile keeps showing it (title, artist, cover, state) and its
  buttons control that player through the hub.

Verified live (reviewer, 2026-12-03):
- `music_assistant.get_library` with `{config_entry_id, media_type: "playlist", favorite: true,
  limit: 50}` returns 7 items. Each is `{media_type: "playlist", uri: "library://playlist/<n>", name,
  version: "", image: "https://resources.tidal.com/images/.../1080x1080.jpg", favorite: true,
  explicit: null}`.
- The library has 27 playlists in total.
- HA also exposes `music_assistant.transfer_queue` and `get_queue`.

### MA3 hub (hub/**, tests, docs/API.md)

Status (2026-12-03, branch `ma3-hub`): implemented in `hub/music_assistant_panel.py` + routes in
`hub/server.py`, tests `tests/test_hub_music_assistant_ma3.py`; not deployed. Route shapes as below
(docs/API.md "Music Assistant panel"); absolute MA `entity_picture` URLs are not fetched (MA's origin is
not in HA's REST config entry), `entity_picture_local` is used.

All routes are behind the hub key. Literal paths are registered before any parameterised sibling.

- `GET /api/music-assistant/playlists?favorite=1` → `{playlists: [{id, uri, name, has_image}]}`.
  `id` is a short opaque id (e.g. the library number), and the list is cached for about 2 min.
- `GET /api/music-assistant/playlists/{id}/image`: proxy for the cover of a playlist in the CURRENT
  cached list only.
  - Allowed hosts: `https://resources.tidal.com/` (public CDN, fetched WITHOUT any token), or a
    relative MA/HA image path fetched with the HA token only from RIKO_HA_URL's host.
  - Ask the CDN for a smaller size than 1080, e.g. by rewriting `/1080x1080.jpg` to `/320x320.jpg`
    when that variant exists.
  - No redirects, a 2 MB cap, an `image/*` content type, and a short cache.
- `POST /api/music-assistant/play {playlist_id | uri, shuffle?: bool, client_id?}`.
  - The target is the asking client's remembered MA player (the Show sends its own client id).
  - The uri must belong to the favourites/library listing; arbitrary uris are refused.
  - Shuffle is set before play and checked afterwards (the MA1d helpers do this).
- `GET /api/music-assistant/players` → each MA player as `{entity_id, name, state, title, artist,
  album, has_art, shuffle, repeat, volume}`, plus `active` = the player most recently playing a queue
  started from or moved by this client.
- `GET /api/music-assistant/players/{entity_id}/art`: proxy of the entity's `entity_picture`.
  - Only for MA player entities in the current list.
  - Relative HA paths only (`/api/media_player_proxy/...`), fetched from RIKO_HA_URL's host. MA's
    absolute `entity_picture` URLs (`http://<lan>:8095/imageproxy/...`) are fetched only when the host
    equals the host advertised by MA in HA's config entry, and never with the HA token. If unsure,
    prefer `entity_picture_local`.
- `POST /api/music-assistant/transfer {to_entity_id, from_entity_id?}`.
  - The source defaults to the asking client's player, or else the currently playing MA player.
  - It calls `music_assistant.transfer_queue {entity_id: <target>, source_player: <source>}`, then
    checks that the target is playing and answers `{ok, line}`.
- `POST /api/music-assistant/control {entity_id, action: play|pause|toggle|next|previous|shuffle|
  repeat|volume, value?}` works on MA players only.
- **Tests:** build the fake HA from the real shapes above and the MA1d fakes. Prove that no token goes
  to the tidal CDN or any foreign host, and that the allowlist is enforced.

### MA3 Android (android/**)

> **Status 2026-12-03: on the Show, branch `ma3-android`.** Gate green (563 tests, 0 failures, 7 skipped;
> assembleDebug + lintDebug; the Robolectric test JVM needs heap 1536m + a fresh fork every 8 classes).
> Device: the Playlists page showed the owner's 7 favourites with covers; the tile's output popup listed
> the 4 MA players with a tick on Riko Show (opened and dismissed only); crash-free; TOTAL PSS 338 MB
> (MA2c/MA2d: 357/341 MB). Not run on device: playlist tap and transfer (owner's queue).
> **Follow-up fixed 2026-12-03** (gate 569 tests, 0 failures, 7 skipped; assembleDebug + lintDebug):
> - Quick swipes skipped the Playlists page. Root cause: the content row (a horizontal LinearLayout,
>   `baselineAligned` by default) measured its 0dp-weighted content column UNSPECIFIED, so the pager's
>   RecyclerView laid out every page at wrap size in each window measure. The Playlists grid re-bound
>   cells on those passes (~10 relayouts/s, uiautomator could not even get an idle state), and the
>   pager re-anchored mid-settle. Fix: `baselineAligned="false"` on the row. Device: 20 quick (120 ms)
>   swipes around Playlists, every one moved at most one page, no skips (3 moved nothing: two back
>   swipes on the first visit to the photo frame and one from dashboard 2). The output button opened
>   its popup 3/3 times with the page unchanged. BACK does not close that non-focusable popup; an
>   outside touch does.
> - The second row of covers was cut off. Cells are now sized from the settled grid viewport (whole
>   rows, at least two when they fit at >= 48 dp). On the Show, 7 favourites show as 2 complete rows
>   of 4 with names (118 px = 96.8 dp cells, 3 dp margins). Crash-free; TOTAL PSS 352 MB.

- **New `pages/playlists/PlaylistsPage`**, inserted in the pager right after the dashboard.
  - A grid of covers with names, with a minimum 96 dp target. Covers are downsampled RGB_565, only the
    visible ones are kept, and image fetches stay off the main thread.
  - A shuffle switch at the top is persisted in AppSettings (default on).
  - It has loading, empty ("No favourite playlists in Music Assistant") and error states.
  - It refreshes when the page is opened and every 5 min while visible.
  - A tap calls hub play, shows a chip with the hub's line, and the tile picks the music up.
- **Now-playing tile:**
  - An output button (≥48 dp) opens a popup/dialog listing the MA players: name, state and a tick on
    the current one. Picking one calls transfer. The list comes from `GET /players`.
  - When the in-app player isn't playing but the hub reports an `active` MA player that is playing or
    paused, the tile shows it (title, artist, art via the art proxy, play state). Its buttons use hub
    control.
  - Source priority: in-app Sendspin > hub MA active > local session > Spotify (paused states
    likewise).
- **Layout tests** at the real density (Echo Show 5 = 195 dpi, 960x480) for both avatar sides, plus a
  1280x800 tablet. Nothing covers the avatar column; mic, gear and dots are disjoint from the grid and
  tile.
- **Device check:**
  - Open the Playlists page and confirm the 7 favourites show.
  - Tap one with shuffle on, then confirm in HA that Riko Show is playing with shuffle on.
  - Open the output popup and confirm it lists the players. Don't transfer to the TV unless the owner
    is told first.
  - Screenshots go in `$TMPDIR/android/ma3/`, taken after `uiautomator dump` confirms the page.

### The PC as a playback target (owner, 2026-12-03)

- The owner installs the **Music Assistant desktop companion** (github music-assistant/desktop-app,
  Apache-2.0, 0.8.0; AUR `music-assistant-desktop-bin`).
- It has its own Sendspin player, a tray icon and Linux MPRIS, so the PC appears as one more MA player
  and in the Show's output picker with no Riko code.
- Follow-up round (MA4, after the install):
  - "play X on my PC" routes to that MA player instead of, or as well as, TIDAL Hi-Fi.
  - Her voice ducks it through the desktop's MprisDuck, if its MPRIS Volume is writable. Check this
    live.

### MA4 plan (queued until MA3 merges; touches desktop + hub)

- Live 2026-12-03: the owner exposed the companion's player to HA. It shows as `media_player.<pc
  name>`, a `mass_player_type: player`, with the same supported_features as Riko Show.
- The companion's own config is `~/.config/music-assistant-companion/settings.json`, holding
  `sendspin_enabled`, `sendspin_player_name` and `volume_control_mode`. Riko reads it and never writes
  it.
- Its MPRIS name is `org.mpris.MediaPlayer2.io_music_assistant_companion.instance<pid>`. Volume is
  writable. The MPRIS entry mirrors whatever MA queue the app is CONTROLLING, which may be another
  player's.
- **Desktop:** while the companion runs with `sendspin_enabled`, register
  `music_player {kind: "sendspin", name: <sendspin_player_name>}`.
- **Hub:** for a client that has both a music_player and `tidal_play_local`, Music Assistant wins
  while its HA entity is available. TIDAL Hi-Fi is the fallback. (Reviewer decision; the owner can
  flip it.)
- **Ducking:** MprisDuck ducks the companion only while the PC's own MA player is playing (hub/HA
  state), never because its MPRIS mirrors a remote player. Restore the exact volume in a `finally`.

### Round MA4 (implemented 2026-12-03, branch `ma4`; not deployed)

Status: desktop + hub done, 4 new test files (`tests/test_ma4_*.py`). Owner live check pending: restart
`desktop.py` and the hub, then "play X" at the PC, "play X on my PC" at the Show, and a voice reply while
the PC's MA player plays (the companion's volume should dip and come back).

- **Desktop registration** (`riko/music/ma_companion.py`): `CompanionWatcher` reads the companion's
  `settings.json` READ-ONLY (path: env `RIKO_MA_COMPANION_CONFIG`, else
  `desktop.music.ma_companion_config`, else `$XDG_CONFIG_HOME`/`~/.config` +
  `music-assistant-companion/settings.json`). `sendspin_enabled: true` + a non-empty
  `sendspin_player_name` + the companion running (a `music-assistant-companion` process in `/proc`, or
  its MPRIS name on the session bus) → `music_player {kind: "sendspin", name}` rides every client
  registration (`ClientRuntime.set_music_player` re-registers on change). Re-checked every 30 s, so
  start / stop / rename reach the hub within 30 s. `desktop.music.music_assistant: false` turns MA4
  off (default true).
- **Hub routing** (`hub/tools/tidal_tools.py`, `hub/tools/spotify_tools.py`, `hub/music_assistant.py`):
  MA wins for the PC while its HA entity is usable; TIDAL Hi-Fi (`tidal_play_local`) is the fallback
  when HA/MA or the entity is unavailable (nothing was sent to MA). "my PC"/"this computer"/the player
  name target the PC's MA player from any client (the Show too). Explicit "Spotify" stays on Spotify
  (the PC's "Riko" player). MA1d search order, shuffle/repeat verification and the Show's routing are
  unchanged. Docs: docs/API.md "The PC as a Music Assistant player".
- **Hub state for the desktop**: new `GET /api/music-assistant/client-player?client_id=` (cached
  ~1.5 s). `known: false` = unknown = never "playing".
- **Ducking** (`MaCompanionDuck`, chained after the Spotify/TIDAL ducks with `DuckChain`): at speech
  start it asks `PcPlayerState` (hub answer ≤ 2 s old, else one 1 s fetch) whether the PC's OWN MA
  player is playing. Only then does it read the companion's MPRIS Volume (failure = no duck), set
  `volume × duck_volume`, and restore the exact level in a `finally` when she stops. It never ducks
  because MPRIS says Playing (the companion mirrors remote queues). Idempotent across nested lines.
  The generic `MprisDuck` never lists the companion (fixed player names only).
- **Ticker + dance** (`riko/session.py`, `riko/music/dance.py`): `PcPlayerState` polls the hub every
  2 s while the PC player plays (5 s otherwise) and hands the session a snapshot with
  `source: "music_assistant"` only while the PC's own player is playing/paused with a title. It wins
  over Spotify while playing (or paused while Spotify isn't playing); Spotify's state comes back when
  it stops. She dances to it only while it PLAYS and names the registered player. The ticker button
  then controls that player through `POST /api/music-assistant/control`. Riko's own MPRIS export keeps
  mirroring Spotify only (the companion has its own MPRIS).

Decisions the owner may want to flip:
- MA wins over TIDAL Hi-Fi whenever the PC's MA entity is usable (reviewer decision from the plan).
- An MA answer after something was sent ("not confirmed playing yet", "Music Assistant found nothing")
  is final; only "nothing could be sent" falls back to Hi-Fi.
- While both play, the PC's MA player owns the ticker/dance over Spotify.
- "my PC" with the PC's MA player offline means Spotify's "Riko" player for `spotify_*` calls.

## MA5: TIDAL on the Amazon Echos via MA's Alexa provider (trial; owner approved 2026-12-03)

Goal: if it is reliable, Echos get TIDAL through MA and Riko drops Spotify Connect + Soloist/spotifyd.
If it is not, Spotify stays only for the Echos (owner then adds Spotify as an MA provider for
playlists).

What the provider needs (MA docs `player-support/alexa.md`, provider stage experimental + "expert"):
- A self-hosted skill service (github alams154/music-assistant-alexa-skill-prototype, docker
  compose, port 5000, basic-auth secrets files, env `SKILL_HOSTNAME` (public) + `MA_HOSTNAME`).
  Candidate host: eve (next free port after the hub's), via its own compose project.
- A reverse proxy with a valid public HTTPS certificate for the skill endpoint. Amazon's cloud calls
  it. MA's stream port 8097 must also be reachable over HTTPS for Echos WITHOUT a screen; APL/screen
  devices can skip this.
- An Amazon developer account and a Custom "Music & Audio" skill (invocation "music assistant",
  intent PlayAudio, Audio Player + APL interfaces, Development testing). The skill's /setup page
  automates most of it.
- MA provider config: amazon.co.uk, the Amazon e-mail, password and OTP secret (entered by the owner
  in MA only, never in chat or the repo), the API URL plus basic-auth, and locale en-GB.
- Known limits: commands can fail if sent too often; state/volume reporting is unreliable; no
  shuffle/repeat/crossfade on Alexa players; no multi-room.

Trial acceptance (one Echo first):
- Start time; skip; pause/resume; does a full album play through unattended.
- Does HA state reflect reality closely enough for Riko's verified result lines.
- Riko's routing must not claim "shuffled" on an Alexa player, since shuffle is unsupported there.
- Ask the owner about the public HTTPS setup (existing reverse proxy, domain, router port forward)
  before planning hosting.

## MA6: Spotify through Music Assistant; client Spotify players retired; the Show dances (owner, 2026-12-03)

Owner: "we should remove the playing via spotify on the desktop app and android app, since i
connected spotify to music assistant as well." Owner also asked for the Show avatar to dance while
the Show's own MA player plays.

Live facts:
- MA now has a Spotify provider next to TIDAL. Search returns both: `spotify--<inst>://...` and
  `tidal--<inst>://...`. Spotify hits can come FIRST in MA's order.
- The library now holds 65 playlists across both providers.

Hub (MA6a):
- Provider preference: TIDAL is the owner's preferred service.
  - With no service named, MA picks prefer TIDAL (tidal-- or tidal://), then Spotify, then others.
  - "on Spotify" or a Spotify link prefers Spotify items from MA.
- Spotify requests for an MA target (the Show, the PC player, any MA player) play through MA,
  using Spotify items when the owner said Spotify.
- The hub's Spotify Web API stays ONLY for real Spotify Connect devices: the Amazon Echos, phone,
  other. It is retired only after the MA5 Alexa trial succeeds.
- `music_default` on clients collapses to Music Assistant.

Desktop (MA6a):
- Remove the desktop's own Spotify player: Soloist/spotifyd, the 'Riko' Spotify Connect device,
  the tray Music submenu items Start/Stop/Connect Spotify/Update Soloist, and SoloistDuck/MprisDuck
  wiring for it.
- Ticker, dance and duck follow the PC's MA player only (MA4).
- Keep TIDAL Hi-Fi as the PC fallback for now; it is a separate retirement step.
- Config keys for the removed player are ignored with a one-time log line, not a crash.

MA6a status (2026-12-03, branch `ma6a`; not deployed):
- Hub: `pick_hit` / `pick_playlist` / `top_hit` rank equal matches TIDAL > Spotify > others
  (Spotify first when the owner says Spotify, sends a Spotify link, or an API caller uses a `spotify_*`
  tool with no owner words); library playlists read `provider_mappings`, else the cover CDN host. A
  Spotify link plays as `spotify://<kind>/<id>`. `spotify_play/control/transfer` aimed at the Show, the
  PC or any MA player (by name) go through MA; a deviceless `spotify_play` from a client with a usable
  MA player plays there; Echos/phone keep the Web API (deviceless with no MA player = the ACTIVE
  Connect device). `music_default` tidal|spotify → one Music Assistant prompt line. MA4 TIDAL Hi-Fi
  fallback unchanged. Docs: docs/API.md "Spotify through Music Assistant".
- Desktop: `riko/music/soloist.py`, `spotifyd.py` and their tests deleted; the generic MPRIS duck
  moved to `riko/music/mpris_duck.py`. Tray Music keeps Connect Spotify (the hub's Spotify still
  controls Echos/phone), ticker, MPRIS, dance. Old keys log one line (`riko/music/retired.py`).
  Ticker/dance follow the PC's MA player only; Riko's MPRIS mirrors hub Spotify now-playing.
- Tests: `tests/test_ma6_provider_preference.py`, `tests/test_ma6_spotify_routing.py`,
  `tests/test_ma6_desktop.py`.
- Left as is: the hub's retry-after-failure replay still maps "here"/"on the desktop" to the
  Spotify Settings `device_name` ("Riko"); with no such device online it fails honestly.

Android (MA6b):
- Remove the Show's Spotify playback choice (`music_default` Spotify option, Spotify branch in
  AndroidClientTools). Every Show play goes to its MA player.
- The dashboard tile may still SHOW hub Spotify now-playing, but only as display.
- The Show avatar dances (client/js/dance.js, same rules as docs/DANCE.md) while the in-app Sendspin
  player is PLAYING. It goes gentle while she talks or listens, and stops on pause/stop/transfer
  away.
- Today ViewerServer `/dance-state` answers `{}`. Measure page fps and app PSS before and after; if
  the Show can't hold it, ship a lighter dance mode and report.

> **MA6b status 2026-12-03 (branch `ma6b`, on the Show, not merged):**
> - `music/ShowDance.kt`: verdict = Settings > Music "Dance to music" on AND the in-app player connected
>   AND server state PLAYING (pause, stop, disconnect, player off or moved away = off). It sends the
>   page the desktop's own command `dance:state {"on","bpm"}` on change, and again whenever a page
>   comes up. The page (dance.js) keeps the desktop rules: gentle while she listens/thinks/speaks
>   (status events), yields to gestures, ~1 s fade out (seen on device: w 1 → 0 in ~1 s).
> - `GET /dance-state` on the viewer answers `{updated, page, verdict}`. Logcat shows
>   `Riko.avatar [dance] verdict …` per change plus the page's `[dance] page:` lines.
> - Settings > Music: dance switch (default on) + tempo (default 112, clamped 70–160). Rows show
>   stored values. The default-service picker is gone.
> - Registration `music_default` is always Music Assistant (wire `tidal`); a stored `spotify` is
>   removed at start. The dashboard tile still DISPLAYS the hub's Spotify now-playing layer.
> - Budget: no new assets (procedural pose math in dance.js). The page's 15 fps idle cap stays, so
>   no lighter mode was needed. Same-process A/B on the Show (no music; MA volume above 15 %, so
>   none was started), with the dance forced by the debug-only `DebugDanceReceiver`:
>   - not dancing: fps 14–15, TOTAL PSS ~361 MB, renderer ~86 MB, CPU app 68 % / renderer 35 %;
>   - dancing: fps 14–15, PSS ~359 MB (Δ −1 MB), renderer ~87 MB, CPU app 67 % / renderer 55 %.
>   - CPU is of one core (the Show has 4). No lmkd kills, crash log empty.
>   - With the owner's music playing (a fresh process after install, dancing): fps 14–15, PSS
>     ~352–361 MB, renderer 71–80 MB, CPU app 84 % / renderer 55 %.
