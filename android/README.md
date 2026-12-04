# Riko Android companion (kiosk)

Round A1: kiosk shell, Settings, hub chat, push-to-talk speech, greeting,
events. Built for the owner's Echo Show 5 (LineageOS 18.1, Android 11, no
Google Play Services), but runs on any phone from API 26 up.

The behaviour contract lives in [`../docs/ANDROID.md`](../docs/ANDROID.md)
and the hub wire format in [`../docs/API.md`](../docs/API.md).

## Bundled model (VAD, A2)

`app/src/main/assets/vad/silero_vad_v6.onnx` — Silero VAD v6, the same model
the desktop/stream pipeline uses (shipped with faster-whisper). MIT licence,
© 2024 Speechbrain / Silero team; upstream:
https://github.com/snakers4/silero-vad . Committed pinned, checksum:

```
sha256 4cbf549b8326f60f80f2536d9eefeb450a9abe83365a098031c89719f1be17d2
```

On-device VAD runs on `com.microsoft.onnxruntime:onnxruntime-android` (MIT),
APIs kept to what 1.17.3 offers so the 32-bit armeabi-v7a build (the owner's
Echo Show 5) works; `abiFilters` are `armeabi-v7a` + `arm64-v8a`.

## Photo frame dependencies (A4)

The photo-frame page is a port of the owner's PhotoFrame app
(`PhotoFrame-New/photoframe`) and keeps its SMB stack:

- `eu.agno3.jcifs:jcifs-ng:2.1.10` — SMB2/3 client, **LGPL-2.1** (used as a
  plain library; no modification, dynamically linked). Pulls in
  `org.slf4j:slf4j-api:1.7.36` (MIT) and
  `org.bouncycastle:bcprov-jdk18on:1.76` (MIT-style licence) transitively. Its Kerberos/JNDI code paths reference
  classes Android lacks, hence the `InvalidPackage` lint disable in
  `app/build.gradle.kts` (never reached without Kerberos auth).
- `androidx.exifinterface:exifinterface` (Apache-2.0) — read EXIF
  orientation on ported photos.
- WebDAV (Nextcloud public shares) rides the existing OkHttp dependency
  (Apache-2.0).

MA2 (docs/MUSIC_ASSISTANT.md) vendors the Sendspin player library:

- `third_party/sendspin/` — SendSpinDroid `:shared` + `:player` (**MIT**,
  github.com/chrisuthe/SendSpinDroid, commit and local changes in its
  README, LICENSE alongside). Pulls Ktor 3.1.1 client+server (Apache-2.0),
  kotlinx-serialization/coroutines (Apache-2.0) and
  `org.bouncycastle:bcprov-jdk18on:1.80` (MIT-style). No native code.

## Build

Requirements: JDK 17+ (the host JDK 21 works; the toolchain targets 17),
Android SDK with platform 36 (MA2 toolchain: AGP 8.13.1, Kotlin 2.2.21,
Gradle 8.14.3; targetSdk stays 30) (`local.properties` must point at it, e.g.
`sdk.dir=~/Android/Sdk` — that file is gitignored).

```sh
cd android
./gradlew --no-daemon testDebugUnitTest assembleDebug lintDebug
```

The debug APK lands in `app/build/outputs/apk/debug/` and is copied to
`~/Applications/riko-android/riko-android-<version>-debug.apk` (same habit
as the PhotoFrame app).

Tests are plain JVM (JUnit4 + OkHttp MockWebServer). One test
(`CrossSystemProbeTest`) is skipped unless `riko.probe.url` is set — see
below.

## Cross-system probe (opt-in)

Boots a real scratch hub from the repo and drives it through the app's real
`HubClient` (health → state → personas → register/heartbeat → one chat →
events poll → delete), then stops the hub:

```sh
android/scripts/cross_system_probe.sh
```

Needs the repo `.env` (LLM key) next to the checkout; only the key length is
printed, never the value.

## Install over adb

```sh
adb install -r ~/Applications/riko-android/riko-android-0.1-debug.apk
```

## Owner steps on the Echo Show

1. **Settings → Security → Screen lock → None.** The app can disable the
   keyguard itself when it is device owner, but turning it off first keeps
   the first boots simple.
2. **Make Riko the home app** — either press Home and pick *Riko* (and
   *Always*), or from the host:

   ```sh
   adb shell cmd package set-home-activity dev.riko.companion/.KioskActivity
   ```

3. **Optional, for the full lockdown (Settings → Kiosk → Apply lockdown):**
   declare the app device owner once, from a clean state (fails if a device
   owner or any Google/account login already exists — factory-reset the
   profile first):

   ```sh
   adb shell dpm set-device-owner dev.riko.companion/.kiosk.KioskAdminReceiver
   ```

   Without device owner, Settings → Kiosk → *Screen pin* still works
   (plain screen pinning), it just re-prompts each session.

4. First run: long-press the dashboard clock tile (≈1.5 s) or tap the corner gear to open
   Settings, set **Hub URL** (e.g. `http://192.0.2.51:8002`) and **Hub key**,
   press *Test connection*. ASR URL/key are only needed for voice (push to
   talk); leave ASR URL blank to reuse the hub's built-in `/v1` ASR endpoint.
5. Hardware mic mute (top button on the Show) shows a "mic muted" chip
   instead of a hang.

## Logs

```sh
adb logcat -s Riko:V
```

Everything the app says about itself is under the `Riko` tag. Secrets
(hub key, ASR key) are never logged; they live in Keystore-backed
encrypted preferences.

## Leaving the kiosk

- Device owner + lockdown: Settings → Kiosk → *Turn lockdown off* (or
  `adb shell dpm remove-active-admin dev.riko.companion/.kiosk.KioskAdminReceiver`).
- Screen pinning: the pinning dialog's *Unpin*, or Settings → Kiosk.
- Worst case: `adb shell am force-stop dev.riko.companion`.

## Bundled models (NOTICE)

`app/src/main/assets/wakeword/` ships the two openWakeWord front-end
models (from the openWakeWord v0.5.1 release assets,
github.com/dscripka/openWakeWord):

| file | sha256 |
|---|---|
| `melspectrogram.onnx` | `ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f` |
| `embedding_model.onnx` | `70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f` |

Both are re-implementations of Google's TFHub mel front end and
`speech_embedding` modules (Apache-2.0, see the openWakeWord README
"Model description"); the app code port (listen/OwwFrontEnd.kt,
listen/WakePipeline.kt) follows openWakeWord v0.6.0, Apache-2.0 —
attribution kept in the source comments.

The per-persona wake-word *heads* are NOT shipped in the APK: the
openWakeWord pre-trained heads are CC BY-NC-SA 4.0 (non-commercial),
and Riko trains its own heads on the hub and downloads them at runtime
(docs/ANDROID.md, "Wake word phase 2 (A7)").

A7c evaluated uint8 dynamic-quantized (weight-only, biases excluded)
derivatives of both front-end models above — they would inherit the
same Apache-2.0 licence. They are NOT shipped: full quantization
collapses the hey_jarvis fixture head score (max 0.11 vs 0.9995) and
embedding-only quantization drifts single chunks by 0.33 (> the 0.05
parity rule), with no speedup on the dev host. The fp32 originals stay.
