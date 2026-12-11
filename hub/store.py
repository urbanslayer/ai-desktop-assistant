"""SQLite store for the hub: personas, messages, settings and the state version.

One connection, ``check_same_thread=False``, guarded by a lock — FastAPI runs
sync endpoints on its threadpool, so every access goes through the lock.
WAL mode keeps readers from blocking the writer. Schema migrations use the
``user_version`` pragma (SCHEMA_VERSION below is the target).
"""
import json
import random
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

try:  # package import (repo root) vs standalone (`python server.py` in hub/)
    from . import memory as _memory
except (ImportError, SystemError):  # standalone: hub/ is on sys.path
    import memory as _memory  # type: ignore[no-redef]

SCHEMA_VERSION = 15

# Voice migration for personas written before the voice round (docs/VOICE.md):
# a bland design-mode voice with a random seed, so they keep talking after the
# upgrade until the user personalises them.
GENERIC_VOICE_DESCRIPTION = "A young woman with a clear, friendly voice."


def default_voice(description: str = GENERIC_VOICE_DESCRIPTION) -> dict:
    """Fresh per-persona voice: design mode, fixed random seed for stability."""
    return {
        "mode": "design",
        "description": description,
        "style": "",
        "ref_text": "",
        "has_reference": False,
        "seed": random.randint(1, 2_147_483_646),
        "cfg_scale": None,
    }

_SCHEMA_V1 = """
CREATE TABLE personas(
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  keywords       TEXT NOT NULL DEFAULT '[]',   -- JSON array
  system_prompt  TEXT NOT NULL DEFAULT '',
  greeting       TEXT NOT NULL DEFAULT '',
  tts_voice      TEXT NOT NULL DEFAULT '',
  avatar_version INTEGER NOT NULL DEFAULT 0,
  has_avatar     INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);
CREATE TABLE messages(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,   -- global, monotonic
  persona    TEXT NOT NULL,
  role       TEXT NOT NULL,                      -- user | assistant
  content    TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT '',           -- desktop | terminal | android | web | import
  created_at TEXT NOT NULL
);
CREATE INDEX idx_messages_persona ON messages(persona, id);
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- JSON values
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);      -- version, active
"""

