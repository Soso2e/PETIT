"""SQLite access for PETIT.

The schema is a subset of the design in docs/archive/concept-legacy.md, focused on what the MVP
actually uses. New tables can be added as features land.
"""
from __future__ import annotations

import json
import sqlite3
from uuid import uuid4
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

_transaction: ContextVar[Any] = ContextVar("petit_sqlite_transaction", default=None)


class _BorrowedConnection:
    """Nested services share the caller's transaction without committing it."""

    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        self.savepoint = "service_" + uuid4().hex
        self.connection.execute("SAVEPOINT " + self.savepoint)
        return self

    def __exit__(self, exc_type, *_args):
        if exc_type:
            self.connection.execute("ROLLBACK TO " + self.savepoint)
        self.connection.execute("RELEASE " + self.savepoint)
        return False

    def execute(self, sql, parameters=()):
        if sql.strip().upper() in {"BEGIN", "BEGIN IMMEDIATE", "BEGIN TRANSACTION"}:
            return self.connection.cursor()
        return self.connection.execute(sql, parameters)

    def executescript(self, script):
        # sqlite3.executescript implicitly commits. Schema helpers must not end
        # the transaction that also owns a local effect receipt.
        statement = ""
        cursor = None
        for char in script:
            statement += char
            if char == ";" and sqlite3.complete_statement(statement):
                cursor = self.connection.execute(statement)
                statement = ""
        if statement.strip():
            cursor = self.connection.execute(statement)
        return cursor

    def commit(self):
        pass

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self.connection, name)


@contextmanager
def write_transaction():
    """One SQLite transaction for a local domain write and its receipt."""
    from . import request_context
    request_context.forbid_guild_mode("SQLite (app.db)")
    active = _transaction.get()
    if active is not None:
        yield _BorrowedConnection(active)
        return
    connection = get_connection()
    connection.execute("BEGIN IMMEDIATE")
    token = _transaction.set(connection)
    try:
        yield _BorrowedConnection(connection)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        _transaction.reset(token)
        connection.close()


class _ClosingConnection(sqlite3.Connection):
    """Commit/rollback like sqlite3's context manager, then close reliably."""

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc, traceback))
        finally:
            self.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     TEXT NOT NULL,
    user_text     TEXT NOT NULL,
    assistant_text TEXT NOT NULL,
    used_tools    TEXT,
    session_id    TEXT,
    episode_id    INTEGER
);

CREATE TABLE IF NOT EXISTS memory (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    type       TEXT NOT NULL DEFAULT 'note',
    content    TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'explicit',
    content_hash TEXT,
    embedding_model TEXT,
    embedding_version TEXT,
    indexed_at TEXT
);

CREATE TABLE IF NOT EXISTS conversation_episodes (
    episode_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    decisions TEXT NOT NULL DEFAULT '[]',
    facts TEXT NOT NULL DEFAULT '[]',
    work_in_progress TEXT NOT NULL DEFAULT '[]',
    next_action TEXT NOT NULL DEFAULT '[]',
    source_conversation_ids TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    embedding_model TEXT,
    embedding_version TEXT,
    indexed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summaries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'interval',
    period_start TEXT,
    period_end   TEXT,
    last_conv_id INTEGER NOT NULL DEFAULT 0,
    conv_count   INTEGER NOT NULL DEFAULT 0,
    summary      TEXT NOT NULL,
    facts        TEXT
);

