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

The plain `/audio` route registers a `plain` flight too (no buffer readers),
so a stream request arriving while `/audio` synthesises waits for that file
instead of starting a second breeze request.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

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
            on_complete: Callable[[bytes], None]) -> None:
    """Producer body (run in its own daemon thread). Reads the upstream
    response to the end, teeing into `flight`; on a clean end hands the raw
    bytes to `on_complete` (re-encode + cache write) BEFORE releasing the
    key, so anyone who finds no flight afterwards finds the file."""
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
        on_complete(bytes(flight.buf))
    except Exception as e:  # noqa: BLE001 — every failure ends the flight
        error = e
        log.warning("[voice-stream] %s failed: %s: %s", flight.name, type(e).__name__, e)
    finally:
        flights.release(flight)
        flight.finish(error)


def start_producer(flights: Flights, flight: Flight,
                   open_upstream: Callable[[], requests.Response],
                   on_complete: Callable[[bytes], None]) -> threading.Thread:
    t = threading.Thread(target=produce, args=(flights, flight, open_upstream, on_complete),
                         name=f"voice-stream-{flight.name}", daemon=True)
    t.start()
    return t
