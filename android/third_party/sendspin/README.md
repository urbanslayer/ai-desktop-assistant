# Vendored Sendspin player library (SendSpinDroid)

Source: https://github.com/chrisuthe/SendSpinDroid (MIT, see `LICENSE`),
pinned at commit `67b9dac07c052ae319d5b22b01f235ab0ab0c7e3`
("Merge pull request #386 from chrisuthe/chore/release-2.0.1").

Riko hosts this player in its kiosk process (`dev.riko.companion.music.SendspinPlayer`,
docs/MUSIC_ASSISTANT.md round MA2) so Music Assistant can stream to the Show.

| Here | Upstream path | Gradle project |
|---|---|---|
| `shared/src/commonMain`, `shared/src/jvmShared`, `shared/src/androidMain` | `android/shared/src/…` | `:sendspin-shared` |
| `player/src/main`, `player/consumer-rules.pro` | `android/player/…` | `:sendspin-player` |

Not taken: upstream `:app` (UI, MediaSession, PlaybackService), `:conformance-client`,
`shared/src/jvmMain` (desktop JVM target) and all test source sets.

## Local changes

Source files are byte-identical to the pinned commit except the logging shim and the artwork knobs below. The build
scripts differ too:

- **Quiet debug logging** (kiosk rule: no per-message logging on hot loops; the Show's logcat
  rotates within minutes): new `player/.../logging/QuietLog.kt`, and the ten player files that
  imported `android.util.Log` now import `com.sendspindroid.logging.QuietLog as Log` (an import line
  only). `shared/src/androidMain/.../shared/log/Log.android.kt` drops DEBUG/VERBOSE the same way.
  INFO and above are unchanged; set `QuietLog.debug` / `Log.debug` to `true` to get the full trace.
- **Artwork role knobs** (Riko MA2c, dashboard now-playing cover): `SendSpinHost` gains three
  members with upstream-equivalent defaults — `artworkRole` (default `!lowMemoryMode`, upstream's
  rule), `artworkSizePx` (default `Artwork.REQUEST_SIZE`) and `artistArtwork` (default true) —
  read through matching open hooks in `SendSpinProtocolHandler`/`SendSpin` and passed to
  `MessageBuilder.buildClientHello(artworkRole=)` / `buildPlayerState(artworkSizePx=, artistArtwork=)`.
  Riko's host claims artwork in low-memory mode at a tile-sized request, album channel only.
- Three KDoc examples (`WebSocketUrlBuilder.kt`, `BaseWebSocketTransport.kt`,
  `WebSocketTransport.kt`) use `192.0.2.x` documentation addresses instead of private-LAN ones
  (this repo is a public fork that tracks only example hosts). Comments only.
- `shared/build.gradle.kts`: Kotlin Multiplatform with `androidTarget()` on the classic
  `com.android.library` plugin, because Riko builds on AGP 8.13 and upstream uses the AGP 9
  `com.android.kotlin.multiplatform.library` plugin. The `jvm()` target and the test/device-test
  configuration are dropped. The `jvmShared` intermediate source set (BouncyCastle Noise code) is kept.
- `player/build.gradle.kts`: applies `org.jetbrains.kotlin.android` explicitly (upstream relies on
  AGP 9's built-in Kotlin), and drops the unit-test dependencies.
- Both modules emit JVM 17 bytecode (upstream: 21) to match the Riko app; the language level is unchanged.

## Native code

None. Decoders are Kotlin + `MediaCodec` (FLAC, Opus) and plain PCM. Noise/X25519/ChaCha20 run on
BouncyCastle's pure-Java `org.bouncycastle.crypto` API. The APK's only `.so` files are still
ONNX Runtime's (armeabi-v7a + arm64-v8a).

## Updating

Fetch the new commit, copy the same directories over, keep the two build scripts above,
rebuild, and update the commit hash in this file.
