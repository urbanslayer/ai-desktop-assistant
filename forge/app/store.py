"""SQLite store for riko-forge (single file under /data, thread-safe).

Holds config, proposals, builds (+append-only build log), live tools, tool
secrets (the only secrets at rest) and cloud spend usage rows. stdlib only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

from .config import DEFAULT_CONFIG, merged_config
from .spec import endpoint_secret_names, migrate_manifest

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, state TEXT NOT NULL, created TEXT NOT NULL,
  body TEXT NOT NULL, build_id TEXT);
CREATE TABLE IF NOT EXISTS builds (
  id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, state TEXT NOT NULL,
  data TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
  planned_on TEXT);
CREATE TABLE IF NOT EXISTS build_log (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, build_id TEXT NOT NULL,
  ts TEXT NOT NULL, line TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tools (
  name TEXT PRIMARY KEY, version INTEGER NOT NULL, enabled INTEGER NOT NULL,
  retired INTEGER NOT NULL, manifest TEXT NOT NULL, calls INTEGER NOT NULL,
  last_error TEXT, deployed TEXT);
CREATE TABLE IF NOT EXISTS tool_secrets (
  tool TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL,
  PRIMARY KEY (tool, name));
CREATE TABLE IF NOT EXISTS tool_settings (
  tool TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL,
  PRIMARY KEY (tool, name));
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, month TEXT NOT NULL,
  day TEXT NOT NULL, backend TEXT NOT NULL, cost REAL NOT NULL,
  cost_unknown INTEGER NOT NULL, paid INTEGER NOT NULL,
  tool TEXT, build_id TEXT);
"""

