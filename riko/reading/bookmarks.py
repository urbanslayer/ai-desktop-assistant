"""Bookmark client: hub store + offline pending saves (docs/READ_ALOUD.md).

Saves never block narration on the hub: when the hub is down or 5xx, the
save lands in `reading-pending.json` under the app-state dir
($RIKO_APP_STATE_DIR override — tests rule) and the next successful save
flushes it first. Matching for re-key (file edited in place / moved):
exact doc_key → same source.path → same title+format.
"""

from __future__ import annotations

import json
import time

from riko import appstate

PENDING_FILE = "reading-pending"   # appstate.state_path appends .json


def match_bookmark(bookmarks, doc_key: str, source: dict | None,
                   title: str, fmt: str):
    """The existing bookmark for this document (contract matching order),
    plus whether it needs a re-key to `doc_key`."""
    source = source or {}
    for b in bookmarks:
        if b.get("doc_key") == doc_key:
            return b, False
    for b in bookmarks:
        bs = b.get("source") or {}
        if (bs.get("kind") == source.get("kind")
                and source.get("kind") in ("file", "obsidian")
                and bs.get("path") == source.get("path")
                and b.get("format") == fmt):
            return b, True
    for b in bookmarks:
        if (b.get("title") == title and b.get("format") == fmt):
            return b, True
    return None, False


class BookmarkStore:
    def __init__(self, hub):
        self.hub = hub  # HubClient-shaped (or fake in tests)
        self._list_cache = None  # (expiry, bookmarks)

    # ── reads ────────────────────────────────────────────────
    def list(self, status=None, use_cache=True):
        if use_cache and self._list_cache and time.monotonic() < self._list_cache[0]:
            items = self._list_cache[1]
        else:
            items = list(self.hub.reading_list().get("bookmarks") or [])
            self._list_cache = (time.monotonic() + 20.0, items)
        if status:
            items = [b for b in items if b.get("status") == status]
        return items

    def invalidate(self):
        self._list_cache = None

    def get(self, doc_key):
        return self.hub.reading_get(doc_key)

    def latest_unfinished(self):
        for b in self.list():  # newest last_read_at first (hub order)
            if b.get("status") != "finished":
                return b
        return None

    # ── writes ───────────────────────────────────────────────
    def save(self, doc_key: str, body: dict, announce: str | None = None) -> bool:
        """PUT a bookmark; False (not raising) when the hub is unhappy —
        the body then waits in the pending file."""
        self._flush_pending()
        payload = dict(body)
        if announce:
            payload["announce"] = announce
        try:
            self.hub.reading_put(doc_key, payload)
            self._drop_pending(doc_key)
            self.invalidate()
            return True
        except Exception as exc:  # noqa: BLE001 — narration must not die here
            if getattr(exc, "status", None) in (400, 401, 403, 404, 422):
                print(f"[reading] bookmark rejected by hub: {exc}", flush=True)
                return False
            self._queue_pending(doc_key, payload)
            return False

    def delete(self, doc_key: str) -> bool:
        try:
            self.hub.reading_delete(doc_key)
            self.invalidate()
            return True
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) in (400, 401, 403, 404, 422):
                return False
            self._queue_pending(doc_key, {"__delete__": True})
            return False

    def rekey(self, old_key: str, new_key: str, body: dict) -> bool:
        """File edited/moved: PUT the new key with the old position, then
        DELETE the old key (contract order; a failed delete is harmless)."""
        ok = self.save(new_key, body)
        if ok:
            self.delete(old_key)
        return ok

    # ── pending file ─────────────────────────────────────────
    def _pending_path(self):
        return appstate.state_path(PENDING_FILE)

    def _load_pending(self) -> dict:
        try:
            data = json.loads(self._pending_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _store_pending(self, data: dict):
        try:
            path = self._pending_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _queue_pending(self, doc_key: str, payload: dict):
        data = self._load_pending()
        data[doc_key] = {"payload": payload, "ts": time.time()}
        self._store_pending(data)

    def _drop_pending(self, doc_key: str):
        data = self._load_pending()
        if doc_key in data:
            data.pop(doc_key, None)
            self._store_pending(data)

    def _flush_pending(self):
        data = self._load_pending()
        if not data:
            return
        for key, row in list(data.items()):
            payload = (row or {}).get("payload") or {}
            try:
                if payload.get("__delete__"):
                    self.hub.reading_delete(key)
                else:
                    self.hub.reading_put(key, payload)
                data.pop(key, None)
            except Exception as exc:  # noqa: BLE001 — still offline, retry later
                if getattr(exc, "status", None) in (400, 401, 403, 404, 422):
                    data.pop(key, None)
                else:
                    return
        self._store_pending(data)
