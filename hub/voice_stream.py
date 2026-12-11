"""Streamed message audio + single flight per cache key (docs/VOICE_STREAM.md VS1).

`GET /api/messages/{id}/audio/stream` forwards breeze's chunked WAV to the
client while breeze is still generating. The bytes come from ONE background
producer thread per cache key (a `Flight`): it reads breeze's response into
an in-memory buffer (the tee) and wakes every reader. Readers (the HTTP
response bodies) follow the buffer by offset, so

- a slow or disconnected client never stalls the breeze read — the producer
  keeps reading to the end and still writes the cache file;
- a second `/audio/stream` for the same key JOINS: it replays the buffered
  bytes from offset 0 (header first) and then follows live;
- a plain `/audio` arriving mid-flight waits for the producer (bounded by the
  TTS timeout) and then serves the cache file it wrote.

On a CLEAN end the buffered raw WAV goes through the same `reencode_wav` +
`write_audio_cache` the plain route uses, so the cached file is identical to
what `/audio` would have written. A failed/truncated breeze body (breeze
closes the connection early when generation fails after the first chunk)
marks the flight failed: readers abort their response (the client sees a
body cut short, never a clean end) and no cache file is written.

VS3 cut-off recovery (docs/VOICE_STREAM.md VS3): `produce`/`start_producer`
take an optional `extend: Callable[[bytes], Iterable[bytes]] | None` hook.
After the upstream ends cleanly it is called with the bytes so far; every
chunk it yields is `flight.feed()`-ed (joiners see it on the same open
response) and joins the bytes `on_complete` receives, so the cache file is
the joined clip. An exception inside `extend` is logged and the flight still
completes cleanly with the first-take bytes. Default None = no recovery.

The plain `/audio` route registers a `plain` flight too (no buffer readers),
so a stream request arriving while `/audio` synthesises waits for that file
instead of starting a second breeze request.
"""
from __future__ import annotations

import io
import logging
import threading
import time
from typing import Callable, Iterable

import numpy as np
import requests
import soundfile as sf

log = logging.getLogger("riko.hub.voice_stream")

# Spoken pace used for X-Riko-Audio-Estimate-S. Calibrated on a live
# 253-char reply that produced 15.6 s and 15.0 s of audio (~16.5 chars/s).
SPOKEN_CHARS_PER_S = 16.5
MIN_ESTIMATE_S = 0.5

READ_CHUNK = None  # requests iter_content(None): yield each HTTP chunk as it arrives


def wav_seconds(path) -> float | None:
    """Exact duration of a cached (properly headed) WAV, or None."""
    try:
        info = sf.info(str(path))
        return round(info.frames / float(info.samplerate), 2)
    except Exception:  # noqa: BLE001
        return None


def wav_bytes_seconds(raw: bytes) -> float | None:
    """Exact duration of WAV bytes with a real header, or None."""
    try:
        info = sf.info(io.BytesIO(raw))
        return round(info.frames / float(info.samplerate), 2)
    except Exception:  # noqa: BLE001
        return None


def wav_pcm(raw: bytes) -> tuple[bytes, int]:
    """(PCM payload, sample rate) of a WAV, found by walking the RIFF chunk
    headers — breeze's progressive header carries placeholder sizes but a
    real fmt chunk, and the payload may be short of the declared size.
    Raises ValueError on anything that is not RIFF/WAVE with a data chunk."""
    if len(raw) < 20 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE stream")
    pos, rate = 12, 0
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        size = int.from_bytes(raw[pos + 4:pos + 8], "little")
        body = pos + 8
        if cid == b"fmt " and size >= 8:
            rate = int.from_bytes(raw[body + 4:body + 8], "little")
        elif cid == b"data":
            end = len(raw) if size >= 0xFFFFFFFF else min(body + size, len(raw))
            return raw[body:end], rate
        pos = body + size + (size & 1)
    raise ValueError("no data chunk in WAV")


def stream_pcm(response, expect_rate: int | None = None):
    """PCM chunks of a streamed WAV response: buffer until the header is
    walked, then yield everything after the 'data' chunk header as it
    arrives. Raises ValueError when the format is not `expect_rate` Hz."""
    buf = bytearray()
    started = False
    for chunk in response.iter_content(chunk_size=None):
        if not chunk:
            continue
        buf += chunk
        if not started:
            try:
                pcm, rate = wav_pcm(bytes(buf))
            except ValueError:
                if len(buf) < 64:      # header may simply not have arrived
                    continue
                raise
            started = True
            if expect_rate is not None and rate != expect_rate:
                raise ValueError(f"stream rate {rate} Hz != expected {expect_rate} Hz")
            buf = bytearray(pcm)
        if buf:
            yield bytes(buf)
            buf = bytearray()


def join_wavs(a: bytes, b: bytes) -> bytes:
    """Concatenate the PCM of two WAVs into one proper WAV, asserting both
    are the same mono format (breeze output is 24 kHz mono s16le)."""
    da, ra = sf.read(io.BytesIO(a))
    db, rb = sf.read(io.BytesIO(b))
    if ra != rb:
        raise ValueError(f"sample rate mismatch: {ra} vs {rb} Hz")
    if da.ndim > 1 or db.ndim > 1:
        raise ValueError("expected mono audio on both sides")
    out = io.BytesIO()
    sf.write(out, np.concatenate([da, db]), ra, format="WAV", subtype="PCM_16")
    return out.getvalue()