# TF9: columns added to a pre-TF9 database (one-time, idempotent).
_MIGRATE_COLUMNS = {
    "proposals": [("assessment", "TEXT"), ("error", "TEXT"),
                  ("option", "TEXT")],
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Store:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        self.tools_dir = os.path.join(data_dir, "tools")
        os.makedirs(self.tools_dir, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(data_dir, "forge.db"),
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.executescript(_SCHEMA)
            self.db.commit()
            self._migrate_tf9()

    # -- TF9 startup migrations (idempotent) ----------------------------------
    def _migrate_tf9(self):
        """Runs on every open; each step is a no-op once applied.

        1. proposals gains assessment/error/option columns (pre-TF9 dbs).
        2. stored manifests with the v1 `hosts` list become v2 endpoints
           (https/read/443) — ONE-WAY, so later reads never re-convert.
        3. a proposal whose build FAILED must read as failed (the live eve
           DB holds p000001 approved with b000001 failed from TF1).
        """
        for table, cols in _MIGRATE_COLUMNS.items():
            have = {r["name"] for r in self.db.execute(
                f"PRAGMA table_info({table})").fetchall()}
            for name, typ in cols:
                if name not in have:
                    self.db.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
        # (2) manifests: proposals (body) + builds + tools
        for pid, raw in self.db.execute(
                "SELECT id, body FROM proposals").fetchall():
            try:
                d = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(d, dict) and isinstance(d.get("manifest"), dict) \
                    and "hosts" in d["manifest"] \
                    and "endpoints" not in d["manifest"]:
                d["manifest"] = migrate_manifest(d["manifest"])
                self.db.execute("UPDATE proposals SET body=? WHERE id=?",
                                (json.dumps(d), pid))
        for bid, raw in self.db.execute(
                "SELECT id, data FROM builds").fetchall():
            d = json.loads(raw)
            m = d.get("manifest")
            if isinstance(m, dict) and "hosts" in m and "endpoints" not in m:
                d["manifest"] = migrate_manifest(m)
                self.db.execute("UPDATE builds SET data=? WHERE id=?",
                                (json.dumps(d), bid))
        for name, raw in self.db.execute(
                "SELECT name, manifest FROM tools").fetchall():
            m = json.loads(raw)
            if isinstance(m, dict) and "hosts" in m and "endpoints" not in m:
                self.db.execute("UPDATE tools SET manifest=? WHERE name=?",
                                (json.dumps(migrate_manifest(m)), name))
        # (3) failed builds drag their proposal down (contract: TF9)
        rows = self.db.execute(
            "SELECT p.id FROM proposals p JOIN builds b ON b.id=p.build_id "
            "WHERE p.state='approved' AND b.state='failed'").fetchall()
        for r in rows:
            self.db.execute("UPDATE proposals SET state='failed' WHERE id=?",
                            (r["id"],))
        self.db.commit()

    # -- kv ------------------------------------------------------------------
    def kv_get(self, key, default=None):
        with self._lock:
            row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key, value):
        with self._lock:
            self.db.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            self.db.commit()

    def next_id(self, prefix: str) -> str:
        with self._lock:
            n = int(self.kv_get(f"seq:{prefix}", "0")) + 1
            self.kv_set(f"seq:{prefix}", str(n))
        return f"{prefix}{n:06d}"

    # -- config ----------------------------------------------------------------
    def config(self) -> dict:
        raw = self.kv_get("config")
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if raw:
            saved = json.loads(raw)
            for section in ("claude_code", "openai", "caps"):
                cfg[section].update(saved.get(section, {}))
            cfg["backend"] = saved.get("backend", cfg["backend"])
        return cfg

    def save_config(self, cfg: dict):
        self.kv_set("config", json.dumps(cfg))

    def patch_config(self, patch: dict) -> dict:
        cfg = merged_config(self.config(), patch)
        self.save_config(cfg)
        return cfg

    # -- proposals ---------------------------------------------------------------
    def create_proposal(self, body: dict) -> str:
        pid = self.next_id("p")
        with self._lock:
            self.db.execute(
                "INSERT INTO proposals(id,state,created,body) VALUES(?,?,?,?)",
                (pid, "proposed", now_iso(), json.dumps(body)))
            self.db.commit()
        return pid

    def get_proposal(self, pid: str):
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["body"] = json.loads(d["body"])
        if d.get("assessment"):
            try:
                d["assessment"] = json.loads(d["assessment"])
            except json.JSONDecodeError:
                d["assessment"] = None
        else:
            d["assessment"] = None
        return d

    def list_proposals(self, state: str | None = None):
        q = "SELECT * FROM proposals"
        args: tuple = ()
        if state:
            q += " WHERE state=?"
            args = (state,)
        q += " ORDER BY created"
        with self._lock:
            rows = self.db.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["body"] = json.loads(d["body"])
            if d.get("assessment"):
                try:
                    d["assessment"] = json.loads(d["assessment"])
                except json.JSONDecodeError:
                    d["assessment"] = None
            else:
                d["assessment"] = None
            out.append(d)
        return out

    def set_proposal(self, pid, *, state=None, build_id=None, assessment=None,
                     error=None, option=None, clear_error: bool = False):
        with self._lock:
            if state:
                self.db.execute("UPDATE proposals SET state=? WHERE id=?", (state, pid))
            if build_id:
                self.db.execute("UPDATE proposals SET build_id=? WHERE id=?", (build_id, pid))
            if assessment is not None:
                self.db.execute("UPDATE proposals SET assessment=? WHERE id=?",
                                (json.dumps(assessment), pid))
            if error is not None:
                self.db.execute("UPDATE proposals SET error=? WHERE id=?",
                                (str(error)[:500], pid))
            if clear_error:
                self.db.execute("UPDATE proposals SET error=NULL WHERE id=?", (pid,))
            if option is not None:
                self.db.execute("UPDATE proposals SET option=? WHERE id=?",
                                (str(option)[:64], pid))
            self.db.commit()

    def open_proposal_count(self) -> int:
        """States that still await an owner/assessment outcome (TF9 added
        assessing/assessed/assess_failed)."""
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) c FROM proposals WHERE state IN "
                "('proposed','assessing','assessed','assess_failed','approved')"
            ).fetchone()
        return row["c"]

    # -- builds -------------------------------------------------------------------
    def create_build(self, proposal_id: str, data: dict) -> str:
        bid = self.next_id("b")
        with self._lock:
            self.db.execute(
                "INSERT INTO builds(id,proposal_id,state,data,created,updated) "
                "VALUES(?,?,?,?,?,?)",
                (bid, proposal_id, "approved", json.dumps(data), now_iso(), now_iso()))
            self.db.commit()
        return bid

    def get_build(self, bid: str):
        with self._lock:
            row = self.db.execute("SELECT * FROM builds WHERE id=?", (bid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["data"] = json.loads(d["data"])
        return d

    def update_build(self, bid, *, state: str | None = None, **data):
        with self._lock:
            row = self.db.execute("SELECT data FROM builds WHERE id=?", (bid,)).fetchone()
            cur = json.loads(row["data"]) if row else {}
            cur.update(data)
            st = state or ""
            planned = ""
            if state == "planning" and not self.db.execute(
                    "SELECT planned_on FROM builds WHERE id=?",
                    (bid,)).fetchone()["planned_on"]:
                planned = _utc_today()
            self.db.execute(
                "UPDATE builds SET state=COALESCE(NULLIF(?,''),state), data=?, updated=?,"
                " planned_on=COALESCE(planned_on,?) WHERE id=?",
                (st, json.dumps(cur), now_iso(), planned, bid))
            self.db.commit()

    def build_log_append(self, bid: str, line: str):
        with self._lock:
            self.db.execute("INSERT INTO build_log(build_id,ts,line) VALUES(?,?,?)",
                            (bid, now_iso(), str(line)[:2000]))
            self.db.commit()

    def build_log(self, bid: str):
        with self._lock:
            rows = self.db.execute(
                "SELECT ts,line FROM build_log WHERE build_id=? ORDER BY seq",
                (bid,)).fetchall()
        return [dict(r) for r in rows]

    def builds_today(self) -> int:
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) c FROM builds WHERE planned_on=?",
                (_utc_today(),)).fetchone()
        return row["c"]

    def queued_builds(self) -> list[str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id FROM builds WHERE state IN "
                "('approved','planning','implementing','testing','reviewing') "
                "ORDER BY created").fetchall()
        return [r["id"] for r in rows]

    # -- tools ------------------------------------------------------------------------
    def upsert_tool(self, manifest: dict, *, enabled=True):
        with self._lock:
            self.db.execute(
                "INSERT INTO tools(name,version,enabled,retired,manifest,calls) "
                "VALUES(?,?,?,?,?,0) ON CONFLICT(name) DO UPDATE SET "
                "version=excluded.version, enabled=excluded.enabled, "
                "retired=0, manifest=excluded.manifest, deployed=?",
                (manifest["name"], manifest["version"], int(enabled), 0,
                 json.dumps(manifest), now_iso()))
            self.db.commit()
        self.bump_tools_version()

    def get_tool(self, name: str):
        with self._lock:
            row = self.db.execute("SELECT * FROM tools WHERE name=?", (name,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["manifest"] = json.loads(d["manifest"])
        return d

    def list_tools(self, *, live_only=True):
        with self._lock:
            rows = self.db.execute("SELECT * FROM tools ORDER BY name").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["manifest"] = json.loads(d["manifest"])
            if live_only and (d["retired"] or not d["enabled"]):
                continue
            out.append(d)
        return out

    def tool_count(self) -> int:  # live-or-building ceiling support
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) c FROM tools WHERE retired=0").fetchone()
        return row["c"]

    def set_tool(self, name, *, enabled=None, retired=None, last_error=None):
        with self._lock:
            if enabled is not None:
                self.db.execute("UPDATE tools SET enabled=? WHERE name=?",
                                (int(bool(enabled)), name))
            if retired is not None:
                self.db.execute("UPDATE tools SET retired=? WHERE name=?",
                                (int(bool(retired)), name))
            if last_error is not None:
                self.db.execute("UPDATE tools SET last_error=? WHERE name=?",
                                (last_error[:500], name))
            self.db.commit()
        self.bump_tools_version()

    def note_call(self, name, ok: bool, error: str = ""):
        with self._lock:
            self.db.execute(
                "UPDATE tools SET calls=calls+1, last_error=? WHERE name=?",
                (None if ok else error[:500], name))
            self.db.commit()

    # -- tool secrets (only secrets at rest; masked by every route) --------------
    def set_tool_secret(self, tool, name, value):
        with self._lock:
            if value is None:
                self.db.execute("DELETE FROM tool_secrets WHERE tool=? AND name=?",
                                (tool, name))
            else:
                self.db.execute(
                    "INSERT INTO tool_secrets(tool,name,value) VALUES(?,?,?) "
                    "ON CONFLICT(tool,name) DO UPDATE SET value=excluded.value",
                    (tool, name, str(value)))
            self.db.commit()

    def tool_secrets(self, tool) -> dict[str, str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT name,value FROM tool_secrets WHERE tool=?", (tool,)).fetchall()
        return {r["name"]: r["value"] for r in rows}

    # -- settings (TF9): same storage shape, but values are PLAIN — owner ----
    # -- actions are internal; only secrets keep the never-return rule. -------
    def set_tool_setting(self, tool, name, value):
        with self._lock:
            if value is None:
                self.db.execute("DELETE FROM tool_settings WHERE tool=? AND name=?",
                                (tool, name))
            else:
                self.db.execute(
                    "INSERT INTO tool_settings(tool,name,value) VALUES(?,?,?) "
                    "ON CONFLICT(tool,name) DO UPDATE SET value=excluded.value",
                    (tool, name, str(value)))
            self.db.commit()

    def tool_settings(self, tool) -> dict[str, str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT name,value FROM tool_settings WHERE tool=?", (tool,)).fetchall()
        return {r["name"]: r["value"] for r in rows}

    def tool_missing(self, tool, manifest: dict) -> list[str]:
        """Declared settings + secrets still unset, sorted. Deploy's gate."""
        have_g = set(self.tool_settings(tool))
        have_s = set(self.tool_secrets(tool))
        return sorted([n for n in (manifest or {}).get("settings", [])
                       if n not in have_g]
                      + [n for n in (manifest or {}).get("secrets", [])
                         if n not in have_s])

    def tool_runner_secrets(self, tool, manifest: dict) -> dict[str, str]:
        """Secret values the runner may receive: everything EXCEPT endpoint
        (brokered) credentials — those values never enter the runner (TF9)."""
        ep_names = endpoint_secret_names(manifest)
        return {k: v for k, v in self.tool_secrets(tool).items()
                if k not in ep_names}

    # -- ssh host keys (TF9 pinning: endpoint id -> SHA256 fingerprint) ------
    def ssh_host_keys(self, tool) -> dict[str, str]:
        raw = self.kv_get(f"sshkeys:{tool}")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def set_ssh_host_key(self, tool, endpoint_id: str, fingerprint: str):
        keys = self.ssh_host_keys(tool)
        keys[endpoint_id] = fingerprint
        self.kv_set(f"sshkeys:{tool}", json.dumps(keys))

    # -- TF9 assessment daily counter (caps.assessments_per_day) -------------
    def assessments_today(self) -> int:
        try:
            return int(self.kv_get(f"assess:{_utc_today()}", "0") or 0)
        except ValueError:
            return 0

    def note_assessment(self) -> int:
        with self._lock:
            key = f"assess:{_utc_today()}"
            row = self.db.execute("SELECT value FROM kv WHERE key=?",
                                  (key,)).fetchone()
            n = int(row["value"]) + 1 if row else 1
            self.db.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) "
                "DO UPDATE SET value=excluded.value", (key, str(n)))
            self.db.commit()
        return n

    # -- usage / caps ---------------------------------------------------------------
    def add_usage(self, backend: str, *, cost: float, cost_unknown: bool,
                  paid: bool, build_id: str | None = None):
        now = datetime.now(timezone.utc)
        with self._lock:
            self.db.execute(
                "INSERT INTO usage(month,day,backend,cost,cost_unknown,paid,build_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (now.strftime("%Y-%m"), now.strftime("%Y-%m-%d"), backend,
                 float(cost), int(bool(cost_unknown)), int(bool(paid)), build_id))
            self.db.commit()

    def spend_month_usd(self) -> float:
        """Paid-backend spend this calendar month (claude-code notional cost
        is logged but does not count, per owner decision)."""
        with self._lock:
            row = self.db.execute(
                "SELECT COALESCE(SUM(cost),0.0) s FROM usage "
                "WHERE month=? AND paid=1 AND cost_unknown=0",
                (datetime.now(timezone.utc).strftime("%Y-%m"),)).fetchone()
        return float(row["s"])

    def unknown_calls_month(self) -> int:
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) c FROM usage WHERE month=? AND cost_unknown=1",
                (datetime.now(timezone.utc).strftime("%Y-%m"),)).fetchone()
        return row["c"]

    # -- tools_version (hub poll hook) ------------------------------------------
    def tools_version(self) -> int:
        return int(self.kv_get("tools_version", "1"))

    def bump_tools_version(self):
        self.kv_set("tools_version", str(self.tools_version() + 1))
