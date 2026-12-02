# Music Assistant: full TIDAL playback on the Show without the TIDAL app

Status: DONE 2026-12-02 (MA1, MA1b, MA1c hub, deployed; MA2, MA2b Android on the Show). Reviewer live
check: a full TIDAL track played on "Riko Show" through HA `music_assistant.play_media` (state playing,
title matched, pause OK), and the chat "play … on the Show" played through MA. MA1c redirects
spotify_play/control/transfer that name the Show (or come from it) to MA. Pending: the owner hears
ducking on real music, then uninstalls the TIDAL app from the Show.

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
- Search stays in Riko (hub TIDAL catalog search). MA search is only a fallback.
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

## Shared rules for both rounds

- Public fork: only example hosts (`192.0.2.x`, `example.com`) in tracked files.
- One heavy job at a time (Gradle, MA docker, full pytest): wrap in `flock
  $TMPDIR/riko-heavy.lock`.
- Commit after each green milestone.
