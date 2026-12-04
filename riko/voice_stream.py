"""Streamed hub voice: she starts talking while Breeze is still generating.

docs/VOICE_STREAM.md, round VS2 (desktop side). The hub's
`audio_stream_url` (GET with the hub key) answers either a cached WAV file
or a progressive WAV / MP3 that grows as Breeze synthesises. This module:

  open_hub_stream(hub, url)  opens it and reads up to the FIRST body byte.
                             Anything that fails before that raises, so the
                             session falls back to the blocking /audio path.
  StreamClip                 pumps the rest of the hub stream into memory and
                             a tee file under client/audio/, and lets any
                             number of page readers (the viewer's
                             /stream/<token> route) follow it live.
  page_deadline(...)         how long the viewer waits for the page's
                             'ended': estimate + 10 s, pushed out while
                             bytes are still arriving.

A stream that ends early (connection closed before a clean end) is an
error: the page route then closes its connection without the chunked
terminator so the browser sees a failed load, and the viewer reports
'failed'. The hub key never leaves this process — the page only ever sees
the viewer's one-time token URL.
"""
import struct
import threading
import time

DEFAULT_BYTE_RATE = 48000      # s16le mono 24 kHz: Breeze's stream format
PAGE_SLACK_S = 10.0            # the page-ended grace, as in viewer.play
READ_CPS = 15.0                # chars/s when the hub sends no estimate
CHUNK = 4096                   # chunked hub bodies yield per chunk anyway


class StreamError(RuntimeError):
    """The hub stream failed before its first byte (caller falls back)."""


def parse_estimate(value):
    """X-Riko-Audio-Estimate-S -> positive float seconds, or None."""
    try:
        s = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return s if s > 0 and s == s and s != float("inf") else None


def text_estimate(text, cps=READ_CPS, minimum=2.0):
    """Fallback estimate from the spoken text (~15 chars/s)."""
    return max(minimum, len(str(text or "")) / cps)


def wav_layout(header):
    """(byte_rate, data_offset) of a RIFF/WAVE header, or None when `header`
    isn't a WAV (yet). Walks the chunks, so LIST/fact chunks are fine; the
    data chunk's size field is ignored (streamed headers carry a max/unknown
    length there)."""
    b = bytes(header)
    if len(b) < 12 or b[:4] != b"RIFF" or b[8:12] != b"WAVE":
        return None
    pos, byte_rate = 12, None
    while pos + 8 <= len(b):
        cid, size = b[pos:pos + 4], struct.unpack("<I", b[pos + 4:pos + 8])[0]
        if cid == b"fmt " and pos + 8 + 12 <= len(b):
            byte_rate = struct.unpack("<I", b[pos + 16:pos + 20])[0] or None
        if cid == b"data":
            return (byte_rate or DEFAULT_BYTE_RATE, pos + 8)
        pos += 8 + size + (size & 1)
    return None


def page_deadline(started, estimate_s, last_byte_at=None, received_audio_s=0.0,
                  slack=None):
    """Monotonic time after which the viewer stops waiting for the page.

    Never a fixed bound that can cut a long reply: at least estimate+slack
    after the clip was queued, at least `slack` after the LAST byte arrived
    (bytes still flowing = she is still being generated), and at least
    received-audio+slack after the start (playback began right after the
    first byte, so it cannot legitimately run longer than that)."""
    slack = PAGE_SLACK_S if slack is None else slack
    deadline = started + max(0.0, float(estimate_s or 0.0)) + slack
    if last_byte_at is not None:
        deadline = max(deadline, last_byte_at + slack)
    if received_audio_s:
        deadline = max(deadline, started + received_audio_s + slack)
    return deadline


class HubAudioStream:
    """An opened hub audio stream whose first body byte already arrived."""

    def __init__(self, first, chunks, content_type="audio/wav", estimate_s=None,
                 close=None):
        self.first = bytes(first)
        self.chunks = chunks            # iterator of the remaining bytes
        self.content_type = content_type or "audio/wav"
        self.estimate_s = estimate_s
        self._close = close
        self.opened_at = time.monotonic()

    def close(self):
        if self._close is not None:
            try:
                self._close()
            except Exception:  # noqa: BLE001 — closing a dead socket
                pass

    @property
    def is_mp3(self):
        return "mpeg" in self.content_type or "mp3" in self.content_type


