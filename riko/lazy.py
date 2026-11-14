"""Lazy import proxies (docs/MEMORY.md, BACKLOG 16).

numpy + soundfile + sounddevice + the OpenAI SDK cost well over 100 MB of
process RSS combined, but desktop.py only needs them the first time VOICE
is used (a recording, a transcription, a WAV encode/decode). Importing
them at module top made every launch — and every typing-only session —
pay that cost inside the browser process.

These proxies hold the module NAME and resolve the real module (or one
named attribute of it) on FIRST attribute access / call, so
``import desktop`` stays light while uses like ``asr.sd.InputStream(...)``
or ``OpenAI(base_url=...)`` keep working unchanged. Existing tests that
inject fakes (``monkeypatch.setattr(asr, "sd", fake)``) still work: they
replace the proxy attribute before anything touches it.
"""
import importlib


class _LazyImport:
    __slots__ = ("_name", "_attr", "_obj")

    def __init__(self, name, attr=None):
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_attr", attr)
        object.__setattr__(self, "_obj", None)

    def _real(self):
        obj = self._obj
        if obj is None:
            mod = importlib.import_module(self._name)
            obj = getattr(mod, self._attr) if self._attr else mod
            object.__setattr__(self, "_obj", obj)
        return obj

    def __getattr__(self, item):
        return getattr(self._real(), item)

    def __call__(self, *args, **kwargs):
        return self._real()(*args, **kwargs)

    def __dir__(self):
        return dir(self._real())

    def __repr__(self):
        attr = f".{self._attr}" if self._attr else ""
        return f"<lazy import {self._name}{attr}>"


def lazy_module(name):
    """Like ``import <name> as x`` but only on first use of x."""
    return _LazyImport(name)


def lazy_attr(module_name, attr):
    """Like ``from <module_name> import <attr>`` but only on first use."""
    return _LazyImport(module_name, attr)
