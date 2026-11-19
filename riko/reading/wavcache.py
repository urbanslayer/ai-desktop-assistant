"""Per-chunk WAV files (prefetch needs one file per clip, viewer.play
reads by path). soundfile stays a lazy import so audio-less test runners
never touch it."""

from __future__ import annotations

from pathlib import Path


def write_wav(directory: Path, name: str, data: bytes) -> Path:
    """Write hub /api/tts bytes to <dir>/<name>.wav (extension is part of
    the viewer URL). Bytes that already carry a RIFF header land verbatim;
    anything else is wrapped as a WAV container via soundfile."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.wav"
    tmp = path.with_name(f".{name}.tmp")
    if data[:4] == b"RIFF" or data[:4] == b"FORM":
        tmp.write_bytes(data)
    else:
        import io

        import soundfile as sf
        audio, rate = sf.read(io.BytesIO(data))
        sf.write(str(tmp), audio, rate)
    tmp.replace(path)
    return path