def open_hub_stream(hub, url):
    """GET the hub's audio_stream_url and wait for the FIRST body byte.

    Returns a HubAudioStream. Raises (HubError / StreamError / requests
    errors) for anything that goes wrong before that byte: the caller then
    uses today's blocking /audio path, so nothing is ever played twice."""
    response = hub.open_audio_stream(url)
    try:
        ctype = (response.headers.get("Content-Type") or "audio/wav").split(";")[0].strip()
        if not (ctype.startswith("audio/") or ctype == "application/octet-stream"):
            raise StreamError(f"audio stream answered {ctype!r}, not audio")
        chunks = response.iter_content(chunk_size=CHUNK)
        first = b""
        for c in chunks:
            if c:
                first = c
                break
        if not first:
            raise StreamError("audio stream ended before its first byte")
        estimate = parse_estimate(response.headers.get("X-Riko-Audio-Estimate-S"))
    except BaseException:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    return HubAudioStream(first, chunks, ctype, estimate, response.close)


class StreamClip:
    """The hub stream as the page sees it: pumped into memory + a tee file,
    readable from any offset by any number of page requests, live."""

    def __init__(self, stream, tee_path=None, token=""):
        self.stream = stream
        self.token = token
        self.tee_path = tee_path
        self.content_type = stream.content_type
        self.buf = bytearray()
        self.cond = threading.Condition()
        self.done = False               # the hub stream is over (clean or not)
        self.error = None               # str: it ended badly (truncated, timeout)
        self.cancelled = False          # play is over: readers drop out
        self.started = time.monotonic()
        self.last_byte_at = None
        self.first_page_byte_at = None  # when the page route sent byte 0 (probe)
        self.page_bytes = 0
        self._layout = None
        self._thread = None

    # ── the pump (hub -> memory + tee) ─────────────────────────────────
    def start(self):
        self._thread = threading.Thread(target=self._pump, daemon=True,
                                        name=f"voice-stream-{self.token[:6]}")
        self._thread.start()
        return self

    def _append(self, data, tee):
        if tee is not None:
            tee.write(data)
            tee.flush()
        with self.cond:
            self.buf += data
            self.last_byte_at = time.monotonic()
            if self._layout is None and not self.stream.is_mp3:
                self._layout = wav_layout(self.buf[:4096])
            self.cond.notify_all()

    def _pump(self):
        tee = None
        err = None
        try:
            if self.tee_path is not None:
                try:
                    tee = open(self.tee_path, "wb")
                except OSError as e:
                    print(f"[voice-stream] tee file failed: {e}", flush=True)
            self._append(self.stream.first, tee)
            for chunk in self.stream.chunks:
                if self.cancelled:
                    break
                if chunk:
                    self._append(chunk, tee)
        except Exception as e:  # noqa: BLE001 — truncated body, read timeout...
            err = f"{type(e).__name__}: {e}"
        finally:
            if tee is not None:
                try:
                    tee.close()
                except OSError:
                    pass
            self.stream.close()
            with self.cond:
                if err and not self.cancelled:
                    self.error = err
                self.done = True
                self.cond.notify_all()

    # ── readers ────────────────────────────────────────────────────────
    def read_from(self, offset, timeout=1.0):
        """(new bytes from `offset`, finished_clean, failed) — waits up to
        `timeout` for news. finished_clean only once every byte was read."""
        with self.cond:
            if len(self.buf) <= offset and not self.done and not self.cancelled:
                self.cond.wait(timeout)
            data = bytes(self.buf[offset:])
            failed = bool(self.error) or (self.cancelled and not self.done)
            finished = self.done and not self.error and not data
            return data, finished, failed

    def note_page_bytes(self, n):
        if self.first_page_byte_at is None:
            self.first_page_byte_at = time.monotonic()
        self.page_bytes += n

    def wait_done(self, timeout=None):
        with self.cond:
            return self.cond.wait_for(lambda: self.done, timeout)

    def cancel(self):
        """Play is over (stopped / timeout): stop pumping, drop readers."""
        with self.cond:
            if self.done:
                return
            self.cancelled = True
            self.cond.notify_all()
        self.stream.close()

    # ── what we know about its length ──────────────────────────────────
    @property
    def byte_count(self):
        return len(self.buf)

    def audio_seconds(self):
        """Seconds of audio received so far (WAV: data bytes / byte rate;
        MP3: unknown -> 0)."""
        with self.cond:
            if self._layout is None:
                return 0.0
            rate, offset = self._layout
            return max(0, len(self.buf) - offset) / float(rate)

    def deadline(self, estimate_s, slack=None, started=None):
        return page_deadline(self.started if started is None else started,
                             estimate_s, self.last_byte_at, self.audio_seconds(), slack)