# Emotion + tools round (docs/ROUNDS.md R1-B). The tool_log is a ring in
# practice: keep_tool_log() trims to TOOL_LOG_KEEP newest rows.
_TOOL_LOG_KEEP = 1000
_SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS tool_log(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  persona    TEXT NOT NULL,
  tool       TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT 'hub',    -- hub | client
  arguments  TEXT NOT NULL DEFAULT '',       -- JSON, truncated
  ok         INTEGER NOT NULL DEFAULT 1,
  error      TEXT NOT NULL DEFAULT '',
  ms         INTEGER NOT NULL DEFAULT 0,
  approval   TEXT NOT NULL DEFAULT ''        -- '' | approved | denied | not approved | …
);
"""

# Long-term memory round (docs/WALK_MEMORY.md M): a facts table plus an FTS5
# index. The FTS index is a plain content table kept in sync by triggers —
# if this Python's SQLite has no FTS5 module the hub degrades to LIKE search
# (Store.fts_enabled is then False) and nothing else changes.
_SCHEMA_V6 = """
CREATE TABLE IF NOT EXISTS facts(
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  text              TEXT NOT NULL,
  scope             TEXT NOT NULL DEFAULT 'user',   -- user | persona:<id>
  pinned            INTEGER NOT NULL DEFAULT 0,
  source_message_id INTEGER,                        -- the user message it came from
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  last_used_at      TEXT,                           -- last time it entered a prompt
  use_count         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_facts_scope ON facts(scope, id);
"""

_SCHEMA_V6_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text);
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
  DELETE FROM facts_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE OF text ON facts BEGIN
  UPDATE facts_fts SET text = new.text WHERE rowid = new.id;
END;
"""

# docs/TIMERS.md H — one-shot timers. `due_at` is UTC ISO (now_iso format);
# `cancel_on` a JSON array of cancel events; `captured` the settings/tool_ids
# snapshot the set-turn took (the fire turn runs with those, not the settings
# of the moment). `status`: pending | firing | fired | cancelled | failed.
# `firing` = the scheduler claimed it and is waiting for the persona lock
# (never-interrupt); a restart resets firing -> pending so it fires late.
_SCHEMA_V8 = """
CREATE TABLE IF NOT EXISTS timers(
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  persona_id        TEXT NOT NULL,
  label             TEXT NOT NULL DEFAULT '',
  prompt            TEXT NOT NULL,
  due_at            TEXT NOT NULL,
  cancel_on         TEXT NOT NULL DEFAULT '[]',
  captured          TEXT NOT NULL DEFAULT '{}',
  status            TEXT NOT NULL DEFAULT 'pending',
  created_at        TEXT NOT NULL,
  fired_at          TEXT,
  result_message_id INTEGER,
  error             TEXT NOT NULL DEFAULT '',
  retry_count       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_timers_due ON timers(status, due_at);
CREATE INDEX IF NOT EXISTS idx_timers_persona ON timers(persona_id, status);
"""

# Custom animations (docs/SELF_ANIMATION.md): persona-owned keyframe sets,
# scoped to the avatar model they were authored on (sha256 of the persona's
# VRM bytes, 'default' when it has no uploaded avatar).
_SCHEMA_V10 = """
CREATE TABLE IF NOT EXISTS animations(
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  persona_id      TEXT NOT NULL,
  model_sha256    TEXT NOT NULL,
  name            TEXT NOT NULL,
  description     TEXT NOT NULL DEFAULT '',
  duration_s      REAL NOT NULL,
  loop            INTEGER NOT NULL DEFAULT 0,
  ease            TEXT NOT NULL DEFAULT 'smooth',
  keyframes_json  TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'draft',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE(persona_id, model_sha256, name)
);
CREATE INDEX IF NOT EXISTS idx_animations_persona
  ON animations(persona_id, model_sha256);
"""

# Read-aloud round (docs/READ_ALOUD.md): owner-wide reading bookmarks (one
# store for all personas and clients; doc_key is the first 32 hex of the
# raw-file sha256) and the web-page document uploads streamed to disk.
# create-if-missing: safe on an existing hub.db at any older version.
_SCHEMA_V11 = """
CREATE TABLE IF NOT EXISTS reading_bookmarks(
  doc_key         TEXT PRIMARY KEY,
  title           TEXT NOT NULL DEFAULT '',
  source_kind     TEXT NOT NULL DEFAULT 'file',
  source_json     TEXT NOT NULL DEFAULT '{}',   -- the source object minus kind
  format          TEXT NOT NULL DEFAULT '',
  size_bytes      INTEGER NOT NULL DEFAULT 0,
  chapters_total  INTEGER NOT NULL DEFAULT 0,
  chapter_index   INTEGER NOT NULL DEFAULT 0,
  chapter_title   TEXT NOT NULL DEFAULT '',
  paragraph_index INTEGER NOT NULL DEFAULT 0,
  sentence_index  INTEGER NOT NULL DEFAULT 0,
  progress        REAL NOT NULL DEFAULT 0,
  status          TEXT NOT NULL DEFAULT 'paused',
  persona         TEXT NOT NULL DEFAULT '',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  last_read_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_reading_last_read
  ON reading_bookmarks(last_read_at);
CREATE TABLE IF NOT EXISTS reading_uploads(
  id          TEXT PRIMARY KEY,
  filename    TEXT NOT NULL,
  format      TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL DEFAULT 0,
  sha256      TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL
);
"""

# Motion round (docs/SELF_ANIMATION.md Round M2): animations gain
# `kind` (keyframes | vrma) + provenance for generated clips. A vrma row
# retargets to ANY model, so its model_sha256 is ANIM_MODEL_ANY ('') and
# every model-scoped listing includes it; the .vrma bytes live on disk
# under the data dir (vrma_file relative to it), never in the DB row.
# create-if-missing ALTERs in _migrate: safe on a hub.db written by any
# older version.

# model_sha256 sentinel for model-independent (VRMA) animation rows
ANIM_MODEL_ANY = ""
KIND_KEYFRAMES = "keyframes"
KIND_VRMA = "vrma"

# Conversation memory round M2 (docs/CONVERSATION_MEMORY.md): episodes =
# runs of one persona's messages with no gap > memory.episode_gap_minutes,
# summarised by the hub's own LLM in the background. `status` open|closed;
# `rolling_through_msg_id` = last message the rolling summary of the OPEN
# episode covers (0 = none). embedding = float32 BLOB of title+summary,
# embed_model the embedder id that produced it (stale when it changes);
# `model` = the LLM that wrote the summary. FTS5 on title+summary mirrors
# the facts_fts pattern (plain content table + triggers, best-effort).
_SCHEMA_V13 = """
CREATE TABLE IF NOT EXISTS episodes(
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  persona_id             TEXT NOT NULL,
  start_msg_id           INTEGER NOT NULL,
  end_msg_id             INTEGER NOT NULL,
  started_at             TEXT NOT NULL,
  ended_at               TEXT,
  title                  TEXT NOT NULL DEFAULT '',
  summary                TEXT NOT NULL DEFAULT '',
  embedding              BLOB,
  embed_model            TEXT NOT NULL DEFAULT '',
  model                  TEXT NOT NULL DEFAULT '',
  status                 TEXT NOT NULL DEFAULT 'closed',  -- open | closed
  rolling_through_msg_id INTEGER NOT NULL DEFAULT 0,
  error                  TEXT NOT NULL DEFAULT '',        -- last summariser failure
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_persona ON episodes(persona_id, id);
CREATE INDEX IF NOT EXISTS idx_episodes_status ON episodes(status, id);
"""

_SCHEMA_V13_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(text);
CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
  INSERT INTO episodes_fts(rowid, text)
  VALUES (new.id, new.title || ' ' || new.summary);
END;
CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
  DELETE FROM episodes_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE OF title, summary ON episodes BEGIN
  UPDATE episodes_fts SET text = new.title || ' ' || new.summary
  WHERE rowid = new.id;
END;
"""


# Web chat round WC1 (docs/WEBCHAT.md "Data model"): conversations. Every
# persona has exactly one Main conversation 'main-<persona_id>' (what the
# desktop/Show talk in — POST /api/chat without conversation_id); web chats
# are 'c_' + 12 url-safe chars. messages/episodes carry the conversation id;
# `messages.persona` stays the persona that wrote/received that row (a chat
# whose persona was switched holds rows of two personas).
_SCHEMA_V14 = """
CREATE TABLE IF NOT EXISTS conversations(
  id              TEXT PRIMARY KEY,
  persona         TEXT NOT NULL,
  kind            TEXT NOT NULL,
  title           TEXT NOT NULL DEFAULT '',
  title_source    TEXT NOT NULL DEFAULT '',
  temporary       INTEGER NOT NULL DEFAULT 0,
  archived        INTEGER NOT NULL DEFAULT 0,
  pinned          INTEGER NOT NULL DEFAULT 0,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  last_message_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_conversations_persona ON conversations(persona, kind);
"""

# Web chat round WC3 (docs/WEBCHAT.md "WC3 hub extras"): uploaded
# attachments (metadata; the bytes live under <data>/attachments/<conv>/<id>)
# and full-text search over messages. `message_id` NULL = uploaded but not
# yet sent (swept after 24 h). messages_fts follows the facts_fts pattern
# (rowid = messages.id, triggers keep it in sync, best-effort when SQLite
# has no FTS5).
_SCHEMA_V15 = """
CREATE TABLE IF NOT EXISTS attachments(
  id              TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  name            TEXT NOT NULL,
  kind            TEXT NOT NULL,
  mime            TEXT NOT NULL DEFAULT '',
  size            INTEGER NOT NULL DEFAULT 0,
  message_id      INTEGER,
  created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachments_conv ON attachments(conversation_id);
"""

_SCHEMA_V15_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(content);
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
  DELETE FROM messages_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF content ON messages BEGIN
  UPDATE messages_fts SET content = new.content WHERE rowid = new.id;
END;
"""

MAIN_PREFIX = "main-"


def main_conversation_id(persona_id: str) -> str:
    """The Main conversation id of a persona (docs/WEBCHAT.md decision 1)."""
    return f"{MAIN_PREFIX}{persona_id}"


def _neg_ts(ts: str) -> tuple:
    """Sort key putting NEWER ISO timestamps first (string compare works
    for now_iso values; invert per character)."""
    return tuple(-ord(ch) for ch in str(ts or ""))


def now_iso() -> str:
    """ISO-8601 UTC, second precision, e.g. 2026-11-03T18:00:00Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.fts_enabled = True   # set False by _migrate when SQLite has no FTS5
        self._migrate()

    def close(self):
        with self._lock:
            self.db.close()

    # ── schema migrations ──────────────────────────────────────────────
    def _migrate(self):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            self.db.executescript(_SCHEMA_V1)
            self.db.execute("PRAGMA user_version=1")
            self.db.commit()
        if version < 2:  # voice round: per-persona voice + voice_version
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(personas)")}
            if "voice" not in cols:
                self.db.execute("ALTER TABLE personas ADD COLUMN voice TEXT NOT NULL DEFAULT ''")
            if "voice_version" not in cols:
                self.db.execute("ALTER TABLE personas ADD COLUMN voice_version INTEGER NOT NULL DEFAULT 1")
            # personas written before the voice round get a generic design voice
            rows = self.db.execute("SELECT id, voice FROM personas").fetchall()
            for row in rows:
                if not row["voice"]:
                    self.db.execute("UPDATE personas SET voice=? WHERE id=?",
                                    (json.dumps(default_voice()), row["id"]))
            self.db.execute("PRAGMA user_version=2")
            self.db.commit()
        if version < 3:  # emotion + tools round (docs/ROUNDS.md R1-B)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(personas)")}
            if "emotes" not in cols:
                # ALTER with a DEFAULT fills existing rows with 1: emotes are
                # on by default for personas written before this round.
                self.db.execute("ALTER TABLE personas ADD COLUMN emotes INTEGER NOT NULL DEFAULT 1")
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "emotion" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN emotion TEXT")
            if "tools" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN tools TEXT NOT NULL DEFAULT ''")
            self.db.executescript(_SCHEMA_V3)
            self.db.execute("PRAGMA user_version=3")
            self.db.commit()
        if version < 4:  # embodiment round (docs/BODY.md)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(personas)")}
            if "appearance" not in cols:
                self.db.execute("ALTER TABLE personas ADD COLUMN appearance TEXT NOT NULL DEFAULT ''")
            if "embodied" not in cols:
                # embodied defaults ON: pre-round personas act embodied
                # whenever an embodied client is online.
                self.db.execute("ALTER TABLE personas ADD COLUMN embodied INTEGER NOT NULL DEFAULT 1")
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "actions" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN actions TEXT NOT NULL DEFAULT ''")
            self.db.execute("PRAGMA user_version=4")
            self.db.commit()
        if version < 5:  # spoken-text round: the cleaned TTS text of a reply
            # (hub/speech.py). Display keeps `content`; clients doing their
            # own TTS speak `speech`. Old rows stay '' and get cleaned on read.
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "speech" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN speech TEXT NOT NULL DEFAULT ''")
            self.db.execute("PRAGMA user_version=5")
            self.db.commit()
        if version < 6:  # memory round (docs/WALK_MEMORY.md M)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "memory_writes" not in cols:
                # JSON [{id,text}]: facts this assistant reply saved, for the
                # 🧠 remembered chip
                self.db.execute("ALTER TABLE messages ADD COLUMN memory_writes "
                                "TEXT NOT NULL DEFAULT ''")
            self.db.executescript(_SCHEMA_V6)
        # FTS5 is best-effort: a SQLite without the module keeps the hub on
        # LIKE search (search_facts branches on self.fts_enabled). When the
        # index first appears on a DB that already has facts (e.g. this
        # Python grew FTS5 support), it is backfilled from the table.
        had_fts = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='facts_fts'").fetchone() is not None
        try:
            self.db.executescript(_SCHEMA_V6_FTS)
            self.fts_enabled = True
            if not had_fts:
                self.db.execute("DELETE FROM facts_fts")
                self.db.execute("INSERT INTO facts_fts(rowid, text) "
                                "SELECT id, text FROM facts")
        except sqlite3.OperationalError:
            self.fts_enabled = False
        if version < 7:  # voice-turn round (docs/API.md POST /api/chat `voice`):
            # a user message that came from speech recognition (🎤 on the
            # web page; the prompt line about misheard names)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "voice" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN voice INTEGER NOT NULL DEFAULT 0")
        if version < 8:  # timers round (docs/TIMERS.md H)
            self.db.executescript(_SCHEMA_V8)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "timer_id" not in cols:
                # both messages of a fired timer's turn carry the timer id
                # (⏰ chip on the web page / history)
                self.db.execute("ALTER TABLE messages ADD COLUMN timer_id INTEGER")
        if version < 9:  # touch round (docs/TOUCH.md): per-message structured
            # extras — meta.touch {kind, held_ms, part, mode, silent} on the
            # rows a POST /api/touch wrote (the grey note + her reaction line)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "meta" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
        if version < 10:  # custom animations round (docs/SELF_ANIMATION.md)
            self.db.executescript(_SCHEMA_V10)
        if version < 11:  # read-aloud round (docs/READ_ALOUD.md): bookmarks
            # + uploads; create-if-missing so an existing hub.db is untouched
            self.db.executescript(_SCHEMA_V11)
        if version < 12:  # motion round (docs/SELF_ANIMATION.md M2):
            # kind/source/vrma_file on animations, create-if-missing so an
            # existing hub.db at any older version is upgraded in place.
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(animations)")}
            if "kind" not in cols:
                self.db.execute("ALTER TABLE animations ADD COLUMN "
                                "kind TEXT NOT NULL DEFAULT 'keyframes'")
            if "source" not in cols:
                self.db.execute("ALTER TABLE animations ADD COLUMN "
                                "source TEXT NOT NULL DEFAULT ''")
            if "vrma_file" not in cols:
                self.db.execute("ALTER TABLE animations ADD COLUMN "
                                "vrma_file TEXT NOT NULL DEFAULT ''")
        if version < 13:  # conversation memory round M2
            # (docs/CONVERSATION_MEMORY.md): episodes table + FTS, and
            # embedding/source columns on facts — create-if-missing /
            # create-if-absent ALTERs so the owner's hub.db migrates in place.
            self.db.executescript(_SCHEMA_V13)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(facts)")}
            if "embedding" not in cols:
                self.db.execute("ALTER TABLE facts ADD COLUMN embedding BLOB")
            if "embed_model" not in cols:
                self.db.execute("ALTER TABLE facts ADD COLUMN "
                                "embed_model TEXT NOT NULL DEFAULT ''")
            if "source" not in cols:
                # '' = manual/chat-tool fact; 'episode:<id>:<date>' = reflect
                # output shown as "from conversation on <date>" in the web tab
                self.db.execute("ALTER TABLE facts ADD COLUMN "
                                "source TEXT NOT NULL DEFAULT ''")
        # episodes FTS is best-effort like facts FTS: no module -> keyword
        # recall degrades to LIKE (search_episodes_fts branches on the flag).
        had_ep_fts = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='episodes_fts'").fetchone() is not None
        self.episodes_fts_enabled = False
        try:
            self.db.executescript(_SCHEMA_V13_FTS)
            self.episodes_fts_enabled = True
            if not had_ep_fts:
                # index appeared on a DB that already has episodes (FTS5
                # support grew, or a pre-M2-backfill copy): rebuild from table
                self.db.execute("DELETE FROM episodes_fts")
                self.db.execute("INSERT INTO episodes_fts(rowid, text) "
                                "SELECT id, title || ' ' || summary FROM episodes")
        except sqlite3.OperationalError:
            self.episodes_fts_enabled = False
        # ── v14: conversations (docs/WEBCHAT.md, round WC1) ──────────────
        # In ONE transaction, idempotent: the conversations table, the
        # conversation_id/attachments columns, every persona's Main chat and
        # the backfill of existing rows into it. _ensure_main_conversations
        # also runs on every open (cheap) so a DB touched by an older hub
        # (rows with conversation_id '') heals itself.
        self.db.commit()
        self.db.execute("BEGIN")
        try:
            for stmt in [x.strip() for x in _SCHEMA_V14.split(";") if x.strip()]:
                self.db.execute(stmt)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "conversation_id" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN "
                                "conversation_id TEXT NOT NULL DEFAULT ''")
            if "attachments" not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN "
                                "attachments TEXT NOT NULL DEFAULT '[]'")
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(episodes)")}
            if "conversation_id" not in cols:
                self.db.execute("ALTER TABLE episodes ADD COLUMN "
                                "conversation_id TEXT NOT NULL DEFAULT ''")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv "
                            "ON messages(conversation_id, id)")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_episodes_conv "
                            "ON episodes(conversation_id, id)")
            self._ensure_main_conversations()
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        # ── v15: attachments + messages_fts (docs/WEBCHAT.md, round WC3) ──
        # create-if-missing; the FTS index is backfilled from the table the
        # first time it appears (v14 DBs, or a SQLite that grew FTS5).
        self.db.executescript(_SCHEMA_V15)
        had_msg_fts = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone() is not None
        self.messages_fts_enabled = False
        try:
            self.db.executescript(_SCHEMA_V15_FTS)
            self.messages_fts_enabled = True
            if not had_msg_fts:
                self.db.execute("DELETE FROM messages_fts")
                self.db.execute("INSERT INTO messages_fts(rowid, content) "
                                "SELECT id, content FROM messages")
        except sqlite3.OperationalError:
            self.messages_fts_enabled = False
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.db.commit()

    def _ensure_main_conversations(self):
        """Every persona has its Main conversation (title = persona name);
        rows stored without a conversation (older hub, or written before
        v14) belong to their persona's Main. Caller holds the transaction
        (migration) or the lock."""
        ts = now_iso()
        self.db.execute(
            "INSERT OR IGNORE INTO conversations(id,persona,kind,title,"
            "title_source,created_at,updated_at) "
            f"SELECT '{MAIN_PREFIX}' || id, id, 'main', name, 'owner', "
            "COALESCE(created_at, ?), ? FROM personas", (ts, ts))
        self.db.execute(
            f"UPDATE messages SET conversation_id='{MAIN_PREFIX}' || persona "
            "WHERE conversation_id=''")
        self.db.execute(
            f"UPDATE episodes SET conversation_id='{MAIN_PREFIX}' || persona_id "
            "WHERE conversation_id=''")
        self.db.execute(
            "UPDATE conversations SET last_message_at=(SELECT MAX(created_at) "
            "FROM messages m WHERE m.conversation_id=conversations.id) "
            "WHERE kind='main' AND last_message_at IS NULL")

    # ── state version & active persona ─────────────────────────────────
    def _meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _set_meta(self, key, value):
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def version(self) -> int:
        with self._lock:
            return int(self._meta("version", "0"))

    def bump_version(self) -> int:
        with self._lock:
            v = int(self._meta("version", "0")) + 1
            self._set_meta("version", v)
            self.db.commit()
            return v

    def set_version(self, value: int):
        with self._lock:
            self._set_meta("version", int(value))
            self.db.commit()

    def active(self) -> str:
        with self._lock:
            return self._meta("active", "")

    def set_active(self, persona_id: str) -> bool:
        """Returns True when the active persona actually changed."""
        with self._lock:
            if self._meta("active", "") == persona_id:
                return False
            self._set_meta("active", persona_id)
            self.db.commit()
            return True

    # ── personas ────────────────────────────────────────────────────────
    @staticmethod
    def _persona_dict(row) -> dict:
        try:
            voice = json.loads(row["voice"]) if row["voice"] else default_voice()
        except (ValueError, TypeError):
            voice = default_voice()
        return {
            "id": row["id"],
            "name": row["name"],
            "keywords": json.loads(row["keywords"]),
            "system_prompt": row["system_prompt"],
            "greeting": row["greeting"],
            "tts_voice": row["tts_voice"],
            "emotes": bool(row["emotes"]),
            "appearance": row["appearance"],
            "embodied": bool(row["embodied"]),
            "voice": voice,
            "voice_version": row["voice_version"],
            "avatar_version": row["avatar_version"],
            "has_avatar": bool(row["has_avatar"]),
            "updated_at": row["updated_at"],
        }

    def list_personas(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM personas ORDER BY rowid").fetchall()
        return [self._persona_dict(r) for r in rows]

    def get_persona(self, persona_id: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM personas WHERE id=?", (persona_id,)).fetchone()
        return self._persona_dict(row) if row else None

    def persona_exists(self, persona_id: str) -> bool:
        with self._lock:
            return self.db.execute("SELECT 1 FROM personas WHERE id=?", (persona_id,)).fetchone() is not None

    def add_persona(self, pid: str, name: str, keywords: list[str], system_prompt: str,
                    greeting: str, tts_voice: str, voice: dict | None = None,
                    emotes: bool = True, appearance: str = "",
                    embodied: bool = True) -> dict:
        ts = now_iso()
        if voice is None:
            voice = default_voice()
        with self._lock:
            self.db.execute(
                "INSERT INTO personas(id,name,keywords,system_prompt,greeting,tts_voice,"
                "avatar_version,has_avatar,created_at,updated_at,voice,voice_version,emotes,"
                "appearance,embodied) "
                "VALUES(?,?,?,?,?,?,0,0,?,?,?,?,?,?,?)",
                (pid, name, json.dumps(keywords), system_prompt, greeting, tts_voice,
                 ts, ts, json.dumps(voice), 1, 1 if emotes else 0,
                 str(appearance or "")[:1000], 1 if embodied else 0))
            # docs/WEBCHAT.md: every persona gets its Main conversation
            self.db.execute(
                "INSERT OR IGNORE INTO conversations(id,persona,kind,title,"
                "title_source,created_at,updated_at) VALUES(?,?,'main',?,'owner',?,?)",
                (main_conversation_id(pid), pid, name, ts, ts))
            self.db.commit()
        persona = self.get_persona(pid)
        assert persona is not None
        return persona

    def update_persona(self, pid: str, fields: dict) -> dict | None:
        sets, vals = [], []
        for key in ("name", "system_prompt", "greeting", "tts_voice"):
            if key in fields:
                sets.append(f"{key}=?")
                vals.append(fields[key])
        if "emotes" in fields:
            sets.append("emotes=?")
            vals.append(1 if fields["emotes"] else 0)
        if "appearance" in fields:
            sets.append("appearance=?")
            vals.append(str(fields["appearance"] or "")[:1000])
        if "embodied" in fields:
            sets.append("embodied=?")
            vals.append(1 if fields["embodied"] else 0)
        if "keywords" in fields:
            sets.append("keywords=?")
            vals.append(json.dumps(fields["keywords"]))
        with self._lock:
            if sets:
                sets.append("updated_at=?")
                vals.append(now_iso())
                self.db.execute(f"UPDATE personas SET {','.join(sets)} WHERE id=?", (*vals, pid))
                if "name" in fields:  # a Main chat is titled after its persona
                    self.db.execute("UPDATE conversations SET title=? WHERE id=?",
                                    (fields["name"], main_conversation_id(pid)))
                self.db.commit()
        return self.get_persona(pid)

    def delete_persona(self, pid: str) -> list[int]:
        """Delete a persona, its messages, its private notes and its timers.
        Returns the ids of the persona:<pid> facts that went away (memory
        round, so the server can emit memory_changed for each)."""
        with self._lock:
            scope = f"persona:{pid}"
            ids = [r["id"] for r in self.db.execute(
                "SELECT id FROM facts WHERE scope=?", (scope,)).fetchall()]
            self.db.execute("DELETE FROM facts WHERE scope=?", (scope,))
            self.db.execute("DELETE FROM personas WHERE id=?", (pid,))
            # docs/WEBCHAT.md: the persona's conversations (its Main + web
            # chats currently on this persona) die with it, rows included
            conv_ids = [r["id"] for r in self.db.execute(
                "SELECT id FROM conversations WHERE persona=?", (pid,)).fetchall()]
            for cid in conv_ids:
                self.db.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
                self.db.execute("DELETE FROM attachments WHERE conversation_id=?", (cid,))
            self.db.execute("DELETE FROM conversations WHERE persona=?", (pid,))
            self.db.execute("DELETE FROM messages WHERE persona=?", (pid,))
            self.db.execute("DELETE FROM timers WHERE persona_id=?", (pid,))
            marks = ",".join("?" * len(conv_ids))
            conv_sql = f" OR conversation_id IN ({marks})" if conv_ids else ""
            ep_ids = [r["id"] for r in self.db.execute(
                f"SELECT id FROM episodes WHERE persona_id=?{conv_sql}",
                (pid, *conv_ids)).fetchall()]
            if ep_ids and getattr(self, "episodes_fts_enabled", False):
                for eid in ep_ids:
                    self.db.execute(
                        "DELETE FROM episodes_fts WHERE rowid=?", (eid,))
            self.db.execute(f"DELETE FROM episodes WHERE persona_id=?{conv_sql}",
                            (pid, *conv_ids))
            vrma_rows = self.db.execute(
                "SELECT vrma_file FROM animations WHERE persona_id=? "
                "AND vrma_file<>''", (pid,)).fetchall()
            self.db.execute("DELETE FROM animations WHERE persona_id=?", (pid,))
            self.db.commit()
            self._drop_vrma_files(vrma_rows)
            return ids

    def bump_avatar(self, pid: str) -> dict | None:
        with self._lock:
            self.db.execute("UPDATE personas SET avatar_version=avatar_version+1, "
                            "has_avatar=1, updated_at=? WHERE id=?", (now_iso(), pid))
            self.db.commit()
        return self.get_persona(pid)

    def set_voice(self, pid: str, voice: dict, bump_version: bool = True) -> dict | None:
        """Store the persona's voice object; voice_version +1 on a real change
        (audio caches key on it, so every edit must bump)."""
        with self._lock:
            if bump_version:
                self.db.execute("UPDATE personas SET voice=?, voice_version=voice_version+1, "
                                "updated_at=? WHERE id=?",
                                (json.dumps(voice), now_iso(), pid))
            else:
                self.db.execute("UPDATE personas SET voice=?, updated_at=? WHERE id=?",
                                (json.dumps(voice), now_iso(), pid))
            self.db.commit()
        return self.get_persona(pid)

    # ── messages ────────────────────────────────────────────────────────
    def add_message(self, persona: str, role: str, content: str, source: str,
                    emotion: str | None = None, tools: list | None = None,
                    actions: list | None = None, speech: str = "",
                    memory_writes: list | None = None, voice: bool = False,
                    timer_id: int | None = None, meta: dict | None = None,
                    conversation_id: str | None = None,
                    attachments: list | None = None) -> int:
        """`emotion` only makes sense on assistant messages (docs/ROUNDS.md:
        null for user messages). `tools` is the compact tools_used list
        [{tool, label}] stored on the assistant reply. `actions` is the
        parsed body-action list [{name, at}] (docs/BODY.md). `speech` is the
        cleaned spoken text of the reply (hub/speech.py); '' on user rows.
        `memory_writes` is [{id, text}] — facts this reply saved via the
        remember tool (docs/WALK_MEMORY.md M, the 🧠 chip). `voice` marks a
        user message that came from speech recognition (docs/API.md chat
        `voice` field; the 🎤 chip). `timer_id` marks both messages of a
        fired timer's turn (docs/TIMERS.md H, the ⏰ chip).
        `conversation_id` (docs/WEBCHAT.md) defaults to the persona's Main
        conversation, so every caller that predates web chats keeps writing
        where it always did."""
        cid = conversation_id or main_conversation_id(persona)
        ts = now_iso()
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO messages(persona,role,content,source,created_at,emotion,"
                "tools,actions,speech,memory_writes,voice,timer_id,meta,"
                "conversation_id,attachments) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (persona, role, content, source, ts, emotion,
                 json.dumps(tools) if tools else "",
                 json.dumps(actions) if actions else "",
                 str(speech or ""),
                 json.dumps(memory_writes) if memory_writes else "",
                 1 if voice else 0, timer_id,
                 json.dumps(meta, ensure_ascii=False) if meta else "{}",
                 cid, json.dumps(attachments or [])))
            self.db.execute("UPDATE conversations SET last_message_at=?, "
                            "updated_at=? WHERE id=?", (ts, ts, cid))
            self.db.commit()
            assert cur.lastrowid is not None
            return cur.lastrowid

    def spoken_touch_times(self, persona: str, *, lane: str = "general",
                           since_iso: str | None = None) -> list[str]:
        """created_at (ISO-UTC) of the persona's SPOKEN touch reactions —
        assistant rows from POST /api/touch whose meta.touch is not silent
        and not kind 'action' (docs/TOUCH.md rate-limit window).

        R5 (docs/TOUCH.md "R5 zone cooldown"): `lane` picks which of the
        two cooldown lanes the rows count for — "general" excludes rows
        whose meta.touch.zone_feeling is true, "zone" returns ONLY those
        rows. `since_iso` bounds the scan in SQL (created_at >= since_iso);
        None means no bound (still correct, just a full scan). Newest
        first; the caller passes since = now - max(window, lane cooldown)."""
        sql = ("SELECT created_at, meta FROM messages WHERE persona=? "
               "AND role='assistant' AND source='touch'")
        args = [persona]
        if since_iso:
            sql += " AND created_at >= ?"
            args.append(since_iso)
        sql += " ORDER BY id DESC"
        with self._lock:
            rows = self.db.execute(sql, args).fetchall()
        out = []
        for r in rows:
            try:
                meta = json.loads(r["meta"] or "{}")
            except ValueError:
                continue
            t = meta.get("touch") if isinstance(meta, dict) else None
            if not (isinstance(t, dict) and not t.get("silent")
                    and t.get("kind") != "action"):
                continue
            if bool(t.get("zone_feeling")) != (lane == "zone"):
                continue
            out.append(r["created_at"])
        return out

    def get_message(self, message_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        return self._message_dict(row) if row else None

    # Every persona-keyed reader below reads the persona's MAIN conversation
    # unless a `conversation_id` is given (docs/WEBCHAT.md "Turn threading":
    # callers without a conversation resolve to main-<pid>). GET /api/history
    # therefore shows exactly what the desktop/Show talked about, never a
    # web chat that happens to use the same persona.
    def recent_messages(self, persona: str, limit: int,
                        conversation_id: str | None = None) -> list[dict]:
        """The LAST `limit` messages of a conversation (default: the
        persona's Main), oldest -> newest."""
        cid = conversation_id or main_conversation_id(persona)
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
                (cid, limit)).fetchall()
        return [self._message_dict(r) for r in reversed(rows)]

    def messages_after(self, persona: str, after: int, limit: int,
                       conversation_id: str | None = None) -> list[dict]:
        """after=0 -> the last `limit` messages; otherwise ids > after. Oldest -> newest."""
        if after <= 0:
            return self.recent_messages(persona, limit, conversation_id)
        cid = conversation_id or main_conversation_id(persona)
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND id>? ORDER BY id LIMIT ?",
                (cid, after, limit)).fetchall()
        return [self._message_dict(r) for r in rows]

    def conversation_messages_from(self, conversation_id: str, after: int,
                                   limit: int) -> list[dict]:
        """ids > after (after=0: from the start), oldest -> newest — the
        memory worker's full scan of one conversation."""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND id>? "
                "ORDER BY id LIMIT ?", (conversation_id, after, limit)).fetchall()
        return [self._message_dict(r) for r in rows]

    @staticmethod
    def _message_dict(row) -> dict:
        tools = []
        if row["tools"]:
            try:
                tools = json.loads(row["tools"])
            except ValueError:
                tools = []
        actions = []
        if row["actions"]:
            try:
                actions = json.loads(row["actions"])
            except ValueError:
                actions = []
        speech = row["speech"] if "speech" in row.keys() else ""
        mem_writes = []
        raw_mw = row["memory_writes"] if "memory_writes" in row.keys() else ""
        if raw_mw:
            try:
                mem_writes = json.loads(raw_mw)
            except ValueError:
                mem_writes = []
        meta = {}
        raw_meta = row["meta"] if "meta" in row.keys() else ""
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
                meta = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                meta = {}
        return {"id": row["id"], "persona": row["persona"], "role": row["role"],
                "content": row["content"], "source": row["source"],
                "emotion": row["emotion"], "tools_used": tools,
                "actions": actions, "speech": speech,
                "memory_writes": mem_writes, "meta": meta,
                "voice": bool(row["voice"]) if "voice" in row.keys() else False,
                "timer_id": (row["timer_id"] if "timer_id" in row.keys() else None),
                "conversation_id": (row["conversation_id"]
                                    if "conversation_id" in row.keys() else ""),
                "attachments": Store._json_list(
                    row["attachments"] if "attachments" in row.keys() else "[]"),
                "created_at": row["created_at"]}

    @staticmethod
    def _json_list(raw) -> list:
        try:
            val = json.loads(raw or "[]")
        except ValueError:
            return []
        return val if isinstance(val, list) else []

    def messages_before(self, persona: str, before: int, limit: int,
                        conversation_id: str | None = None) -> list[dict]:
        """The LAST `limit` messages with id < `before`, oldest -> newest
        (the web page's 'load older' paging on top of GET /api/history)."""
        cid = conversation_id or main_conversation_id(persona)
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND id<? "
                "ORDER BY id DESC LIMIT ?", (cid, before, limit)).fetchall()
        return [self._message_dict(r) for r in reversed(rows)]

    def delete_messages(self, ids: list[int]) -> list[int]:
        """Delete messages by id, any persona. Returns the ids actually gone
        (the caller removes cached audio and reports the rest as skipped)."""
        deleted = []
        with self._lock:
            for mid in ids:
                cur = self.db.execute("DELETE FROM messages WHERE id=?", (mid,))
                if cur.rowcount:
                    deleted.append(mid)
            self.db.commit()
        return deleted

    def clear_messages(self, persona: str) -> int:
        """Clear the persona's MAIN chat (DELETE /api/history?persona=;
        docs/WEBCHAT.md: Main chats are cleared, never deleted)."""
        with self._lock:
            cur = self.db.execute("DELETE FROM messages WHERE conversation_id=?",
                                  (main_conversation_id(persona),))
            self.db.commit()
            return cur.rowcount

    def message_ids(self, persona: str, conversation_id: str | None = None) -> list[int]:
        """Every stored message id of a conversation (default: the persona's
        Main) — so its cached audio can be removed before the rows go."""
        cid = conversation_id or main_conversation_id(persona)
        with self._lock:
            rows = self.db.execute("SELECT id FROM messages WHERE conversation_id=?",
                                   (cid,)).fetchall()
        return [r["id"] for r in rows]

    def persona_message_ids(self, persona: str) -> list[int]:
        """Every message row delete_persona() will remove: the persona's own
        rows anywhere plus every row of a conversation currently on it."""
        with self._lock:
            rows = self.db.execute(
                "SELECT id FROM messages WHERE persona=? OR conversation_id IN "
                "(SELECT id FROM conversations WHERE persona=?)",
                (persona, persona)).fetchall()
        return [r["id"] for r in rows]

    def last_message_id(self) -> int:
        with self._lock:
            row = self.db.execute("SELECT MAX(id) AS m FROM messages").fetchone()
        return row["m"] or 0

    # ── conversations (docs/WEBCHAT.md, round WC1) ─────────────────────
    _CONV_FIELDS = ("persona", "title", "title_source", "temporary",
                    "archived", "pinned")

    def _conversation_dict(self, row) -> dict:
        """API conversation object: the row + message_count + preview (first
        120 chars of the newest message). Caller holds the lock."""
        n = self.db.execute("SELECT COUNT(*) AS n FROM messages WHERE "
                            "conversation_id=?", (row["id"],)).fetchone()["n"]
        last = self.db.execute(
            "SELECT content FROM messages WHERE conversation_id=? "
            "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
        return {"id": row["id"], "persona": row["persona"], "kind": row["kind"],
                "title": row["title"], "title_source": row["title_source"],
                "temporary": bool(row["temporary"]),
                "archived": bool(row["archived"]), "pinned": bool(row["pinned"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "last_message_at": row["last_message_at"],
                "message_count": n,
                "preview": (str(last["content"])[:120] if last else "")}

    def create_conversation(self, cid: str, persona: str, kind: str = "chat",
                            title: str = "", title_source: str = "",
                            temporary: bool = False) -> dict:
        ts = now_iso()
        with self._lock:
            self.db.execute(
                "INSERT INTO conversations(id,persona,kind,title,title_source,"
                "temporary,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (cid, persona, kind, title, title_source, 1 if temporary else 0,
                 ts, ts))
            self.db.commit()
        out = self.get_conversation(cid)
        assert out is not None
        return out

    def ensure_main_conversation(self, persona_id: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT name, created_at FROM personas WHERE id=?",
                                  (persona_id,)).fetchone()
            if row is None:
                return None
            ts = now_iso()
            self.db.execute(
                "INSERT OR IGNORE INTO conversations(id,persona,kind,title,"
                "title_source,created_at,updated_at) VALUES(?,?,'main',?,'owner',?,?)",
                (main_conversation_id(persona_id), persona_id, row["name"],
                 row["created_at"] or ts, ts))
            self.db.commit()
        return self.get_conversation(main_conversation_id(persona_id))

    def get_conversation(self, cid: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM conversations WHERE id=?",
                                  (cid,)).fetchone()
            return self._conversation_dict(row) if row else None

    def conversation_meta(self) -> dict:
        """{id: {kind, title, temporary, persona}} for every conversation —
        the cheap lookup recall labels episodes with."""
        with self._lock:
            rows = self.db.execute("SELECT id, kind, title, temporary, persona "
                                   "FROM conversations").fetchall()
        return {r["id"]: {"kind": r["kind"], "title": r["title"],
                          "temporary": bool(r["temporary"]),
                          "persona": r["persona"]} for r in rows}

    def list_conversations(self, archived: bool = False, limit: int = 50,
                           before: str = "") -> list[dict]:
        """Pinned first, then newest activity (last_message_at, else
        created_at) first. Main chats are always included on the first page
        (no `before`), whatever their age or archived flag; `before` pages
        the rest by that activity timestamp."""
        act = "COALESCE(last_message_at, created_at)"
        where = ["kind<>'main'", "archived=?"]
        params: list = [1 if archived else 0]
        if before:
            where.append(f"{act}<?")
            params.append(before)
        with self._lock:
            rows = self.db.execute(
                f"SELECT * FROM conversations WHERE {' AND '.join(where)} "
                f"ORDER BY pinned DESC, {act} DESC, id DESC LIMIT ?",
                params + [limit]).fetchall()
            mains = [] if before else self.db.execute(
                f"SELECT * FROM conversations WHERE kind='main' "
                f"ORDER BY pinned DESC, {act} DESC, id").fetchall()
            out = [self._conversation_dict(r) for r in list(mains) + list(rows)]
        # one ordering over both: pinned first, then newest activity
        out.sort(key=lambda c: (not c["pinned"],
                                _neg_ts(c["last_message_at"] or c["created_at"])))
        return out

    def update_conversation(self, cid: str, **fields) -> dict | None:
        cols = {k: v for k, v in fields.items() if k in self._CONV_FIELDS}
        for k in ("temporary", "archived", "pinned"):
            if k in cols:
                cols[k] = 1 if cols[k] else 0
        with self._lock:
            if not self.db.execute("SELECT 1 FROM conversations WHERE id=?",
                                   (cid,)).fetchone():
                return None
            if cols:
                sets = ", ".join(f"{k}=?" for k in cols)
                self.db.execute(f"UPDATE conversations SET {sets}, updated_at=? "
                                "WHERE id=?", [*cols.values(), now_iso(), cid])
                self.db.commit()
        return self.get_conversation(cid)

    def delete_conversation(self, cid: str) -> tuple[list[int], list[int]] | None:
        """Delete a conversation with its messages and its episodes (FTS
        rows too). Facts already extracted stay (docs/WEBCHAT.md). Returns
        (message_ids, episode_ids) gone, None when unknown."""
        with self._lock:
            if not self.db.execute("SELECT 1 FROM conversations WHERE id=?",
                                   (cid,)).fetchone():
                return None
            mids = [r["id"] for r in self.db.execute(
                "SELECT id FROM messages WHERE conversation_id=?", (cid,)).fetchall()]
            eids = [r["id"] for r in self.db.execute(
                "SELECT id FROM episodes WHERE conversation_id=?", (cid,)).fetchall()]
            if eids and getattr(self, "episodes_fts_enabled", False):
                for eid in eids:  # the trigger does this too; belt and braces
                    self.db.execute("DELETE FROM episodes_fts WHERE rowid=?", (eid,))
            self.db.execute("DELETE FROM episodes WHERE conversation_id=?", (cid,))
            self.db.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
            self.db.execute("DELETE FROM attachments WHERE conversation_id=?", (cid,))
            self.db.execute("DELETE FROM conversations WHERE id=?", (cid,))
            self.db.commit()
        return mids, eids

    # ── attachments + search + titles (docs/WEBCHAT.md, round WC3) ──────
    @staticmethod
    def _attachment_dict(row) -> dict:
        return {"id": row["id"], "conversation_id": row["conversation_id"],
                "name": row["name"], "kind": row["kind"], "mime": row["mime"],
                "size": row["size"], "message_id": row["message_id"],
                "created_at": row["created_at"]}

    def add_attachment(self, att_id: str, conversation_id: str, name: str,
                       kind: str, mime: str, size: int) -> dict:
        with self._lock:
            self.db.execute(
                "INSERT INTO attachments(id,conversation_id,name,kind,mime,size,"
                "message_id,created_at) VALUES(?,?,?,?,?,?,NULL,?)",
                (att_id, conversation_id, name, kind, mime, int(size), now_iso()))
            self.db.commit()
        out = self.get_attachment(conversation_id, att_id)
        assert out is not None
        return out

    def get_attachment(self, conversation_id: str, att_id: str) -> dict | None:
        """The attachment `att_id` OF `conversation_id` (another chat's id
        is unknown here)."""
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM attachments WHERE id=? AND conversation_id=?",
                (att_id, conversation_id)).fetchone()
        return self._attachment_dict(row) if row else None

    def claim_attachments(self, ids: list[str], message_id: int) -> None:
        with self._lock:
            for aid in ids:
                self.db.execute("UPDATE attachments SET message_id=? WHERE id=?",
                                (message_id, aid))
            self.db.commit()

    def stale_attachments(self, older_than_iso: str) -> list[dict]:
        """Uploads never sent (message_id NULL) or whose message is gone,
        created before `older_than_iso` — the 24 h sweep's work list."""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM attachments a WHERE a.created_at < ? AND ("
                "a.message_id IS NULL OR NOT EXISTS (SELECT 1 FROM messages m "
                "WHERE m.id = a.message_id))", (older_than_iso,)).fetchall()
        return [self._attachment_dict(r) for r in rows]

    def delete_attachment_rows(self, ids: list[str]) -> None:
        with self._lock:
            for aid in ids:
                self.db.execute("DELETE FROM attachments WHERE id=?", (aid,))
            self.db.commit()

    def search_conversations(self, q: str, fts_expr: str, like_pat: str,
                             limit: int = 20) -> list[dict]:
        """docs/WEBCHAT.md "Search": title matches first (message_id None),
        then message hits over messages_fts with an FTS5 snippet ([…]
        marks the hit). `fts_expr` is hub.conversations.fts_query(q) and
        `like_pat` its LIKE-escaped form; a SQLite without FTS5 (or an
        expression it still refuses) falls back to LIKE."""
        out: list[dict] = []
        with self._lock:
            for r in self.db.execute(
                    "SELECT id, title, created_at, last_message_at FROM conversations "
                    "WHERE title LIKE ? ESCAPE '\\' ORDER BY "
                    "COALESCE(last_message_at, created_at) DESC LIMIT ?",
                    (f"%{like_pat}%", limit)).fetchall():
                out.append({"conversation_id": r["id"], "title": r["title"],
                            "message_id": None, "role": None, "snippet": "",
                            "created_at": r["last_message_at"] or r["created_at"]})
            left = max(0, limit - len(out))
            rows = []
            if left and fts_expr and getattr(self, "messages_fts_enabled", False):
                try:
                    rows = self.db.execute(
                        "SELECT m.id, m.conversation_id, m.role, m.created_at, "
                        "c.title AS title, snippet(messages_fts, 0, '[', ']', '…', 12) "
                        "AS snip FROM messages_fts JOIN messages m ON m.id = "
                        "messages_fts.rowid JOIN conversations c ON c.id = "
                        "m.conversation_id WHERE messages_fts MATCH ? "
                        "ORDER BY bm25(messages_fts), m.id DESC LIMIT ?",
                        (fts_expr, left)).fetchall()
                except sqlite3.OperationalError:
                    rows = None
            if left and (rows is None or (not rows and not getattr(
                    self, "messages_fts_enabled", False))):
                rows = [dict(r, snip=str(r["content"])[:160]) for r in self.db.execute(
                    "SELECT m.id, m.conversation_id, m.role, m.created_at, m.content, "
                    "c.title AS title FROM messages m JOIN conversations c ON "
                    "c.id = m.conversation_id WHERE m.content LIKE ? ESCAPE '\\' "
                    "ORDER BY m.id DESC LIMIT ?", (f"%{like_pat}%", left)).fetchall()]
            for r in rows or []:
                out.append({"conversation_id": r["conversation_id"],
                            "title": r["title"], "message_id": r["id"],
                            "role": r["role"], "snippet": r["snip"],
                            "created_at": r["created_at"]})
        return out

    def conversations_needing_title(self, limit: int = 5) -> list[dict]:
        """Non-temporary web chats whose title the owner never set and no
        auto title replaced yet, that have at least one assistant reply —
        the memory worker's auto-title queue (oldest first)."""
        with self._lock:
            rows = self.db.execute(
                "SELECT c.id, c.persona FROM conversations c WHERE c.kind='chat' "
                "AND c.title_source='' AND c.temporary=0 AND EXISTS (SELECT 1 "
                "FROM messages m WHERE m.conversation_id=c.id AND "
                "m.role='assistant') ORDER BY c.created_at, c.id LIMIT ?",
                (limit,)).fetchall()
        return [{"id": r["id"], "persona": r["persona"]} for r in rows]

    def set_auto_title(self, cid: str, title: str) -> bool:
        """Set an auto title ONLY while title_source is still '' — an owner
        rename that landed meanwhile always wins. True when written."""
        with self._lock:
            cur = self.db.execute(
                "UPDATE conversations SET title=?, title_source='auto', "
                "updated_at=? WHERE id=? AND title_source='' AND temporary=0",
                (title, now_iso(), cid))
            self.db.commit()
            return cur.rowcount > 0

    def memory_conversations(self) -> list[dict]:
        """[{id, persona}] of every NON-temporary conversation that has
        messages — what the memory worker segments (docs/WEBCHAT.md:
        temporary chats are skipped entirely). Rows whose conversation row
        is missing (legacy orphans) are segmented under their own id."""
        with self._lock:
            rows = self.db.execute(
                "SELECT DISTINCT m.conversation_id AS id FROM messages m "
                "LEFT JOIN conversations c ON c.id = m.conversation_id "
                "WHERE COALESCE(c.temporary, 0)=0 ORDER BY m.conversation_id"
            ).fetchall()
        return [{"id": r["id"]} for r in rows]

    def conversation_ids_temporary(self) -> set[str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id FROM conversations WHERE temporary=1").fetchall()
        return {r["id"] for r in rows}

    # ── one-shot timers (docs/TIMERS.md H) ──────────────────────────────
    @staticmethod
    def _timer_dict(row) -> dict:
        def _json(raw, fallback):
            try:
                return json.loads(raw) if raw else fallback
            except ValueError:
                return fallback
        return {"id": row["id"], "persona_id": row["persona_id"],
                "label": row["label"], "prompt": row["prompt"],
                "due_at": row["due_at"],
                "cancel_on": _json(row["cancel_on"], []),
                "captured": _json(row["captured"], {}),
                "status": row["status"], "created_at": row["created_at"],
                "fired_at": row["fired_at"],
                "result_message_id": row["result_message_id"],
                "error": row["error"], "retry_count": row["retry_count"]}

    def add_timer(self, persona_id: str, label: str, prompt: str,
                  due_at: str, cancel_on: list, captured: dict) -> dict | None:
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO timers(persona_id,label,prompt,due_at,cancel_on,"
                "captured,status,created_at) VALUES(?,?,?,?,?,?,'pending',?)",
                (persona_id, label, prompt, due_at, json.dumps(cancel_on or []),
                 json.dumps(captured or {}), now_iso()))
            self.db.commit()
            tid = cur.lastrowid
        return self.get_timer(tid) if tid is not None else None

    def get_timer(self, timer_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM timers WHERE id=?",
                                  (timer_id,)).fetchone()
        return self._timer_dict(row) if row else None

    def list_timers(self, persona_id: str | None = None,
                    limit: int = 200) -> list[dict]:
        """Open (pending/firing) rows first, soonest due first; the closed
        ones after, newest first (the web Timers list shows the whole story)."""
        where, args = ("WHERE persona_id=?", [persona_id]) if persona_id else ("", [])
        with self._lock:
            rows = self.db.execute(
                f"SELECT * FROM timers {where} ORDER BY "
                "(status IN ('pending','firing')) DESC, "
                "CASE WHEN status IN ('pending','firing') THEN due_at ELSE '' END ASC, "
                "CASE WHEN status IN ('pending','firing') THEN 0 ELSE id END DESC "
                "LIMIT ?", args + [limit]).fetchall()
        return [self._timer_dict(r) for r in rows]

    def open_timer_count(self, persona_id: str | None = None) -> int:
        """pending + firing (the ones a fire/retry could still consume)."""
        with self._lock:
            if persona_id:
                row = self.db.execute(
                    "SELECT COUNT(*) AS n FROM timers WHERE persona_id=? "
                    "AND status IN ('pending','firing')", (persona_id,)).fetchone()
            else:
                row = self.db.execute(
                    "SELECT COUNT(*) AS n FROM timers "
                    "WHERE status IN ('pending','firing')").fetchone()
        return row["n"]

    def claim_due_timers(self, now_iso_str: str, limit: int = 10) -> list[dict]:
        """Atomically move up to `limit` due pending rows to 'firing' and
        return them. due_at and now_iso_str share the now_iso format, so the
        string comparison is the time comparison."""
        with self._lock:
            ids = [r["id"] for r in self.db.execute(
                "SELECT id FROM timers WHERE status='pending' AND due_at<=? "
                "ORDER BY due_at LIMIT ?", (now_iso_str, limit)).fetchall()]
            if not ids:
                return []
            marks = ",".join("?" * len(ids))
            self.db.execute(
                f"UPDATE timers SET status='firing' WHERE id IN ({marks}) "
                "AND status='pending'", ids)
            self.db.commit()
            rows = self.db.execute(
                f"SELECT * FROM timers WHERE id IN ({marks}) AND status='firing'",
                ids).fetchall()
        return [self._timer_dict(r) for r in rows]

    def reset_firing_timers(self) -> list[dict]:
        """Startup recovery: rows a dead scheduler claimed but never fired
        go back to pending (they fire late — late beats never)."""
        with self._lock:
            ids = [r["id"] for r in self.db.execute(
                "SELECT id FROM timers WHERE status='firing'").fetchall()]
            if ids:
                marks = ",".join("?" * len(ids))
                self.db.execute(
                    f"UPDATE timers SET status='pending' WHERE id IN ({marks})", ids)
                self.db.commit()
        return [t for t in (self.get_timer(i) for i in ids) if t]

    def finish_timer(self, timer_id: int, status: str,
                     result_message_id: int | None = None,
                     error: str = "") -> dict | None:
        """Mark the terminal states: fired / failed."""
        with self._lock:
            self.db.execute(
                "UPDATE timers SET status=?, fired_at=?, result_message_id=?, error=? "
                "WHERE id=?",
                (status, now_iso(), result_message_id, error[:400], timer_id))
            self.db.commit()
        return self.get_timer(timer_id)

    def retry_timer(self, timer_id: int, due_at: str, error: str) -> dict | None:
        """The one allowed retry: back to pending, due again in due_at."""
        with self._lock:
            self.db.execute(
                "UPDATE timers SET status='pending', due_at=?, retry_count=retry_count+1, "
                "error=? WHERE id=?", (due_at, error[:400], timer_id))
            self.db.commit()
        return self.get_timer(timer_id)

    def find_open_timers(self, persona_id: str,
                         event: str | None = None) -> list[dict]:
        """pending/firing rows of a persona, optionally those listening for
        a cancel_on event (cancel_on is a small JSON array — filtered in
        Python, not SQL)."""
        rows = [t for t in self.list_timers(persona_id=persona_id, limit=1000)
                if t["status"] in ("pending", "firing")]
        if event is not None:
            rows = [t for t in rows if event in t["cancel_on"]]
        return rows

    def cancel_timer_rows(self, timer_ids: list[int]) -> list[dict]:
        """Cancel the given ids while still cancellable (pending/firing);
        returns the rows that actually became 'cancelled'."""
        out = []
        with self._lock:
            for tid in timer_ids:
                cur = self.db.execute(
                    "UPDATE timers SET status='cancelled', fired_at=? "
                    "WHERE id=? AND status IN ('pending','firing')",
                    (now_iso(), tid))
                if cur.rowcount:
                    row = self.db.execute("SELECT * FROM timers WHERE id=?",
                                          (tid,)).fetchone()
                    if row:
                        out.append(self._timer_dict(row))
            self.db.commit()
        return out

    # ── custom animations (docs/SELF_ANIMATION.md) ───────────────────────
    # kinds: 'keyframes' rows are scoped to one avatar model (model_sha256
    # = the persona VRM sha); 'vrma' rows are model-independent (their
    # model_sha256 is ANIM_MODEL_ANY and every model-scoped lookup/listing
    # matches them — a VRMA clip retargets to any rig). The .vrma bytes
    # live in data_dir/animations/, never in the DB row.

    @property
    def animations_dir(self) -> Path:
        return self.path.parent / "animations"

    def _vrma_path(self, rel_name: str) -> Path:
        return self.animations_dir / rel_name

    @staticmethod
    def _animation_dict(row) -> dict:
        try:
            kfs = json.loads(row["keyframes_json"])
        except ValueError:
            kfs = []
        keys = row.keys()
        kind = row["kind"] if "kind" in keys else KIND_KEYFRAMES
        model = row["model_sha256"]
        if kind == KIND_VRMA:
            model = None      # contract: a vrma row has no model hash
        out = {"id": row["id"], "persona_id": row["persona_id"],
               "model_sha256": model, "name": row["name"],
               "description": row["description"],
               "duration_s": row["duration_s"], "loop": bool(row["loop"]),
               "ease": row["ease"], "keyframes": kfs, "status": row["status"],
               "created_at": row["created_at"], "updated_at": row["updated_at"]}
        out["kind"] = kind
        out["source"] = (row["source"] if "source" in keys else "")
        return out

    def _animation_match_sql(self, model_sha256: str) -> tuple[str, list]:
        """WHERE fragment selecting one model's rows: exact-model keyframe
        rows PLUS every model-independent vrma row (docs/SELF_ANIMATION.md
        M2: generated clips list on every model of the persona)."""
        return ("(model_sha256=? OR kind=?)", [model_sha256, KIND_VRMA])

    def _name_conflict(self, persona_id: str, name: str, model_sha256: str,
                       kind: str, exclude_id: int | None = None) -> bool:
        """Names are unique per persona ACROSS kinds (docs/SELF_ANIMATION.md
        M2): a vrma row shows on every model, so it blocks the same name as
        a keyframe row on any model, and vice versa. Keyframe-vs-keyframe
        stays per-model (that is how adapt copies work)."""
        where, args = ["persona_id=?", "name=?"], [persona_id, name]
        args = [str(a) for a in args]
        if kind == KIND_VRMA:
            pass                                   # blocks every model/kind
        else:
            where.append("(kind=? OR model_sha256=?)")
            args += [KIND_VRMA, model_sha256]
        sql = f"SELECT id FROM animations WHERE {' AND '.join(where)}"
        if exclude_id is not None:
            sql += " AND id<>?"
            args.append(str(exclude_id))
        with self._lock:
            return self.db.execute(sql, args).fetchone() is not None

    def add_animation(self, persona_id: str, model_sha256: str, doc: dict,
                      status: str = "draft", *, kind: str = KIND_KEYFRAMES,
                      source: str = "",
                      vrma_bytes: bytes | None = None) -> dict | None:
        """Store one validated animation. kind='keyframes': `doc` is an
        animations.validate_animation output, scoped to `model_sha256`.
        kind='vrma': model-independent (ANIM_MODEL_ANY), `vrma_bytes` are
        written to data/animations/ and only the relative filename is kept
        in the row. None when the (persona, model, name) row or a
        cross-kind name conflict already exists, or the disk write fails
        (then no row is kept)."""
        if kind == KIND_VRMA:
            model_sha256 = ANIM_MODEL_ANY
        if self._name_conflict(persona_id, doc["name"], model_sha256, kind):
            return None          # unique per persona across both kinds
        ts = now_iso()
        rel_file = ""
        try:
            with self._lock:
                cur = self.db.execute(
                    "INSERT INTO animations(persona_id,model_sha256,name,"
                    "description,duration_s,loop,ease,keyframes_json,status,"
                    "created_at,updated_at,kind,source,vrma_file) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (persona_id, model_sha256, doc["name"],
                     str(doc.get("description") or ""),
                     float(doc["duration_s"]), 1 if doc.get("loop") else 0,
                     doc.get("ease", "smooth"),
                     json.dumps(doc.get("keyframes") or []), status, ts, ts,
                     kind, source, ""))
                self.db.commit()
                aid = cur.lastrowid
        except sqlite3.IntegrityError:
            return None
        if aid is None:
            return None
        if vrma_bytes is not None:
            # blob on disk (never in the DB row); keyed by row id (unique
            # table-wide, so renames/personas never collide) — a failed
            # write removes the row again.
            rel_file = f"{aid}.vrma"
            try:
                self.animations_dir.mkdir(parents=True, exist_ok=True)
                self._vrma_path(rel_file).write_bytes(vrma_bytes)
            except OSError:
                with self._lock:
                    self.db.execute("DELETE FROM animations WHERE id=?",
                                    (aid,))
                    self.db.commit()
                return None
            with self._lock:
                self.db.execute(
                    "UPDATE animations SET vrma_file=? WHERE id=?",
                    (rel_file, aid))
                self.db.commit()
        with self._lock:
            row = self.db.execute("SELECT * FROM animations WHERE id=?",
                                  (aid,)).fetchone()
        return self._animation_dict(row) if row else None

    def get_animation(self, persona_id: str, name: str,
                      model_sha256: str) -> dict | None:
        cond, args = self._animation_match_sql(model_sha256)
        with self._lock:
            row = self.db.execute(
                f"SELECT * FROM animations WHERE persona_id=? AND name=? "
                f"AND {cond}", [persona_id, name] + args).fetchone()
        return self._animation_dict(row) if row else None

    def get_animation_vrma(self, persona_id: str, name: str,
                           model_sha256: str) -> bytes | None:
        """The stored .vrma bytes of one vrma row (None for keyframe rows
        or a missing/corrupt file)."""
        cond, args = self._animation_match_sql(model_sha256)
        with self._lock:
            row = self.db.execute(
                f"SELECT * FROM animations WHERE persona_id=? AND name=? "
                f"AND {cond}", [persona_id, name] + args).fetchone()
        if row is None or not row["vrma_file"]:
            return None
        try:
            return self._vrma_path(row["vrma_file"]).read_bytes()
        except OSError:
            return None

    def list_animations(self, persona_id: str, model_sha256: str | None = None,
                        status: str | None = None) -> list[dict]:
        """Kept first, then drafts, newest first inside each group.
        model_sha256=None lists across every model of the persona; a model
        filter ALSO includes the model-independent vrma rows."""
        where, args = ["persona_id=?"], [persona_id]
        if model_sha256 is not None:
            cond, cond_args = self._animation_match_sql(model_sha256)
            where.append(cond)
            args += cond_args
        if status:
            where.append("status=?")
            args.append(status)
        with self._lock:
            rows = self.db.execute(
                f"SELECT * FROM animations WHERE {' AND '.join(where)} "
                "ORDER BY status DESC, id DESC", args).fetchall()
        return [self._animation_dict(r) for r in rows]

    def animation_models(self, persona_id: str) -> list[str]:
        """Every model sha this persona has keyframe animations on
        (creation order; the vrma sentinel is not a model)."""
        with self._lock:
            rows = self.db.execute(
                "SELECT model_sha256 FROM animations WHERE persona_id=? "
                "AND model_sha256<>? GROUP BY model_sha256 ORDER BY MIN(id)",
                (persona_id, ANIM_MODEL_ANY)).fetchall()
        return [r["model_sha256"] for r in rows]

    def iter_animations(self) -> list[dict]:
        """Every stored animation across ALL personas/models (creation
        order) — the hub-start hold-semantics migration iterates this
        (docs/SELF_ANIMATION.md); callers must not mutate the rows."""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM animations ORDER BY id").fetchall()
        return [self._animation_dict(r) for r in rows]

    def set_animation_keyframes(self, animation_id: int,
                                keyframes: list[dict]) -> bool:
        """Overwrite one animation's keyframes (id-targeted, for the
        migration; normal path is add/update via validate). True if a row
        was written."""
        with self._lock:
            cur = self.db.execute(
                "UPDATE animations SET keyframes_json=?, updated_at=? "
                "WHERE id=?",
                (json.dumps(keyframes), now_iso(), animation_id))
            self.db.commit()
        return cur.rowcount > 0

    def update_animation(self, persona_id: str, name: str, model_sha256: str,
                         *, new_name: str | None = None,
                         description: str | None = None,
                         status: str | None = None) -> tuple[dict | None, str]:
        """Patch name/description/status (works for both kinds — a vrma row
        is addressed through the same model argument). Returns (row, '') on
        success, (None, 'missing') when the row is gone, (None, 'conflict')
        when the new name already exists on the same persona+model OR on
        the other kind anywhere in the persona."""
        sets, vals = ["updated_at=?"], [now_iso()]
        if new_name is not None:
            sets.append("name=?")
            vals.append(new_name)
        if description is not None:
            sets.append("description=?")
            vals.append(description)
        if status is not None:
            sets.append("status=?")
            vals.append(status)
        cond, cond_args = self._animation_match_sql(model_sha256)
        with self._lock:
            row = self.db.execute(
                f"SELECT * FROM animations WHERE persona_id=? AND name=? "
                f"AND {cond}", [persona_id, name] + cond_args).fetchone()
            if row is None:
                return None, "missing"
            kind = row["kind"] if "kind" in row.keys() else KIND_KEYFRAMES
            row_id, row_model = row["id"], row["model_sha256"]
        # _name_conflict takes the lock itself: check it OUTSIDE this block
        if (new_name is not None
                and self._name_conflict(persona_id, new_name, row_model,
                                        kind, exclude_id=row_id)):
            return None, "conflict"
        with self._lock:
            try:
                self.db.execute(
                    f"UPDATE animations SET {','.join(sets)} WHERE id=?",
                    (*vals, row_id))
            except sqlite3.IntegrityError:
                return None, "conflict"
            self.db.commit()
            row = self.db.execute("SELECT * FROM animations WHERE id=?",
                                  (row_id,)).fetchone()
        return self._animation_dict(row), ""

    def delete_animation(self, persona_id: str, name: str,
                         model_sha256: str) -> dict | None:
        """Delete by persona+name on this model (or a model-independent
        vrma row); returns the removed row or None. Drops the .vrma file."""
        cond, cond_args = self._animation_match_sql(model_sha256)
        with self._lock:
            row = self.db.execute(
                f"SELECT * FROM animations WHERE persona_id=? AND name=? "
                f"AND {cond}", [persona_id, name] + cond_args).fetchone()
            if row is None:
                return None
            self.db.execute("DELETE FROM animations WHERE id=?", (row["id"],))
            self.db.commit()
        self._drop_vrma_files([row])
        return self._animation_dict(row)

    def _drop_vrma_files(self, rows) -> None:
        """Best-effort removal of the .vrma blobs of these DB rows."""
        for row in rows:
            keys = row.keys()
            rel = row["vrma_file"] if "vrma_file" in keys else ""
            if rel:
                try:
                    self._vrma_path(rel).unlink(missing_ok=True)
                except OSError:
                    pass

    # ── long-term memory facts (docs/WALK_MEMORY.md M) ─────────────────
    # scope: "user" (shared across personas) or "persona:<id>" (private note)
    def _fact_dict(self, row) -> dict:
        keys = row.keys()
        return {"id": row["id"], "text": row["text"], "scope": row["scope"],
                "pinned": bool(row["pinned"]),
                "source_message_id": row["source_message_id"],
                "source": (row["source"] if "source" in keys else ""),
                "embed_model": (row["embed_model"] if "embed_model" in keys else ""),
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "last_used_at": row["last_used_at"], "use_count": row["use_count"]}

    def add_fact(self, text: str, scope: str = "user", pinned: bool = False,
                 source_message_id: int | None = None,
                 source: str = "") -> dict:
        """Insert a fact verbatim (no dedup here — upsert_fact dedups).
        `source` (round M2): '' = manual/tool, 'episode:<id>:<date>' =
        produced by the background reflect pass."""
        text = _memory.clamp_fact_text(text)
        ts = now_iso()
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO facts(text,scope,pinned,source_message_id,created_at,"
                "updated_at,source) VALUES(?,?,?,?,?,?,?)",
                (text, scope, 1 if pinned else 0, source_message_id, ts, ts, source))
            new_id = cur.lastrowid
            self.db.commit()
        assert new_id is not None
        return self.get_fact(new_id) or {}

    def upsert_fact(self, text: str, scope: str = "user", pinned: bool = False,
                    source_message_id: int | None = None,
                    dedup_scopes: list[str] | None = None,
                    source: str = ""):
        """remember-tool semantics: near-identical text in the same scope
        updates the existing fact instead of duplicating it. Returns
        (fact, updated_existing). dedup_scopes (optional) extends the
        duplicate search to those scopes (e.g. a persona note that is really
        a user fact is merged into the user scope instead of saved twice)."""
        text = _memory.clamp_fact_text(text)
        norm = _memory.normalize_text(text)
        # dedup_scopes are checked FIRST: when a wording matches both a user
        # fact and a private note, the shared user fact wins (the tool's merge
        # intent) instead of silently updating the private note.
        scopes_to_check = [s for s in (dedup_scopes or []) if s != scope] + [scope]
        with self._lock:
            existing = None
            keep_pinned = False
            for check in scopes_to_check:
                for row in self.db.execute(
                        "SELECT id, text, pinned, scope FROM facts WHERE scope=? ORDER BY id",
                        (check,)):
                    if _memory.similar(norm, _memory.normalize_text(row["text"])) >= 0.92:
                        existing = row["id"]
                        keep_pinned = bool(row["pinned"])
                        break
                if existing is not None:
                    break
            updated = existing is not None
            if existing is not None:
                # text changed -> the stored vector is stale: clear it so the
                # memory worker re-embeds (round M2 freshness rule)
                self.db.execute(
                    "UPDATE facts SET text=?, pinned=?, updated_at=?, "
                    "embedding=NULL, embed_model='' WHERE id=?",
                    (text, 1 if (pinned or keep_pinned) else 0, now_iso(), existing))
            else:
                cur = self.db.execute(
                    "INSERT INTO facts(text,scope,pinned,source_message_id,created_at,"
                    "updated_at,source) VALUES(?,?,?,?,?,?,?)",
                    (text, scope, 1 if pinned else 0, source_message_id,
                     now_iso(), now_iso(), source))
                existing = cur.lastrowid
            self.db.commit()
        return self.get_fact(existing or 0) or {}, updated

    def get_fact(self, fact_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM facts WHERE id=?",
                                  (fact_id,)).fetchone()
        return self._fact_dict(row) if row else None

    def list_facts(self, scopes: list[str] | None = None, limit: int = 200,
                   offset: int = 0) -> tuple[list[dict], int]:
        """Facts newest-first (updated_at, then id). scopes=None = every scope.
        Returns (page, total)."""
        where, params = "", []
        if scopes is not None:
            if not scopes:
                return [], 0
            where = "WHERE scope IN (" + ",".join("?" * len(scopes)) + ")"
            params = list(scopes)
        with self._lock:
            total = self.db.execute(
                f"SELECT COUNT(*) AS c FROM facts {where}", params).fetchone()["c"]
            rows = self.db.execute(
                f"SELECT * FROM facts {where} ORDER BY updated_at DESC, id DESC "
                "LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
        return [self._fact_dict(r) for r in rows], total

    def search_facts(self, query: str, scopes: list[str] | None = None,
                     limit: int = 10) -> list[dict]:
        """FTS5 OR-match over the query's words, ranked (bm25); SQLite without
        FTS5 (or a query with no usable words) falls back to LIKE. Scoped."""
        match = _memory.fts_match(query)
        scope_sql, scope_params = "", []
        if scopes is not None:
            if not scopes:
                return []
            scope_sql = "AND f.scope IN (" + ",".join("?" * len(scopes)) + ")"
            scope_params = list(scopes)
        with self._lock:
            if self.fts_enabled and match:
                rows = self.db.execute(
                    "SELECT f.*, bm25(facts_fts) AS score FROM facts_fts "
                    "JOIN facts f ON f.id = facts_fts.rowid "
                    f"WHERE facts_fts MATCH ? {scope_sql} "
                    "ORDER BY score LIMIT ?", [match] + scope_params + [limit]).fetchall()
                return [self._fact_dict(r) for r in rows]
            like = f"%{_memory.clamp_fact_text(query).lower()}%"
            rows = self.db.execute(
                "SELECT f.* FROM facts f WHERE lower(f.text) LIKE ? "
                f"{scope_sql} ORDER BY f.updated_at DESC LIMIT ?",
                [like] + scope_params + [limit]).fetchall()
        return [self._fact_dict(r) for r in rows]

    def recent_facts(self, scopes: list[str], exclude_ids: set[int],
                     limit: int = 10) -> list[dict]:
        """Facts by recency (last_used first, then updated) for the prompt
        block's fill tier."""
        if not scopes:
            return []
        excl = ",".join("?" * len(exclude_ids)) if exclude_ids else None
        params = list(scopes)
        where = "scope IN (" + ",".join("?" * len(scopes)) + ")"
        if excl:
            where += f" AND id NOT IN ({excl})"
            params += sorted(exclude_ids)
        with self._lock:
            rows = self.db.execute(
                f"SELECT * FROM facts WHERE {where} ORDER BY "
                "COALESCE(last_used_at,'') DESC, updated_at DESC, id DESC LIMIT ?",
                params + [limit]).fetchall()
        return [self._fact_dict(r) for r in rows]

    def update_fact(self, fact_id: int, text: str | None = None,
                    pinned: bool | None = None) -> dict | None:
        """Edit a fact's text and/or pin. Returns None when the id is unknown."""
        with self._lock:
            if not self.db.execute("SELECT 1 FROM facts WHERE id=?",
                                   (fact_id,)).fetchone():
                return None
            if text is not None:
                # stale vector: the worker re-embeds rows whose embed_model
                # no longer matches (round M2 freshness rule)
                self.db.execute("UPDATE facts SET text=?, updated_at=?, "
                                "embedding=NULL, embed_model='' WHERE id=?",
                                (_memory.clamp_fact_text(text), now_iso(), fact_id))
            if pinned is not None:
                self.db.execute("UPDATE facts SET pinned=?, updated_at=? WHERE id=?",
                                (1 if pinned else 0, now_iso(), fact_id))
            self.db.commit()
        return self.get_fact(fact_id)

    def delete_fact(self, fact_id: int) -> bool:
        with self._lock:
            cur = self.db.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            self.db.commit()
            return cur.rowcount > 0

    def delete_facts_by_scope(self, scope: str) -> list[int]:
        """Forget everything in one scope ('user' or 'persona:<id>')."""
        with self._lock:
            ids = [r["id"] for r in self.db.execute(
                "SELECT id FROM facts WHERE scope=?", (scope,)).fetchall()]
            self.db.execute("DELETE FROM facts WHERE scope=?", (scope,))
            self.db.commit()
            return ids

    def delete_all_facts(self) -> list[int]:
        with self._lock:
            ids = [r["id"] for r in self.db.execute("SELECT id FROM facts").fetchall()]
            self.db.execute("DELETE FROM facts")
            self.db.commit()
            return ids

    def touch_facts(self, fact_ids: list[int]):
        """Usage bump for facts that entered a prompt block."""
        if not fact_ids:
            return
        ts = now_iso()
        with self._lock:
            self.db.executemany(
                "UPDATE facts SET last_used_at=?, use_count=use_count+1 WHERE id=?",
                [(ts, i) for i in fact_ids])
            self.db.commit()

    def export_facts(self) -> list[dict]:
        rows, _ = self.list_facts(scopes=None, limit=1_000_000, offset=0)
        return rows

    # ── episodes + embeddings (round M2, docs/CONVERSATION_MEMORY.md) ──
    @staticmethod
    def _episode_dict(row, *, with_text=True) -> dict:
        d = {"id": row["id"], "persona_id": row["persona_id"],
             "start_msg_id": row["start_msg_id"], "end_msg_id": row["end_msg_id"],
             "started_at": row["started_at"], "ended_at": row["ended_at"],
             "title": row["title"], "model": row["model"],
             "status": row["status"],
             "rolling_through_msg_id": row["rolling_through_msg_id"],
             "error": row["error"],
             "embed_model": row["embed_model"],
             "conversation_id": (row["conversation_id"]
                                 if "conversation_id" in row.keys() else ""),
             "created_at": row["created_at"], "updated_at": row["updated_at"]}
        d["summary"] = row["summary"] if with_text else ""
        return d

    _EPISODE_FIELDS = ("title", "summary", "model", "status", "ended_at",
                       "end_msg_id", "error", "rolling_through_msg_id",
                       "embedding", "embed_model", "persona_id")

    def open_episode(self, persona_id: str,
                     conversation_id: str | None = None) -> dict | None:
        """The newest still-open episode of a conversation (default: the
        persona's Main) — the rolling-summary carrier; None when the current
        run has no episode row yet. Episodes are segmented per conversation
        (docs/WEBCHAT.md "Memory")."""
        cid = conversation_id or main_conversation_id(persona_id)
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM episodes WHERE conversation_id=? AND status='open' "
                "ORDER BY id DESC LIMIT ?", (cid, 1)).fetchone()
        return self._episode_dict(row) if row else None

    def get_episode(self, episode_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM episodes WHERE id=?",
                                  (episode_id,)).fetchone()
        return self._episode_dict(row) if row else None

    def insert_episode(self, persona_id: str, start_msg_id: int, end_msg_id: int,
                       started_at: str, ended_at: str | None = None,
                       status: str = "closed",
                       conversation_id: str | None = None) -> dict:
        ts = now_iso()
        cid = conversation_id or main_conversation_id(persona_id)
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO episodes(persona_id,start_msg_id,end_msg_id,"
                "started_at,ended_at,status,created_at,updated_at,conversation_id) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (persona_id, start_msg_id, end_msg_id, started_at, ended_at,
                 status, ts, ts, cid))
            new_id = cur.lastrowid
            self.db.commit()
        return self.get_episode(new_id or 0) or {}

    def update_episode(self, episode_id: int, **fields) -> dict | None:
        """Update whitelisted episode columns; returns None when the id is
        unknown. An owner edit of title/summary clears the stale vector."""
        cols = {k: v for k, v in fields.items() if k in self._EPISODE_FIELDS}
        with self._lock:
            if not self.db.execute("SELECT 1 FROM episodes WHERE id=?",
                                   (episode_id,)).fetchone():
                return None
            if cols:
                sets = ", ".join(f"{k}=?" for k in cols)
                params = [*cols.values(), now_iso(), episode_id]
                if "title" in cols or "summary" in cols:
                    # an edit (owner or summariser) invalidates the vector
                    sets += ", embedding=NULL, embed_model=''"
                self.db.execute(
                    f"UPDATE episodes SET {sets}, updated_at=? WHERE id=?",
                    params)
            self.db.commit()
        return self.get_episode(episode_id)

    def delete_episode(self, episode_id: int) -> bool:
        with self._lock:
            cur = self.db.execute("DELETE FROM episodes WHERE id=?",
                                  (episode_id,))
            self.db.commit()
            return cur.rowcount > 0

    def list_episodes(self, persona_id: str | None = None, limit: int = 50,
                      offset: int = 0) -> tuple[list[dict], int]:
        """Newest-first page + total. Texts included (owner-facing list)."""
        where, params = "", []
        if persona_id:
            where, params = "WHERE persona_id=?", [persona_id]
        with self._lock:
            total = self.db.execute(
                f"SELECT COUNT(*) AS c FROM episodes {where}", params).fetchone()["c"]
            rows = self.db.execute(
                f"SELECT * FROM episodes {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                params + [limit, offset]).fetchall()
        return [self._episode_dict(r) for r in rows], total

    def episode_stats(self) -> dict:
        """{total, open, closed, summarised, pending} for
        GET /api/memory/status: pending = closed episodes with no summary
        yet (the worker/backfill queue)."""
        with self._lock:
            total = self.db.execute(
                "SELECT COUNT(*) AS c FROM episodes").fetchone()["c"]
            open_n = self.db.execute(
                "SELECT COUNT(*) AS c FROM episodes WHERE status='open'"
            ).fetchone()["c"]
            summarised = self.db.execute(
                "SELECT COUNT(*) AS c FROM episodes WHERE title<>'' OR "
                "summary<>''").fetchone()["c"]
        return {"total": total, "open": open_n, "closed": total - open_n,
                "summarised": summarised,
                "pending": max(0, (total - open_n) - summarised)}

    def episode_by_start(self, persona_id: str, start_msg_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM episodes WHERE persona_id=? AND start_msg_id=?",
                (persona_id, start_msg_id)).fetchone()
        return self._episode_dict(row) if row else None

    def episode_by_conv_start(self, conversation_id: str,
                              start_msg_id: int) -> dict | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM episodes WHERE conversation_id=? AND start_msg_id=?",
                (conversation_id, start_msg_id)).fetchone()
        return self._episode_dict(row) if row else None

    def oldest_pending_episode(self) -> dict | None:
        """Oldest closed episode with no summary (the summariser/backfill
        queue head). Episodes of TEMPORARY conversations are skipped
        (docs/WEBCHAT.md: the worker leaves temporary chats alone)."""
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM episodes WHERE status='closed' AND title='' "
                "AND summary='' AND conversation_id NOT IN (SELECT id FROM "
                "conversations WHERE temporary=1) ORDER BY id LIMIT 1").fetchone()
        return self._episode_dict(row) if row else None

    def search_episodes_fts(self, query: str, persona_id: str | None = None,
                            limit: int = 10) -> list[dict]:
        """FTS5 OR-match over title+summary ranked by bm25; without FTS5 (or
        usable words) falls back to LIKE, like search_facts does."""
        match = _memory.fts_match(query)
        scope_sql, scope_params = "", []
        if persona_id:
            scope_sql, scope_params = "AND e.persona_id=?", [persona_id]
        with self._lock:
            if self.episodes_fts_enabled and match:
                rows = self.db.execute(
                    "SELECT e.*, bm25(episodes_fts) AS score FROM episodes_fts "
                    "JOIN episodes e ON e.id = episodes_fts.rowid "
                    f"WHERE episodes_fts MATCH ? {scope_sql} "
                    "ORDER BY score LIMIT ?",
                    [match] + scope_params + [limit]).fetchall()
                return [self._episode_dict(r) for r in rows]
            like = f"%{_memory.clamp_fact_text(query).lower()}%"
            rows = self.db.execute(
                "SELECT e.* FROM episodes e WHERE lower(e.title || ' ' || "
                f"e.summary) LIKE ? {scope_sql} ORDER BY e.id DESC LIMIT ?",
                [like] + scope_params + [limit]).fetchall()
        return [self._episode_dict(r) for r in rows]

    # ── embedding storage (float32 BLOB + model id; brute-force cosine) ──
    def set_embedding(self, table: str, row_id: int, blob, model: str):
        assert table in ("facts", "episodes")
        with self._lock:
            self.db.execute(
                f"UPDATE {table} SET embedding=?, embed_model=? WHERE id=?",
                (blob, model, row_id))
            self.db.commit()

    def embedded_rows(self, table: str, *, scopes: list[str] | None = None,
                      persona_id: str | None = None,
                      limit: int = 2000) -> list[dict]:
        """[{id,text,embedding,embed_model}] — `text` is title+summary for
        episodes. The embedding read path for recall (kept out of the API
        dicts so facts/episodes JSON stays blob-free)."""
        assert table in ("facts", "episodes")
        if table == "facts":
            where, params = "", []
            if scopes is not None:
                if not scopes:
                    return []
                where = "WHERE scope IN (" + ",".join("?" * len(scopes)) + ")"
                params = list(scopes)
            sql = (f"SELECT id, text, embedding, embed_model FROM facts "
                   f"{where} ORDER BY id DESC LIMIT ?")
            params = params + [limit]
        else:
            where, params = "", []
            if persona_id:
                where, params = "WHERE persona_id=?", [persona_id]
            sql = (f"SELECT id, title || ' ' || summary AS text, embedding, "
                   f"embed_model FROM episodes {where} ORDER BY id DESC LIMIT ?")
            params = params + [limit]
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [{"id": r["id"], "text": r["text"], "embedding": r["embedding"],
                 "embed_model": r["embed_model"]} for r in rows]

    def stale_embeddings(self, table: str, model: str,
                         limit: int = 200) -> list[dict]:
        """Rows whose vector is missing or was made by another model id
        (worker re-embeds these; text edits clear the vector)."""
        assert table in ("facts", "episodes")
        expr = "text" if table == "facts" else "title || ' ' || summary"
        with self._lock:
            rows = self.db.execute(
                f"SELECT id, {expr} AS text, embed_model FROM {table} "
                "WHERE embedding IS NULL OR embed_model<>? ORDER BY id LIMIT ?",
                (model, limit)).fetchall()
        return [{"id": r["id"], "text": r["text"]} for r in rows]

    def personas_with_messages(self) -> list[str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT DISTINCT persona FROM messages ORDER BY persona").fetchall()
        return [r["persona"] for r in rows]

    def has_episodes(self) -> bool:
        with self._lock:
            return self.db.execute(
                "SELECT 1 FROM episodes LIMIT 1").fetchone() is not None

    # ── settings (JSON blobs under named keys) ─────────────────────────
    def get_json(self, key: str, default):
        with self._lock:
            raw = self._meta_json(key)
        return default if raw is None else json.loads(raw)

    def _meta_json(self, key):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_json(self, key: str, value) -> None:
        with self._lock:
            self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, json.dumps(value)))
            self.db.commit()

    def has_json(self, key: str) -> bool:
        with self._lock:
            return self._meta_json(key) is not None

    def del_json(self, key: str) -> bool:
        """Delete a stored settings key; True when one existed (an override
        really went away, so callers know to bump the state version)."""
        with self._lock:
            cur = self.db.execute("DELETE FROM settings WHERE key=?", (key,))
            self.db.commit()
            return cur.rowcount > 0

    # ── tool log (GET /api/tools/log) ───────────────────────────────────
    def log_tool(self, persona: str, tool: str, source: str, arguments: str,
                 ok: bool, error: str, ms: int, approval: str = "") -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO tool_log(created_at,persona,tool,source,arguments,ok,error,"
                "ms,approval) VALUES(?,?,?,?,?,?,?,?,?)",
                (now_iso(), persona, tool, source, str(arguments or "")[:500],
                 1 if ok else 0, str(error or "")[:500], int(ms), approval or ""))
            # keep the table small without a scheduler: trim on write
            self.db.execute(
                "DELETE FROM tool_log WHERE id <= (SELECT MAX(id) FROM tool_log) - ?",
                (_TOOL_LOG_KEEP,))
            self.db.commit()

    def tool_log(self, limit: int = 50) -> list[dict]:
        limit = max(1, min(200, int(limit)))
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM tool_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r["id"], "created_at": r["created_at"], "persona": r["persona"],
                 "tool": r["tool"], "source": r["source"], "arguments": r["arguments"],
                 "ok": bool(r["ok"]), "error": r["error"], "ms": r["ms"],
                 "approval": r["approval"]} for r in rows]

    # ── read-aloud bookmarks + uploads (docs/READ_ALOUD.md) ─────────────
    # Owner-wide: bookmarks live outside any persona (one place per
    # document, all personas and clients share it); timestamps are set by
    # the hub, never by the client (PUT body carries the fields minus
    # timestamps, validated server-side before these calls).
    @staticmethod
    def _bookmark_dict(row) -> dict:
        source = json.loads(row["source_json"] or "{}")
        source["kind"] = row["source_kind"]
        return {"doc_key": row["doc_key"], "title": row["title"],
                "source": source, "format": row["format"],
                "size_bytes": row["size_bytes"],
                "chapters_total": row["chapters_total"],
                "chapter_index": row["chapter_index"],
                "chapter_title": row["chapter_title"],
                "paragraph_index": row["paragraph_index"],
                "sentence_index": row["sentence_index"],
                "progress": row["progress"], "status": row["status"],
                "persona": row["persona"], "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "last_read_at": row["last_read_at"]}

    def upsert_bookmark(self, doc_key: str, fields: dict) -> dict:
        """Insert or update a bookmark; returns the stored row. created_at
        survives an update; last_read_at moves to now when the new status
        is 'reading' (the client PUTs position while the book plays)."""
        source = dict(fields.get("source") or {})
        kind = source.pop("kind", "file")
        now = now_iso()
        with self._lock:
            old = self.db.execute(
                "SELECT created_at, last_read_at FROM reading_bookmarks "
                "WHERE doc_key=?", (doc_key,)).fetchone()
            created = old["created_at"] if old else now
            last_read = now if fields.get("status") == "reading" else (
                old["last_read_at"] if old else None)
            self.db.execute(
                "INSERT INTO reading_bookmarks(doc_key,title,source_kind,"
                "source_json,format,size_bytes,chapters_total,chapter_index,"
                "chapter_title,paragraph_index,sentence_index,progress,status,"
                "persona,created_at,updated_at,last_read_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(doc_key) DO UPDATE SET title=excluded.title,"
                "source_kind=excluded.source_kind,"
                "source_json=excluded.source_json,format=excluded.format,"
                "size_bytes=excluded.size_bytes,"
                "chapters_total=excluded.chapters_total,"
                "chapter_index=excluded.chapter_index,"
                "chapter_title=excluded.chapter_title,"
                "paragraph_index=excluded.paragraph_index,"
                "sentence_index=excluded.sentence_index,"
                "progress=excluded.progress,status=excluded.status,"
                "persona=excluded.persona,updated_at=excluded.updated_at,"
                "last_read_at=excluded.last_read_at",
                (doc_key, fields.get("title", ""), kind,
                 json.dumps(source), fields.get("format", ""),
                 int(fields.get("size_bytes") or 0),
                 int(fields.get("chapters_total") or 0),
                 int(fields.get("chapter_index") or 0),
                 fields.get("chapter_title", ""),
                 int(fields.get("paragraph_index") or 0),
                 int(fields.get("sentence_index") or 0),
                 float(fields.get("progress") or 0.0),
                 fields.get("status", "paused"), fields.get("persona", ""),
                 created, now, last_read))
            self.db.commit()
        return self.get_bookmark(doc_key)

    def get_bookmark(self, doc_key: str) -> dict | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM reading_bookmarks WHERE doc_key=?",
                (doc_key,)).fetchone()
        return self._bookmark_dict(row) if row else None

    def list_bookmarks(self, status: str | None = None) -> list[dict]:
        """Newest last_read_at first (never-read rows last); optional
        exact-status filter."""
        with self._lock:
            if status:
                rows = self.db.execute(
                    "SELECT * FROM reading_bookmarks WHERE status=? "
                    "ORDER BY last_read_at IS NULL, last_read_at DESC, "
                    "created_at DESC", (status,)).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM reading_bookmarks "
                    "ORDER BY last_read_at IS NULL, last_read_at DESC, "
                    "created_at DESC").fetchall()
        return [self._bookmark_dict(r) for r in rows]

    def delete_bookmark(self, doc_key: str) -> bool:
        with self._lock:
            cur = self.db.execute(
                "DELETE FROM reading_bookmarks WHERE doc_key=?", (doc_key,))
            self.db.commit()
            return cur.rowcount > 0

    def mark_bookmark_read(self, doc_key: str) -> None:
        """last_read_at/updated_at -> now (the hub's own resume signal)."""
        now = now_iso()
        with self._lock:
            self.db.execute(
                "UPDATE reading_bookmarks SET last_read_at=?, updated_at=? "
                "WHERE doc_key=?", (now, now, doc_key))
            self.db.commit()

    def add_upload(self, upload_id: str, filename: str, format_: str,
                   size_bytes: int, sha256: str) -> dict:
        created = now_iso()
        with self._lock:
            self.db.execute(
                "INSERT INTO reading_uploads(id,filename,format,size_bytes,"
                "sha256,created_at) VALUES(?,?,?,?,?,?)",
                (upload_id, filename, format_, int(size_bytes), sha256,
                 created))
            self.db.commit()
        return {"id": upload_id, "filename": filename, "format": format_,
                "size_bytes": int(size_bytes), "sha256": sha256,
                "created_at": created}

    def get_upload(self, upload_id: str) -> dict | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM reading_uploads WHERE id=?",
                (upload_id,)).fetchone()
        return dict(row) if row else None

    def list_uploads(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM reading_uploads ORDER BY created_at DESC, "
                "id DESC").fetchall()
        return [dict(r) for r in rows]

    def delete_upload(self, upload_id: str) -> bool:
        with self._lock:
            cur = self.db.execute("DELETE FROM reading_uploads WHERE id=?",
                                  (upload_id,))
            self.db.commit()
            return cur.rowcount > 0