def estimate_seconds(spoken_text: str) -> float:
    """Rough spoken duration of `spoken_text` for the client's bubble/timeout
    sizing before the real end of a stream is known."""
    return round(max(MIN_ESTIMATE_S, len(spoken_text or "") / SPOKEN_CHARS_PER_S), 2)


class StreamTruncated(Exception):
    """The upstream body ended badly after audio had started (or was empty)."""


class Flight:
    """One in-flight synthesis for one cache key."""

    def __init__(self, name: str, kind: str):
        self.name = name
        self.kind = kind            # "stream" (tee buffer) | "plain" (/audio synth)
        self.cond = threading.Condition()
        self.buf = bytearray()
        self.done = False
        self.error: Exception | None = None

    # producer side
    def feed(self, chunk: bytes) -> None:
        with self.cond:
            self.buf += chunk
            self.cond.notify_all()

    def finish(self, error: Exception | None = None) -> None:
        with self.cond:
            self.done = True
            self.error = error
            self.cond.notify_all()

    # reader side
    def wait_first(self, timeout: float) -> bool:
        """True once any byte is buffered; False on failure/timeout."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while not self.buf and not self.done:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(left)
            return bool(self.buf)

    def wait_done(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self.cond:
            while not self.done:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(left)
            return True

    def read_from(self, offset: int, timeout: float) -> tuple[bytes, bool, Exception | None]:
        """Bytes buffered past `offset` (waits up to `timeout` for some).
        Returns (data, finished, error); `finished` is only True once the
        reader has everything and the producer is done."""
        with self.cond:
            if len(self.buf) <= offset and not self.done:
                self.cond.wait(timeout)
            data = bytes(self.buf[offset:])
            finished = self.done and not data
            return data, finished, (self.error if finished else None)


class Flights:
    """Module-level-style registry: cache name -> in-flight Flight."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[str, Flight] = {}

    def claim(self, name: str, kind: str) -> tuple[Flight, bool]:
        """(flight, True) when the caller now owns a new flight for `name`;
        (existing, False) when one is already running."""
        with self._lock:
            cur = self._items.get(name)
            if cur is not None:
                return cur, False
            flight = Flight(name, kind)
            self._items[name] = flight
            return flight, True

    def get(self, name: str) -> Flight | None:
        with self._lock:
            return self._items.get(name)

    def release(self, flight: Flight) -> None:
        with self._lock:
            if self._items.get(flight.name) is flight:
                del self._items[flight.name]

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def produce(flights: Flights, flight: Flight,
            open_upstream: Callable[[], requests.Response],
            on_complete: Callable[[bytes], None],
            extend: Callable[[bytes], Iterable[bytes]] | None = None) -> None:
    """Producer body (run in its own daemon thread). Reads the upstream
    response to the end, teeing into `flight`; on a clean end runs the
    optional `extend` hook (VS3 cut-off recovery: it yields extra PCM for
    the same flight) and hands the raw bytes — first take plus anything
    `extend` fed — to `on_complete` (re-encode + cache write) BEFORE
    releasing the key, so anyone who finds no flight afterwards finds the
    file. An exception inside `extend` is logged; the flight still completes
    cleanly with the bytes fed so far."""
    error: Exception | None = None
    try:
        response = open_upstream()
        try:
            for chunk in response.iter_content(chunk_size=READ_CHUNK):
                if chunk:
                    flight.feed(chunk)
        except (requests.RequestException, OSError, ValueError) as e:
            raise StreamTruncated(
                f"breeze-tts stream ended early after {len(flight.buf)} bytes "
                f"({type(e).__name__}: {e})") from e
        finally:
            response.close()
        if not flight.buf:
            raise StreamTruncated("breeze-tts stream was empty")
        raw = bytearray(flight.buf)
        if extend is not None:
            try:
                for chunk in extend(bytes(raw)):
                    if chunk:
                        flight.feed(chunk)
                        raw += chunk
            except Exception as e:  # noqa: BLE001 — recovery never fails the clip
                log.warning("[voice-stream] %s cut-off extend failed: %s: %s",
                            flight.name, type(e).__name__, e)
        on_complete(bytes(raw))
    except Exception as e:  # noqa: BLE001 — every failure ends the flight
        error = e
        log.warning("[voice-stream] %s failed: %s: %s", flight.name, type(e).__name__, e)
    finally:
        flights.release(flight)
        flight.finish(error)


def start_producer(flights: Flights, flight: Flight,
                   open_upstream: Callable[[], requests.Response],
                   on_complete: Callable[[bytes], None],
                   extend: Callable[[bytes], Iterable[bytes]] | None = None) -> threading.Thread:
    t = threading.Thread(
        target=produce, args=(flights, flight, open_upstream, on_complete, extend),
        name=f"voice-stream-{flight.name}", daemon=True)
    t.start()
    return t
