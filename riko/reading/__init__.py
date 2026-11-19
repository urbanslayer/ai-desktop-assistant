"""Read-aloud (docs/READ_ALOUD.md): she narrates a whole book to him.

Desktop half: streaming extractors, the chunker, the narrator thread,
bookmarks against the hub, the client tools. `install()` wires it into the
desktop app (tools + session hooks); everything else is plain imports so
tests can run it without Qt or audio.
"""

from __future__ import annotations

from . import config  # noqa: F401  (re-export surface)
from .config import load as load_config
from .narrator import ReadingManager
from .tools import reading_executors, reading_tools


def install(cfg, *, session=None, sense=None, runtime=None, manager=None,
            hub=None, hub_provider=None, bridge=None):
    """Build the ReadingManager and register the reading tools.

    Returns the manager (None on failure — read-aloud off must never kill
    the app; desktop.py wraps this call in try/except too). `hub` defaults
    to the shared riko.hub_client client. With runtime=None the manager
    still works for tray/riko-ctl control, just without model tools.
    """
    from riko import client_tools
    from riko import hub_client as hub_client_mod
    from . import sources as sources_mod

    rcfg = load_config(cfg or {})
    if not rcfg.get("enabled", True):
        return None
    hub = hub or hub_client_mod.get()

    if manager is None:
        manager = ReadingManager(rcfg, hub=hub, session=session,
                                 persona_fn=hub_client_mod.active_persona)

    def _resolve(**kw):
        return sources_mod.resolve(hub=hub, sense=sense,
                                   doc_converter=rcfg.get("doc_converter",
                                                          "auto"), **kw)

    executors = reading_executors(manager, resolve_fn=_resolve)
    if runtime is not None:
        def provider(sense=None):
            return reading_tools(), executors

        client_tools.register_extra(provider, always=True)
        runtime.set_tools(client_tools.desktop_tools(sense),
                          client_tools.make_executors(
                              bridge, sense,
                              getattr(runtime, "awareness_toggle", None)))
    manager.resolve_fn = _resolve
    manager.tool_executors = executors
    return manager


__all__ = ["ReadingManager", "load_config", "install", "reading_tools",
           "reading_executors"]