CREATE TABLE IF NOT EXISTS tasks_cache (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL DEFAULT 'local',
    title       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'todo',
    due_date    TEXT,
    priority    TEXT,
    category    TEXT,
    area        TEXT,
    reason      TEXT,
    external_id TEXT,
    url         TEXT,
    done_date   TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS calendar_events_cache (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL DEFAULT 'local',
    title       TEXT NOT NULL,
    start_time  TEXT,
    end_time    TEXT,
    location    TEXT,
    description TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS calendar_event_metadata (
    source_key  TEXT NOT NULL,
    external_id TEXT NOT NULL,
    label_name  TEXT,
    label_color TEXT,
    label_id    TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY(source_key, external_id)
);

CREATE TABLE IF NOT EXISTS sync_state (
    source              TEXT PRIMARY KEY,
    last_success_at     TEXT,
    last_failure_at     TEXT,
    last_error          TEXT,
    synced_count        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS handoff_notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT NOT NULL,
    current_project TEXT,
    stopped_at      TEXT,
    next_action     TEXT NOT NULL,
    blockers        TEXT,
    note            TEXT,
    source          TEXT NOT NULL DEFAULT 'manual'
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    type        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued',
    input_json  TEXT NOT NULL DEFAULT '{}',
    result_text TEXT,
    error       TEXT,
    delivered   INTEGER NOT NULL DEFAULT 0,
    session_id  TEXT,
    request_id  TEXT,
    claimed_at  TEXT,
    delivered_at TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash  TEXT PRIMARY KEY,
    expires_at  REAL NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_candidates (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type          TEXT NOT NULL,
    source_ref           TEXT NOT NULL,
    title                TEXT NOT NULL,
    description          TEXT,
    priority             INTEGER NOT NULL DEFAULT 50,
    estimated_minutes    INTEGER,
    dependencies_json    TEXT NOT NULL DEFAULT '[]',
    completion_criteria  TEXT,
    freshness_at         TEXT NOT NULL,
    dismissed            INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_candidates_source ON task_candidates(source_type, source_ref);

CREATE TABLE IF NOT EXISTS candidate_fitness (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id     INTEGER NOT NULL REFERENCES task_candidates(id),
    provider         TEXT NOT NULL,
    fitness_score    REAL,
    success_rate     REAL,
    quota_known      INTEGER NOT NULL DEFAULT 0,
    quota_remaining  REAL,
    notes            TEXT,
    evaluated_at     TEXT NOT NULL,
    UNIQUE(candidate_id, provider)
);

CREATE TABLE IF NOT EXISTS candidate_decisions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id   INTEGER NOT NULL REFERENCES task_candidates(id),
    decision       TEXT NOT NULL,
    reason         TEXT NOT NULL,
    budget_minutes INTEGER,
    decided_at     TEXT NOT NULL,
    job_id         TEXT,
    decided_by     TEXT NOT NULL DEFAULT 'shadow'
);
CREATE INDEX IF NOT EXISTS idx_candidate_decisions_candidate ON candidate_decisions(candidate_id, decided_at);

CREATE TABLE IF NOT EXISTS candidate_outcomes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id       INTEGER NOT NULL REFERENCES task_candidates(id),
    job_id             TEXT NOT NULL,
    provider           TEXT NOT NULL,
    actual_minutes     INTEGER,
    prompt_tokens      INTEGER,
    completion_tokens  INTEGER,
    test_passed        INTEGER,
    diff_lines         INTEGER,
    has_artifacts      INTEGER NOT NULL DEFAULT 0,
    purpose_achieved   INTEGER,
    rework_required    INTEGER NOT NULL DEFAULT 0,
    notes              TEXT,
    recorded_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires ON admin_sessions(expires_at);

CREATE TABLE IF NOT EXISTS discord_admins (
    user_id     TEXT PRIMARY KEY,
    added_by    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deepseek_usage_log (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at               TEXT NOT NULL,
    day_key                  TEXT NOT NULL,
    model                    TEXT NOT NULL,
    route                    TEXT NOT NULL DEFAULT '',
    prompt_tokens            INTEGER NOT NULL DEFAULT 0,
    prompt_cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
    prompt_cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens        INTEGER NOT NULL DEFAULT 0,
    cost_usd                 REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_deepseek_usage_day ON deepseek_usage_log(day_key);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_connection() -> sqlite3.Connection:
    from . import request_context
    request_context.forbid_guild_mode("SQLite (app.db)")
    active = _transaction.get()
    if active is not None:
        return _BorrowedConnection(active)
    conn = sqlite3.connect(config.DB_PATH, timeout=5.0, factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _backup_before_memory_extension() -> None:
    path = Path(config.DB_PATH)
    if not path.is_file():
        return
    with closing(sqlite3.connect(path)) as source:
        columns = {row[1] for row in source.execute("PRAGMA table_info(memory)")}
        if not columns or "visibility" in columns:
            return
        backup = Path(str(path) + ".before-renaissance.bak")
        if backup.exists():
            return
        pending = Path(str(backup) + "." + uuid4().hex + ".partial")
        with closing(sqlite3.connect(pending)) as destination:
            source.backup(destination)
            if destination.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("renaissance_backup_check_failed")
        pending.rename(backup)


def init_db() -> None:
    _backup_before_memory_extension()
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(SCHEMA)
        _ensure_columns(
            conn,
            "tasks_cache",
            {
                "category": "TEXT",
                "area": "TEXT",
                "reason": "TEXT",
                "url": "TEXT",
                "done_date": "TEXT",
            },
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_cache_area ON tasks_cache(area, status)")
        _ensure_columns(conn, "conversations", {"session_id": "TEXT", "episode_id": "INTEGER", "source": "TEXT"})
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_episode ON conversations(episode_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_session ON conversations(session_id, id)")
        _ensure_columns(conn, "memory", {"source": "TEXT NOT NULL DEFAULT 'explicit'", "content_hash": "TEXT", "embedding_model": "TEXT", "embedding_version": "TEXT", "indexed_at": "TEXT"})
        _ensure_columns(conn, "memory", {
            "updated_at": "TEXT", "valid_until": "TEXT", "superseded_by": "INTEGER",
            "visibility": "TEXT NOT NULL DEFAULT 'standard'", "source_session_id": "TEXT",
            "importance": "INTEGER NOT NULL DEFAULT 5", "pinned": "INTEGER NOT NULL DEFAULT 0",
            "access_count": "INTEGER NOT NULL DEFAULT 0", "last_accessed_at": "TEXT",
            "tags": "TEXT",
        })
        conn.create_function("petit_memory_hash", 1, normalized_hash, deterministic=True)
        conn.execute("UPDATE memory SET content_hash=petit_memory_hash(content) WHERE content_hash IS NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_hash_visibility ON memory(content_hash,visibility)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_active ON memory(visibility,superseded_by,pinned,importance)")
        _ensure_columns(conn, "calendar_events_cache", {"source_key": "TEXT", "external_id": "TEXT"})
        _ensure_columns(
            conn,
            "jobs",
            {
                "session_id": "TEXT",
                "request_id": "TEXT",
                "claimed_at": "TEXT",
                "delivered_at": "TEXT",
            },
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_calendar_source_external "
            "ON calendar_events_cache(source_key, external_id) "
            "WHERE source_key IS NOT NULL AND external_id IS NOT NULL"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_delivery ON jobs(session_id, delivered, status, id)")
        conn.commit()
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, col_type in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")


def sync_state(source: str) -> dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM sync_state WHERE source = ?", (source,)).fetchone()
    return dict(row) if row else {"source": source, "last_success_at": None, "last_failure_at": None, "last_error": None, "synced_count": 0}


def all_sync_states() -> list[dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM sync_state ORDER BY source").fetchall()
    return [dict(row) for row in rows]


def record_sync_success(source: str, synced_count: int) -> str:
    now = now_iso()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO sync_state(source, last_success_at, last_failure_at, last_error, synced_count) VALUES (?, ?, NULL, NULL, ?) "
            "ON CONFLICT(source) DO UPDATE SET last_success_at=excluded.last_success_at, last_failure_at=NULL, last_error=NULL, synced_count=excluded.synced_count",
            (source, now, synced_count),
        )
    return now


def record_sync_failure(source: str, error: str) -> str:
    now = now_iso()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO sync_state(source, last_failure_at, last_error, synced_count) VALUES (?, ?, ?, 0) "
            "ON CONFLICT(source) DO UPDATE SET last_failure_at=excluded.last_failure_at, last_error=excluded.last_error",
            (source, now, error),
        )
    return now


def save_conversation(user_text: str, assistant_text: str, used_tools: str | None = None, session_id: str | None = None) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO conversations (timestamp, user_text, assistant_text, used_tools, session_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (now_iso(), user_text, assistant_text, used_tools, session_id),
        )
        return int(cur.lastrowid)


def recent_conversations(limit: int = 20, session_id: str | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 200))
    with get_connection() as conn:
        has_turns = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'").fetchone())
        if has_turns:
            query_select = (
                "SELECT c.id, c.timestamp, c.user_text, c.assistant_text, c.used_tools, c.session_id, "
                "(SELECT t.result_json FROM turns t WHERE t.conversation_id = c.id ORDER BY t.updated_at DESC LIMIT 1) AS result_json "
                "FROM conversations c "
            )
        else:
            query_select = "SELECT c.id, c.timestamp, c.user_text, c.assistant_text, c.used_tools, c.session_id FROM conversations c "
        if session_id:
            rows = conn.execute(
                query_select + "WHERE c.session_id = ? ORDER BY c.id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                query_select + "ORDER BY c.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [present_conversation(dict(r)) for r in reversed(rows)]


def present_conversation(row: dict) -> dict:
    """Internal app events are stored evidence, not words typed by the owner."""
    if str(row.get("user_text") or "").startswith("[PETIT_INTERNAL_EVENT]"):
        row = {**row, "user_text": "", "kind": "internal_event"}
    raw_result = row.pop("result_json", None)
    if raw_result:
        try:
            data = json.loads(raw_result)
            if isinstance(data, dict):
                for key in ("model_route", "development_job_id"):
                    if key in data and key not in row:
                        row[key] = data[key]
        except Exception:
            pass
    return row


def all_memory() -> list[dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM memory ORDER BY id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def normalized_hash(content: str) -> str:
    import hashlib
    normalized = " ".join(content.casefold().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def default_memory_importance(mem_type: str, source: str) -> int:
    """Return a sensible default importance (1-10) for a memory item."""
    if source == "auto_episode":
        return 3
    kind = (mem_type or "").strip().lower()
    if kind in {"profile", "preference"}:
        return 7
    if kind in {"decision", "project"}:
        return 6
    return 5


def save_memory_item(content: str, mem_type: str, source: str, *, visibility="standard",
                     source_session_id=None, valid_until=None, replaces_id=None,
                     importance: int | None = None, pinned: bool = False,
                     tags: str | None = None) -> tuple[int, bool]:
    """Save a durable fact once. Exact normalized duplicates remain one record and reinforce access."""
    digest = normalized_hash(content)
    if not content.strip():
        raise ValueError("memory content is empty")
    resolved_importance = (
        max(1, min(10, int(importance)))
        if importance is not None
        else default_memory_importance(mem_type, source)
    )
    pinned_int = 1 if pinned else 0
    clean_tags = tags.strip() if isinstance(tags, str) and tags.strip() else None
    now = now_iso()
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = None
        if replaces_id is not None:
            previous = conn.execute("SELECT * FROM memory WHERE id=?", (replaces_id,)).fetchone()
            if previous is None or previous["visibility"] != visibility:
                raise ValueError("replacement memory not found in this visibility scope")
        row = conn.execute(
            "SELECT id, importance, pinned, tags FROM memory WHERE content_hash=? AND visibility=? AND superseded_by IS NULL "
            "AND (valid_until IS NULL OR valid_until>?) ORDER BY id LIMIT 1",
            (digest, visibility, now)).fetchone()
        if row:
            memory_id, created = int(row["id"]), False
            new_imp = max(int(row["importance"] or 5), resolved_importance) if importance is not None else int(row["importance"] or 5)
            new_pin = max(int(row["pinned"] or 0), pinned_int)
            new_tags = clean_tags if clean_tags is not None else row["tags"]
            conn.execute(
                "UPDATE memory SET access_count=COALESCE(access_count,0)+1, last_accessed_at=?, "
                "importance=?, pinned=?, tags=?, updated_at=? WHERE id=?",
                (now, new_imp, new_pin, new_tags, now, memory_id),
            )
        else:
            cur = conn.execute(
                "INSERT INTO memory (created_at,type,content,source,content_hash,updated_at,visibility,"
                "source_session_id,valid_until,importance,pinned,access_count,last_accessed_at,tags) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
                (now, mem_type, content.strip(), source, digest, now, visibility,
                 source_session_id, valid_until, resolved_importance, pinned_int, now, clean_tags))
            memory_id, created = int(cur.lastrowid), True
        if previous and previous["id"] != memory_id:
            if previous["superseded_by"] not in (None, memory_id):
                raise ValueError("memory was already superseded; inspect its current replacement")
            conn.execute("UPDATE memory SET superseded_by=?,updated_at=? WHERE id=?",
                         (memory_id, now, replaces_id))
        return memory_id, created


def touch_memory_items(memory_ids: list[int]) -> None:
    """Record that memories were recalled or returned in search results."""
    ids = [int(mid) for mid in dict.fromkeys(memory_ids) if mid is not None]
    if not ids:
        return
    now = now_iso()
    with get_connection() as conn:
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE memory SET access_count=COALESCE(access_count,0)+1, last_accessed_at=? WHERE id IN ({placeholders})",
            [now, *ids],
        )


def update_memory_metadata(
    memory_id: int,
    *,
    visibility: str = "standard",
    importance: int | None = None,
    pinned: bool | None = None,
    valid_until: str | None = None,
    tags: str | None = None,
) -> dict[str, Any]:
    """Update operational metadata on an existing memory row within the same visibility scope."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM memory WHERE id=?", (int(memory_id),)).fetchone()
        if row is None or row["visibility"] != visibility:
            raise ValueError("memory not found in this visibility scope")
        updates: list[str] = []
        values: list[Any] = []
        if importance is not None:
            updates.append("importance=?")
            values.append(max(1, min(10, int(importance))))
        if pinned is not None:
            updates.append("pinned=?")
            values.append(1 if pinned else 0)
        if valid_until is not None:
            updates.append("valid_until=?")
            values.append(valid_until or None)
        if tags is not None:
            updates.append("tags=?")
            values.append(tags.strip() or None)
        if updates:
            updates.append("updated_at=?")
            values.append(now_iso())
            values.append(int(memory_id))
            conn.execute(f"UPDATE memory SET {', '.join(updates)} WHERE id=?", values)
        updated = conn.execute("SELECT * FROM memory WHERE id=?", (int(memory_id),)).fetchone()
        return dict(updated)


def get_memory_stats(visibility: str = "standard") -> dict[str, Any]:
    """Return summary counts and health metrics for stored memories."""
    now = now_iso()
    with get_connection() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM memory WHERE visibility=?", (visibility,)).fetchone()[0])
        active_where = "visibility=? AND superseded_by IS NULL AND (valid_until IS NULL OR valid_until>?)"
        active = int(conn.execute(f"SELECT COUNT(*) FROM memory WHERE {active_where}", (visibility, now)).fetchone()[0])
        pinned = int(conn.execute(f"SELECT COUNT(*) FROM memory WHERE {active_where} AND COALESCE(pinned,0)=1", (visibility, now)).fetchone()[0])
        unindexed = int(conn.execute(f"SELECT COUNT(*) FROM memory WHERE {active_where} AND indexed_at IS NULL", (visibility, now)).fetchone()[0])
        by_source = {
            str(r["source"]): int(r["cnt"])
            for r in conn.execute(f"SELECT source, COUNT(*) AS cnt FROM memory WHERE {active_where} GROUP BY source", (visibility, now)).fetchall()
        }
        by_type = {
            str(r["type"]): int(r["cnt"])
            for r in conn.execute(f"SELECT type, COUNT(*) AS cnt FROM memory WHERE {active_where} GROUP BY type", (visibility, now)).fetchall()
        }
    return {
        "total": total,
        "active": active,
        "inactive": max(0, total - active),
        "pinned": pinned,
        "unindexed": unindexed,
        "by_source": by_source,
        "by_type": by_type,
    }


def conversation_visibility_clause(conn, alias="") -> str:
    """For automatic derived knowledge only; original private rows stay stored."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='threads'").fetchone():
        return ""
    prefix = alias + "." if alias else ""
    return " AND (" + prefix + "session_id IS NULL OR " + prefix + "session_id NOT IN (SELECT id FROM threads WHERE privacy='local_only'))"


def update_memory_indexed(memory_id: int, model: str, version: str) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE memory SET embedding_model=?, embedding_version=?, indexed_at=? WHERE id=?", (model, version, now_iso(), memory_id))


# Turns the summarizer has given up on (chit-chat with nothing to keep, or repeatedly unreadable
# output). Without this record one such session is retried forever and every later session waits behind it.
_SUMMARY_SKIP_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_summary_skips (
    conversation_id INTEGER PRIMARY KEY, reason TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1,
    final INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
)"""
SUMMARY_MAX_ATTEMPTS = 3


def skip_summary(conversation_ids: list[int], reason: str, *, final: bool = False) -> bool:
    """Count one failed summary for these turns. Returns True once they will not be retried."""
    now = now_iso()
    with get_connection() as conn:
        conn.execute(_SUMMARY_SKIP_SCHEMA)
        conn.executemany(
            "INSERT INTO conversation_summary_skips(conversation_id,reason,attempts,final,updated_at) VALUES(?,?,1,?,?) "
            "ON CONFLICT(conversation_id) DO UPDATE SET reason=excluded.reason,attempts=attempts+1,"
            "final=MAX(final,excluded.final,attempts+1>=?),updated_at=excluded.updated_at",
            [(int(item), reason, int(final or SUMMARY_MAX_ATTEMPTS <= 1), now, SUMMARY_MAX_ATTEMPTS) for item in conversation_ids])
        row = conn.execute("SELECT MIN(final) FROM conversation_summary_skips WHERE conversation_id IN (%s)"
                           % ",".join("?" for _ in conversation_ids), [int(item) for item in conversation_ids]).fetchone()
    return bool(row and row[0])


def pending_episode_groups() -> list[list[dict[str, Any]]]:
    """Unfinalized turns grouped by browser session; never includes an episode twice."""
    with get_connection() as conn:
        conn.execute(_SUMMARY_SKIP_SCHEMA)
        privacy_filter = " AND id NOT IN (SELECT conversation_id FROM conversation_summary_skips WHERE final=1)"
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='threads'").fetchone():
            privacy_filter += " AND (session_id IS NULL OR session_id NOT IN (SELECT id FROM threads WHERE privacy='local_only'))"
        rows = conn.execute("SELECT id, timestamp, user_text, assistant_text, used_tools, session_id FROM conversations WHERE episode_id IS NULL" + privacy_filter + " ORDER BY id ASC").fetchall()
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        groups.setdefault(item.get("session_id") or "legacy", []).append(item)
    return list(groups.values())


def save_episode(data: dict[str, Any]) -> int:
    now = now_iso()
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO conversation_episodes (started_at, ended_at, title, summary, decisions, facts, work_in_progress, next_action, source_conversation_ids, content_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (data["started_at"], data["ended_at"], data["title"], data["summary"], data["decisions"], data["facts"], data["work_in_progress"], data["next_action"], data["source_ids"], data["content_hash"], now, now),
        )
        episode_id = int(cur.lastrowid)
        ids = json.loads(data["source_ids"])
        conn.executemany("UPDATE conversations SET episode_id=? WHERE id=? AND episode_id IS NULL", [(episode_id, item) for item in ids])
        return episode_id


def recent_episodes(limit: int = 20) -> list[dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM conversation_episodes ORDER BY episode_id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(row) for row in reversed(rows)]


def all_episodes() -> list[dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM conversation_episodes ORDER BY episode_id ASC").fetchall()
    return [dict(row) for row in rows]


def update_episode_indexed(episode_id: int, model: str, version: str) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE conversation_episodes SET embedding_model=?, embedding_version=?, indexed_at=?, updated_at=? WHERE episode_id=?", (model, version, now_iso(), now_iso(), episode_id))


# --- Summaries ---------------------------------------------------------------

def last_summarized_conv_id() -> int:
    """Highest conversation id that has already been folded into a summary."""
    with get_connection() as conn:
        row = conn.execute("SELECT MAX(last_conv_id) AS m FROM summaries").fetchone()
    return int(row["m"]) if row and row["m"] is not None else 0


def conversations_after(conv_id: int, limit: int = 500) -> list[dict[str, Any]]:
    """Conversation turns newer than conv_id, oldest first (chronological)."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, timestamp, user_text, assistant_text, used_tools "
            "FROM conversations WHERE id > ? ORDER BY id ASC LIMIT ?",
            (conv_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def save_summary(
    summary: str,
    facts: str | None,
    kind: str,
    period_start: str | None,
    period_end: str | None,
    last_conv_id: int,
    conv_count: int,
) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO summaries "
            "(created_at, kind, period_start, period_end, last_conv_id, conv_count, summary, facts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now_iso(), kind, period_start, period_end, last_conv_id, conv_count, summary, facts),
        )
        return int(cur.lastrowid)


def recent_summaries(limit: int = 20) -> list[dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, created_at, kind, period_start, period_end, conv_count, summary, facts "
            "FROM summaries ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


# --- Handoff notes -----------------------------------------------------------

def save_handoff_note(
    current_project: str | None,
    stopped_at: str | None,
    next_action: str,
    blockers: str | None,
    note: str | None,
    source: str = "manual",
) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO handoff_notes "
            "(created_at, current_project, stopped_at, next_action, blockers, note, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now_iso(), current_project, stopped_at, next_action, blockers, note, source),
        )
        return int(cur.lastrowid)


def recent_handoff_notes(limit: int = 5) -> list[dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, created_at, current_project, stopped_at, next_action, blockers, note, source "
            "FROM handoff_notes ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


# --- Background jobs ---------------------------------------------------------

def create_job(
    job_type: str,
    input_json: str,
    *,
    session_id: str | None = None,
    request_id: str | None = None,
) -> int:
    if session_id is None or request_id is None:
        try:
            from . import request_context

            current_request, current_session = request_context.current_ids()
        except Exception:  # noqa: BLE001
            current_request, current_session = None, None
        request_id = request_id or current_request
        session_id = session_id or current_session
    ts = now_iso()
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO jobs (type, status, input_json, session_id, request_id, created_at, updated_at) "
            "VALUES (?, 'queued', ?, ?, ?, ?, ?)",
            (job_type, input_json, session_id, request_id, ts, ts),
        )
        return int(cur.lastrowid)


def claim_next_job() -> dict[str, Any] | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, type, input_json, session_id, request_id FROM jobs "
            "WHERE status = 'queued' AND type IN ('background_research','agent_followup') ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        claimed_at = now_iso()
        updated = conn.execute(
            "UPDATE jobs SET status = 'running', claimed_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'queued'",
            (claimed_at, claimed_at, row["id"]),
        ).rowcount
        if not updated:
            return None
        return dict(row)


def finish_job(job_id: int, result_text: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE jobs SET status = 'done', result_text = ?, error = NULL, updated_at = ? "
            "WHERE id = ?",
            (result_text, now_iso(), job_id),
        )


def fail_job(job_id: int, error: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE jobs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
            (error, now_iso(), job_id),
        )


def list_job_activity(limit: int = 30) -> list[dict[str, Any]]:
    """Bounded read-only job projection for Activity.

    Do not expose raw inputs, generated answers, exception strings or credentials.
    A status of running is a persisted claim, NOT proof of a live worker.
    Results stay available even if notification delivery was acknowledged.
    """
    limit = max(1, min(int(limit), 100))
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, type, status, session_id, request_id, created_at, "
            "updated_at, claimed_at, delivered FROM jobs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def undelivered_jobs(limit: int = 10, session_id: str | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    with get_connection() as conn:
        if session_id:
            rows = conn.execute(
                "SELECT id, type, status, result_text, error, session_id, request_id, created_at, updated_at "
                "FROM jobs WHERE delivered = 0 AND session_id = ? AND status IN ('done', 'failed') "
                "ORDER BY id ASC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, type, status, result_text, error, session_id, request_id, created_at, updated_at "
                "FROM jobs WHERE delivered = 0 AND status IN ('done', 'failed') "
                "ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


def mark_jobs_delivered(job_ids: list[int], session_id: str | None = None) -> None:
    if not job_ids:
        return
    placeholders = ",".join("?" for _ in job_ids)
    delivered_at = now_iso()
    with get_connection() as conn:
        if session_id:
            conn.execute(
                f"UPDATE jobs SET delivered = 1, delivered_at = ?, updated_at = ? "
                f"WHERE session_id = ? AND id IN ({placeholders})",
                [delivered_at, delivered_at, session_id, *job_ids],
            )
        else:
            conn.execute(
                f"UPDATE jobs SET delivered = 1, delivered_at = ?, updated_at = ? WHERE id IN ({placeholders})",
                [delivered_at, delivered_at, *job_ids],
            )


def is_discord_admin(user_id: str) -> bool:
    """Return True if the Discord user ID is registered as a PETIT admin."""
    if not user_id:
        return False
    try:
        with get_connection() as conn:
            row = conn.execute("SELECT 1 FROM discord_admins WHERE user_id = ?", (user_id,)).fetchone()
            return row is not None
    except sqlite3.OperationalError:
        return False


def add_discord_admin(user_id: str, added_by: str) -> bool:
    """Register a Discord user ID as a PETIT admin. Returns True if newly added."""
    now = now_iso()
    with write_transaction() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS discord_admins (user_id TEXT PRIMARY KEY, added_by TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO discord_admins(user_id, added_by, created_at) VALUES(?, ?, ?)",
            (user_id, added_by, now),
        )
        return cur.rowcount > 0


def remove_discord_admin(user_id: str) -> bool:
    """Remove a Discord user ID from PETIT admins. Returns True if removed."""
    with write_transaction() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS discord_admins (user_id TEXT PRIMARY KEY, added_by TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        cur = conn.execute("DELETE FROM discord_admins WHERE user_id = ?", (user_id,))
        return cur.rowcount > 0


def list_discord_admins() -> list[dict[str, Any]]:
    """List registered Discord admin user IDs."""
    try:
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT user_id, added_by, created_at FROM discord_admins ORDER BY created_at ASC, user_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
