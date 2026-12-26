"""Durable, approved CLI coding jobs over isolated local repository copies."""
from __future__ import annotations

import ast
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from urllib.parse import quote
from uuid import uuid4

from . import (config, db, display_power, setup_store as settings, project_workspaces, brain_priority, coding_agents,
               development_models, development_pc, development_roots)

log = logging.getLogger(__name__)

_lock = threading.RLock()
_stop = threading.Event()
_wakeup = threading.Event()
_reload_pending = threading.Event()
_worker = None
_job_threads: set[threading.Thread] = set()
TERMINAL = {"completed", "failed", "cancelled", "interrupted", "ready_for_review", "merged_for_review", "checks_failed"}
REVIEWABLE_STATUSES = {"ready_for_review", "merged_for_review", "checks_failed", "interrupted"}
PR_SYNC_INTERVAL_SECONDS = 60.0
# Research jobs (#602): read-only investigation delegated via
# delegate_coding_task(research=true). They run in an isolated clone of
# HEAD, never create a branch, skip static checks and finish as
# "completed" with only the summary collected.
RESEARCH_GOAL_PREFIX = (
    "【調査専用ジョブ】このジョブは読み取り専用の調査です。ファイルの作成・変更・削除、"
    "commit、ブランチ作成は一切しないでください。コードと資料を読み、調査結果を日本語の要約で報告してください。\n\n"
)
_is_reserved = getattr(os.path, "isreserved", lambda value: Path(value).is_reserved())
# States the owner has to act on or look at. The owner's own cancel and review completion are not announced.
NOTICES = {
    "waiting_approval": "開発ジョブの確認が必要です",
    "ready_for_review": "開発ジョブ: レビュー待ち",
    "merged_for_review": "開発ジョブ: マージ済み・レビュー待ち",
    "checks_failed": "開発ジョブ: チェック失敗",
    "failed": "開発ジョブ: 失敗",
    "interrupted": "開発ジョブ: Core停止で中断",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS coding_jobs (
 id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, input_hash TEXT NOT NULL, task_id INTEGER,
 project_id TEXT, repository TEXT NOT NULL, base_commit TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
 goal TEXT NOT NULL, status TEXT NOT NULL, workspace TEXT, branch TEXT, summary TEXT NOT NULL DEFAULT '',
 checks_json TEXT NOT NULL DEFAULT '{}', error TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
 review_note TEXT NOT NULL DEFAULT '', reviewed_by TEXT NOT NULL DEFAULT '', reviewed_at TEXT,
 pre_review_summary TEXT NOT NULL DEFAULT '', pre_review_action TEXT NOT NULL DEFAULT '',
 pre_review_by TEXT NOT NULL DEFAULT '', pre_review_at TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coding_job_events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, kind TEXT NOT NULL,
 detail TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coding_job_routes (
 job_id TEXT PRIMARY KEY REFERENCES coding_jobs(id), thread_id TEXT, turn_id TEXT,
 mode TEXT NOT NULL, selection_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS coding_job_routes_turn ON coding_job_routes(turn_id) WHERE turn_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS coding_job_routes_thread ON coding_job_routes(thread_id);
CREATE TABLE IF NOT EXISTS coding_job_discord_targets (
 job_id TEXT PRIMARY KEY REFERENCES coding_jobs(id),
 dev_thread_id TEXT NOT NULL,
 channel_id TEXT NOT NULL,
 guild_id TEXT,
 author_id TEXT NOT NULL,
 conversation_thread_id TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coding_job_discord_notices (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 job_id TEXT NOT NULL REFERENCES coding_jobs(id),
 dev_thread_id TEXT NOT NULL,
 channel_id TEXT NOT NULL,
 guild_id TEXT,
 author_id TEXT NOT NULL,
 conversation_thread_id TEXT NOT NULL,
 job_status TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending',
 error TEXT,
 created_at TEXT NOT NULL,
 claimed_at TEXT,
 sent_at TEXT,
 UNIQUE(job_id, job_status)
);
CREATE INDEX IF NOT EXISTS idx_coding_job_discord_notices_pending ON coding_job_discord_notices(status, id);
"""
# The CLI's own session ID for a job. It is only meaningful together with that job's workspace.
SESSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS coding_job_sessions (
 job_id TEXT PRIMARY KEY REFERENCES coding_jobs(id), session_id TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""
# The checkout's HEAD when a Git job stopped. Commits between a job's base and this are the job's own.
HEAD_SCHEMA = """
CREATE TABLE IF NOT EXISTS coding_job_heads (
 job_id TEXT PRIMARY KEY REFERENCES coding_jobs(id), end_commit TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""


def _migrate_task_id_nullable(connection):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_jobs'").fetchone():
        return
    info = connection.execute("PRAGMA table_info(coding_jobs)").fetchall()
    task_id_info = [col for col in info if col[1] == "task_id"]
    if task_id_info and task_id_info[0][3] == 1:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("""
        CREATE TABLE coding_jobs_temp (
         id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, input_hash TEXT NOT NULL, task_id INTEGER,
         project_id TEXT, repository TEXT NOT NULL, base_commit TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
         goal TEXT NOT NULL, status TEXT NOT NULL, workspace TEXT, branch TEXT, summary TEXT NOT NULL DEFAULT '',
         checks_json TEXT NOT NULL DEFAULT '{}', error TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
         created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
        """)
        connection.execute("""
        INSERT INTO coding_jobs_temp SELECT id, request_id, input_hash, task_id, project_id, repository, base_commit, provider, model, goal, status, workspace, branch, summary, checks_json, error, cancel_requested, created_at, updated_at FROM coding_jobs
        """)
        connection.execute("DROP TABLE coding_jobs")
        connection.execute("ALTER TABLE coding_jobs_temp RENAME TO coding_jobs")
        connection.execute("PRAGMA foreign_keys = ON")


def _ensure_review_columns(connection) -> None:
    db._ensure_columns(
        connection,
        "coding_jobs",
        {
            "review_note": "TEXT NOT NULL DEFAULT ''",
            "reviewed_by": "TEXT NOT NULL DEFAULT ''",
            "reviewed_at": "TEXT",
        },
    )


def _ensure_pre_review_columns(connection) -> None:
    db._ensure_columns(
        connection,
        "coding_jobs",
        {
            "pre_review_summary": "TEXT NOT NULL DEFAULT ''",
            "pre_review_action": "TEXT NOT NULL DEFAULT ''",
            "pre_review_by": "TEXT NOT NULL DEFAULT ''",
            "pre_review_at": "TEXT",
        },
    )


def ensure_schema():
    with _lock, db.get_connection() as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='coding_pc_actions'").fetchone():
            _migrate_task_id_nullable(connection)
            _ensure_review_columns(connection)
            _ensure_pre_review_columns(connection)
            connection.execute(SESSION_SCHEMA)
            connection.execute(HEAD_SCHEMA)
            development_pc.ensure_schema(connection)
            return
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='coding_jobs'").fetchone():
            connection.executescript(SCHEMA + SESSION_SCHEMA + HEAD_SCHEMA)
            development_pc.ensure_schema(connection)
            _migrate_task_id_nullable(connection)
            _ensure_review_columns(connection)
            _ensure_pre_review_columns(connection)
            return
        if db._transaction.get() is not None:
            raise ValueError("開発タスク画面を開いて初期化してください。")
        backup = Path(str(config.DB_PATH) + ".before-coding-jobs.bak")
        if not backup.exists():
            with closing(sqlite3.connect(backup)) as destination:
                connection.backup(destination)
                if destination.execute("PRAGMA quick_check").fetchone()[0] != "ok":raise ValueError("backup_check_failed")
        connection.executescript(SCHEMA + SESSION_SCHEMA + HEAD_SCHEMA + development_pc.ACTION_SCHEMA)
        _migrate_task_id_nullable(connection)
        _ensure_review_columns(connection)
        _ensure_pre_review_columns(connection)


class GitCommandError(ValueError):
    def __init__(self, returncode, output=""):
        super().__init__("Git操作に失敗しました。リポジトリと開始コミットを確認してください。")
        self.returncode = returncode
        self.output = output


def git(root, *args):
    from .antigravity_cli_brain import environment
    command = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(root)]
    env = {**environment(), "GIT_TERMINAL_PROMPT": "0"}
    options = {"capture_output": True, "timeout": 45}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    # Read the user's line-ending setting without enabling their Git drivers or hooks.
    if "diff" in args:
        configured = subprocess.run([*command, "config", "--get", "core.autocrlf"], env=env, **options)
        autocrlf = configured.stdout.strip().lower()
        if configured.returncode == 0 and autocrlf in {b"true", b"false", b"input"}:
            command += ["-c", f"core.autocrlf={autocrlf.decode('ascii')}"]
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run([*command, *args], env=env, **options)
    if result.returncode:
        raise GitCommandError(result.returncode, result.stdout.decode("utf-8", "replace"))
    return result.stdout.decode("utf-8", "replace")


def validate_repository(path):
    root = project_workspaces._safe_root(Path(path))
    if root == root.parent or "_private" in {p.casefold() for p in root.parts}:raise ValueError("invalid_repository")
    if Path(git(root, "rev-parse", "--show-toplevel").strip()).resolve() != root:raise ValueError("Gitルートを指定してください。")
    return root


def extra_folders(repository_path):
    result = []
    for path in development_roots.extra_folders(repository_path):
        entry = {"path": path, "name": Path(path).name}
        try:
            root = project_workspaces._safe_root(Path(path))
            development_pc.host_path(str(root), directory=True)
            entry.update(path=str(root), name=root.name)
        except (ValueError, OSError):
            entry["error"] = "フォルダを参照できません。"
        result.append(entry)
    return result


def valid_extra_paths(repository_path):
    if not repository_path:
        return []
    repo_key = os.path.normcase(str(Path(repository_path).expanduser().absolute()))
    paths = []
    for entry in extra_folders(repository_path):
        if entry.get("error"):
            continue
        if os.path.normcase(entry["path"]) == repo_key:
            continue
        paths.append(entry["path"])
    return paths


def roots():
    result = []
    for path, source in development_roots.configured():
        entry = {"path": path, "name": Path(path).name, "source": source, "mode": "folder"}
        try:
            root = project_workspaces._safe_root(Path(path))
            entry.update(path=str(root), name=root.name)
            if is_git_root(root):
                entry.update(mode="git", head=git(root, "rev-parse", "HEAD").strip())
        except (ValueError, OSError, subprocess.SubprocessError):
            entry["error"] = "フォルダまたは開始コミットを参照できません。"
        entry["extra_folders"] = extra_folders(entry["path"])
        result.append(entry)
    return result


def is_git_root(root):
    return (root / ".git").exists() and validate_repository(root) == root


def require_repository(path):
    raw = str(path or "").strip()
    for configured, _ in development_roots.configured():
        if raw == Path(configured).name or os.path.normcase(raw) == os.path.normcase(configured):
            path = configured
            break
    root = project_workspaces._safe_root(Path(path))
    allowed = []
    for configured, _ in development_roots.configured():
        try:allowed.append(os.path.normcase(str(project_workspaces._safe_root(Path(configured)))))
        except (ValueError, OSError):continue
    if os.path.normcase(str(root)) not in allowed:raise ValueError("開発用に登録されたフォルダを指定してください。")
    return root


def event(job_id, kind, detail=""):
    with db.get_connection() as connection:
        connection.execute("INSERT INTO coding_job_events(job_id,kind,detail,created_at) VALUES(?,?,?,?)",
            (job_id, kind, detail[:2000], db.now_iso()))


def progress_snapshot(job_id, after=None):
    """Project phase names only. Job details and Tool output stay off the stream."""
    with db.get_connection() as connection:
        job = connection.execute("SELECT status FROM coding_jobs WHERE id=?", (job_id,)).fetchone()
        if job is None:
            return None
        if after is None:
            events = connection.execute(
                "SELECT seq, kind FROM coding_job_events WHERE job_id=? ORDER BY seq DESC LIMIT 1", (job_id,)
            ).fetchall()
        else:
            events = connection.execute(
                "SELECT seq, kind FROM coding_job_events WHERE job_id=? AND seq>? ORDER BY seq LIMIT 80",
                (job_id, after),
            ).fetchall()
    return job["status"], [(row["seq"], row["kind"]) for row in events]


def get_review_category(job):
    status = job["status"]
    if status not in REVIEWABLE_STATUSES:
        return None
    if status == "merged_for_review":
        return "merged"
    if (status == "ready_for_review" and not job["pr"]
            and job["pre_review_action"] == "close_ok"):
        return "report"
    return "decision"


def is_review_stale(job):
    if job["status"] not in REVIEWABLE_STATUSES:
        return False
    try:
        updated = datetime.fromisoformat(job["updated_at"])
    except (TypeError, ValueError):
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - updated >= timedelta(days=3)


def get(job_id):
    ensure_schema()
    with db.get_connection() as connection:
        row = connection.execute("SELECT * FROM coding_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:raise ValueError("開発タスクが見つかりません。")
        result = dict(row)
        result["checks"] = json.loads(result.pop("checks_json"))
        result["events"] = [dict(x) for x in connection.execute(
            "SELECT seq,kind,detail,created_at FROM coding_job_events WHERE job_id=? ORDER BY seq DESC LIMIT 80", (job_id,))][::-1]
        route = connection.execute("SELECT * FROM coding_job_routes WHERE job_id=?", (job_id,)).fetchone()
        if route:
            result.update(mode=route["mode"], selection=json.loads(route["selection_json"]))
            if route["thread_id"]:
                result["thread_id"] = route["thread_id"]
            if route["mode"] == "pc":
                result["actions"] = development_pc.actions(connection, job_id)
    result["tests"] = result["checks"].get("tests", "not_run")
    result["host_acceptance"] = "not_verified"
    pr = result["checks"].get("pr")
    result["pr"] = pr if isinstance(pr, dict) else None
    result["merge_ready"] = bool(isinstance(pr, dict) and pr.get("merge_ready"))
    result["review_category"] = get_review_category(result)
    result["review_stale"] = is_review_stale(result)
    return result


def activity_summary(limit=30):
    """Read-only status projection for Activity without exposing goals or paths.

    Do not initialize the coding schema when merely opening the dashboard;
    showing an uninitialized state must not create a DB backup.
    """
    limit = max(1, min(int(limit), 100))
    with db.get_connection() as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_jobs'"
        ).fetchone():
            return {"initialized": False, "jobs": []}
        rows = connection.execute(
            "SELECT id, task_id, project_id, provider, status, "
            "created_at, updated_at FROM coding_jobs ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"initialized": True, "jobs": [dict(row) for row in rows]}


def active_execution_counts() -> dict[str, int]:
    """Jobs occupying the coding execution system, counted by status.

    ``running`` jobs are marked ``interrupted`` by a Core restart and
    are never re-run automatically (see ``start``), and ``queued`` jobs
    that are not cancel-requested are committed to the dispatcher, which
    claims them in order — a restart would race the claim. Decision-
    waiting states (``proposed``, ``waiting_approval``,
    ``ready_for_review``, ``merged_for_review``, ``checks_failed``) run nothing and survive a
    restart untouched, so they do not count. Like ``activity_summary``,
    an uninitialized database counts as zero instead of initializing.
    """
    counts = {"queued": 0, "running": 0}
    with db.get_connection() as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_jobs'"
        ).fetchone():
            return counts
        rows = connection.execute(
            "SELECT status, COUNT(*) AS n FROM coding_jobs "
            "WHERE status IN ('running', 'merging') OR (status='queued' AND cancel_requested=0) "
            "GROUP BY status"
        ).fetchall()
    for row in rows:
        key = "running" if row["status"] == "merging" else row["status"]
        counts[key] += int(row["n"])
    return counts


JOB_LIST_LIMIT = 50


def list_jobs(thread_id=None):
    ensure_schema()
    with db.get_connection() as connection:
        if thread_id is None:
            ids = [r[0] for r in connection.execute(
                "SELECT id FROM coding_jobs ORDER BY created_at DESC LIMIT ?", (JOB_LIST_LIMIT,))]
        else:
            ids = [r[0] for r in connection.execute(
                "SELECT job_id FROM coding_job_routes WHERE thread_id=? ORDER BY rowid DESC LIMIT ?",
                (thread_id, JOB_LIST_LIMIT))]
    return [get(x) for x in ids]


def create(request_id, repository, goal, provider, *, approved=False, task_id=None, project_id=None, base_commit=None, thread_id=None, turn_id=None, research=False, agent_job=False):
    ensure_schema()
    if provider not in {"codex", "antigravity_cli", "claude_code"}:raise ValueError("開発用CLIを選択してください。")
    if not goal.strip() or len(goal) > 8000:raise ValueError("開発目的を1〜8000文字で指定してください。")
    root = validate_repository(require_repository(repository))
    payload = json.dumps([str(root), goal, provider, task_id, project_id, base_commit, thread_id, turn_id, bool(research)], ensure_ascii=False)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    with db.write_transaction() as connection:
        previous = connection.execute("SELECT id,input_hash FROM coding_jobs WHERE request_id=?", (request_id,)).fetchone()
        if previous:
            if previous["input_hash"] != digest:raise ValueError("同じ依頼IDに異なる入力は指定できません。")
            return {"job_id": previous["id"], "reused": True}
        data = settings.load()
        if not brain_priority.permitted(provider, data) or not brain_priority.target(provider)["configured"]:
            raise ValueError("選択したCLIを初期設定で接続してください。")
        if task_id is not None and not connection.execute("SELECT 1 FROM tasks_cache WHERE id=?", (task_id,)).fetchone():
            raise ValueError("対象Task IDが見つかりません。")
        if project_id:
            from . import project_continuity
            if project_continuity.get_project(project_id) is None:raise ValueError("対象Project IDが見つかりません。")
        job_id, now = uuid4().hex, db.now_iso()
        head = git(root, "rev-parse", "HEAD").strip()
        if base_commit is not None and base_commit != head:raise ValueError("開始コミットが変わりました。対象を更新してください。")
        _, resolved_model, model_selection = development_models.default_for_provider(provider)
        connection.execute("INSERT INTO coding_jobs(id,request_id,input_hash,task_id,project_id,repository,base_commit,provider,model,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, request_id, digest, task_id, project_id, str(root), head, provider,
             resolved_model, goal, "queued" if approved else "proposed", now, now))
        selection = {"provider": provider, "direct": approved, **model_selection}
        if research:
            # The research flag rides in the route selection (the job's
            # option record); run_job reads it from there.
            selection["research"] = True
        if agent_job:
            # Record external-agent origin on the job selection.
            selection["agent_job"] = True
        if thread_id or research:
            connection.execute("INSERT INTO coding_job_routes VALUES(?,?,?,?,?)",
                               (job_id, thread_id, turn_id, "git", json.dumps(selection, ensure_ascii=False)))
    event(job_id, "queued" if approved else "proposed", "元checkoutの未コミット変更を含めず、HEADの専用コピーで作業します。")
    if thread_id:
        from . import development_threads
        try:
            development_threads.register_conversation_thread(
                thread_id,
                str(root),
                title="" if agent_job else goal[:120],
            )
        except Exception as exc:
            log.warning("Failed to register develop thread for thread_id=%s: %s", thread_id, exc)
        if agent_job:
            from . import thread_titles
            try:
                thread_titles.schedule_if_empty(thread_id, goal)
            except Exception as exc:
                log.warning("Failed to schedule thread title for thread_id=%s: %s", thread_id, exc)
    return {"job_id": job_id, "task_id": task_id, "created": True, "started": approved, "status": "queued" if approved else "proposed", "research": bool(research)}


def _latest_thread_selection(thread_id):
    """Return (model_key, effort) from the most recent job in the thread, if any."""
    if not thread_id:
        return None, None
    with db.get_connection() as connection:
        row = connection.execute(
            "SELECT j.provider, j.model, r.selection_json "
            "FROM coding_jobs j JOIN coding_job_routes r ON r.job_id=j.id "
            "WHERE r.thread_id=? ORDER BY j.created_at DESC, j.rowid DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
    if not row:
        return None, None
    try:
        selection = json.loads(row["selection_json"] or "{}")
    except ValueError:
        selection = {}
    if not isinstance(selection, dict):
        selection = {}
    model_key = selection.get("model_key")
    if model_key not in development_models.MODELS:
        model_key = development_models.infer_model_key(row["provider"], row["model"])
    effort = selection.get("effort")
    if effort not in development_models.EFFORTS:
        effort = None
    return model_key, effort


def create_development(request_id, repository, goal, model_key="auto", effort=None, lightweight=False,
                       *, direct=False, thread_id=None, turn_id=None, discord_target: dict | None = None, agent_job=False):
    ensure_schema()
    goal = goal.strip()
    if not goal or len(goal) > 8000:
        raise ValueError("開発目的を1〜8000文字で指定してください。")
    request_id = "develop:" + request_id
    digest = hashlib.sha256(json.dumps(
        [repository, goal, model_key, effort, lightweight, direct, thread_id, turn_id], ensure_ascii=False
    ).encode()).hexdigest()

    def previous(connection):
        row = connection.execute("SELECT id,input_hash FROM coding_jobs WHERE request_id=?", (request_id,)).fetchone()
        if row and row["input_hash"] != digest:
            raise ValueError("同じ依頼IDに異なる入力は指定できません。")
        return row["id"] if row else None

    with db.get_connection() as connection:
        existing = previous(connection)
    if existing:
        return get(existing)
    root = require_repository(repository) if repository else None
    mode = "git" if root and is_git_root(root) else "pc"
    if root and mode == "pc":
        development_pc.host_path(str(root), directory=True)
    head = git(root, "rev-parse", "HEAD").strip() if mode == "git" else ""
    preferred_model_key = None
    inherited_effort = None
    if thread_id and (model_key == "auto" or effort is None):
        preferred_model_key, inherited_effort = _latest_thread_selection(thread_id)
    resolved_effort = effort if effort is not None else (inherited_effort or "medium")
    provider, model, selection = development_models.select(
        model_key,
        resolved_effort,
        lightweight,
        preferred_model_key=preferred_model_key if model_key == "auto" else None,
    )
    if agent_job:
        # Record external-agent origin on the job selection.
        selection["agent_job"] = True
    job_id, now = uuid4().hex, db.now_iso()
    status = "queued" if direct else "proposed"
    with db.write_transaction() as connection:
        existing = previous(connection)
        if existing:
            return get(existing)
        connection.execute(
            "INSERT INTO coding_jobs(id,request_id,input_hash,task_id,repository,base_commit,provider,model,goal,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, request_id, digest, None, str(root) if root else "", head, provider, model, goal, status, now, now))
        connection.execute("INSERT INTO coding_job_routes VALUES(?,?,?,?,?)",
                           (job_id, thread_id, turn_id, mode, json.dumps(selection, ensure_ascii=False)))
        if discord_target and discord_target.get("channel_id"):
            connection.execute(
                "INSERT OR IGNORE INTO coding_job_discord_targets"
                "(job_id,dev_thread_id,channel_id,guild_id,author_id,conversation_thread_id,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    job_id,
                    str(thread_id or ""),
                    str(discord_target["channel_id"]),
                    str(discord_target["guild_id"]) if discord_target.get("guild_id") else None,
                    str(discord_target.get("author_id") or ""),
                    str(discord_target.get("conversation_thread_id") or ""),
                    now,
                ),
            )
        event(job_id, status)
    if thread_id:
        from . import development_threads
        try:
            development_threads.register_conversation_thread(
                thread_id,
                str(root) if root else (repository or ""),
                title="" if (direct or agent_job) else goal[:120],
            )
        except Exception as exc:
            log.warning("Failed to register develop thread for thread_id=%s: %s", thread_id, exc)
        if direct or agent_job:
            from . import thread_titles
            try:
                thread_titles.schedule_if_empty(thread_id, goal)
            except Exception as exc:
                log.warning("Failed to schedule thread title for thread_id=%s: %s", thread_id, exc)
    return get(job_id)


def turn_job(request_id):
    with db.get_connection() as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='coding_job_routes'").fetchone():
            return None
        row = connection.execute("SELECT job_id FROM coding_job_routes WHERE turn_id=?", (request_id,)).fetchone()
    return row[0] if row else None


def approve(job_id):
    job = get(job_id)
    if job["status"] != "proposed":
        return job
    root = require_repository(job["repository"]) if job["repository"] else None
    if job.get("mode") != "pc" and git(root, "rev-parse", "HEAD").strip() != job["base_commit"]:
        raise ValueError("開始コミットが変わりました。新しい依頼で確認してください。")
    with db.get_connection() as connection:
        connection.execute("UPDATE coding_jobs SET status='queued',updated_at=? WHERE id=? AND status='proposed' AND cancel_requested=0", (db.now_iso(), job_id))
    return get(job_id)


class JobConflictError(Exception):
    """Raised when a job can no longer be edited in its current state."""


def cancel(job_id):
    get(job_id)
    with db.write_transaction() as connection:
        connection.execute("UPDATE coding_jobs SET cancel_requested=1,status=CASE WHEN status IN ('proposed','queued','waiting_approval') THEN 'cancelled' ELSE status END,updated_at=? WHERE id=?", (db.now_iso(), job_id))
        connection.execute("UPDATE coding_pc_actions SET status='rejected' WHERE job_id=? AND status='proposed'", (job_id,))
    return {"job_id": job_id, "cancel_requested": True}


def update_goal(job_id: str, goal: str) -> dict:
    """Update the goal of a queued coding job before execution starts."""
    cleaned = str(goal or "").strip()
    if not cleaned or len(cleaned) > 8000:
        raise ValueError("開発目的を1〜8000文字で指定してください。")
    ensure_schema()
    now = db.now_iso()
    with _lock, db.write_transaction() as connection:
        cursor = connection.execute(
            "UPDATE coding_jobs SET goal=?, updated_at=? WHERE id=? AND status='queued' AND cancel_requested=0",
            (cleaned, now, job_id),
        )
        if cursor.rowcount == 0:
            row = connection.execute(
                "SELECT status, cancel_requested FROM coding_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if not row:
                raise ValueError("開発タスクが見つかりません。")
            if row["cancel_requested"] or row["status"] == "cancelled":
                raise JobConflictError("取消済みのジョブは編集できません。")
            if row["status"] == "running":
                raise JobConflictError("すでに実行が始まっているため編集できません。")
            raise JobConflictError("順番待ちのジョブだけ編集できます。")
    return get(job_id)


def wait_for_job(job_id: str, *, timeout: float = 540.0, poll_interval: float = 0.5, should_cancel=None) -> dict:
    """Poll until a direct development job leaves active states or times out."""
    active = {"proposed", "queued", "running"}
    deadline = time.monotonic() + timeout
    while True:
        job = get(job_id)
        if job["status"] not in active:
            return job
        if should_cancel and should_cancel():
            cancel(job_id)
            raise InterruptedError("取消要求を受け付けました。")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return job
        time.sleep(min(poll_interval, remaining))


_PR_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")
CI_MERGE_POLL_SECONDS = 10.0
CI_MERGE_TIMEOUT_SECONDS = 1800.0


def _gh_env() -> dict[str, str]:
    from .antigravity_cli_brain import environment
    env = {**environment(), "GIT_TERMINAL_PROMPT": "0"}
    if os.environ.get("GH_CONFIG_DIR"):
        env["GH_CONFIG_DIR"] = os.environ["GH_CONFIG_DIR"]
    return env


def _gh(workspace, *args: str, timeout: float = 30.0) -> str:
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("GitHub CLI（gh）が見つかりません。PC で gh をインストールしてログインしてください。")
    options: dict = {
        "cwd": str(workspace),
        "env": _gh_env(),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run([gh, *args], **options)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(detail[-400:] if detail else f"gh コマンドが失敗しました（exit={proc.returncode}）。")
    return proc.stdout


def _has_github_origin(workspace) -> bool:
    try:
        origin = git(workspace, "remote", "get-url", "origin").strip()
    except (GitCommandError, OSError, ValueError):
        return False
    return "github.com" in origin.lower()


def detect_pr_status(
    workspace,
    summary: str = "",
    *,
    pr_target: str | int | None = None,
    branch: str = "",
) -> dict | None:
    """Detect an open or merged GitHub PR for the job workspace, branch, or summary URL."""
    if not workspace or not shutil.which("gh"):
        return None
    path = Path(workspace)
    if not path.exists() or not _has_github_origin(path):
        return None
    targets: list[str | None] = []
    if pr_target is not None and str(pr_target).strip():
        targets.append(str(pr_target).strip())
    if branch and branch.strip():
        targets.append(branch.strip())
    targets.append(None)
    urls = _PR_URL_RE.findall(summary or "")
    if urls:
        targets.append(urls[-1])
    seen: set[str | None] = set()
    unique_targets: list[str | None] = []
    for t in targets:
        if t not in seen:
            seen.add(t)
            unique_targets.append(t)
    for target in unique_targets:
        args = ["pr", "view"]
        if target:
            args.append(target)
        args.extend(["--json", "number,url,state,headRefName,baseRefName,isDraft,mergedAt"])
        try:
            raw = _gh(path, *args, timeout=20.0)
            data = json.loads(raw)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        state = str(data.get("state") or "").upper()
        head_ref = str(data.get("headRefName") or "")
        base_ref = str(data.get("baseRefName") or "")
        if state not in {"OPEN", "MERGED"} or not data.get("url") or not data.get("number"):
            continue
        if head_ref and base_ref and head_ref == base_ref:
            continue
        info: dict = {
            "number": int(data["number"]),
            "url": str(data["url"]),
            "state": state,
            "head_ref": head_ref,
            "base_ref": base_ref,
            "is_draft": bool(data.get("isDraft")) if state == "OPEN" else False,
            "merge_ready": state == "OPEN",
        }
        if state == "MERGED" and data.get("mergedAt"):
            info["merged_at"] = str(data["mergedAt"])
        return info
    return None


def detect_open_pr(workspace, summary: str = "") -> dict | None:
    """Detect an open GitHub PR for the job workspace or summary URL."""
    info = detect_pr_status(workspace, summary)
    if info and info.get("state") == "OPEN":
        return info
    return None


def mark_task_done(job: dict) -> None:
    if job.get("task_id"):
        with db.get_connection() as connection:
            connection.execute(
                "UPDATE tasks_cache SET status='done',done_date=?,updated_at=? WHERE id=? AND source='local' AND external_id=?",
                (db.now_iso(), db.now_iso(), job["task_id"], "petit-coding:" + job["id"]),
            )


def mark_pr_merged(job_id: str, pr: dict) -> dict:
    """Transition a review-pending/failed/interrupted job to merged_for_review without closing it."""
    job = get(job_id)
    if job["status"] not in {"ready_for_review", "checks_failed", "interrupted"}:
        return job
    checks_data = {**job["checks"], "tests": job["tests"]}
    merged_pr = {**(pr or {}), "state": "MERGED", "merge_ready": False}
    merged_pr.pop("merge_error", None)
    checks_data["pr"] = merged_pr
    with db.write_transaction() as connection:
        cursor = connection.execute(
            "UPDATE coding_jobs SET status='merged_for_review', cancel_requested=0, checks_json=?, updated_at=? "
            "WHERE id=? AND status IN ('ready_for_review', 'checks_failed', 'interrupted')",
            (json.dumps(checks_data, ensure_ascii=False), db.now_iso(), job_id),
        )
        if cursor.rowcount != 1:
            return get(job_id)
    event(job_id, "pr_merged", str(merged_pr.get("url") or ""))
    event(job_id, "merged_for_review", str(merged_pr.get("url") or ""))
    notify(job_id, "merged_for_review")
    return get(job_id)


def sync_job_pr(job_id: str) -> dict:
    """Check GitHub PR state for a single unclosed job and move to merged_for_review if merged."""
    job = get(job_id)
    if job["status"] not in {"ready_for_review", "checks_failed", "interrupted"}:
        return job
    workspace = job.get("workspace") or job.get("repository")
    pr = job.get("pr") or {}
    pr_target = pr.get("number") or pr.get("url")
    detected = detect_pr_status(
        workspace,
        job.get("summary") or "",
        pr_target=pr_target,
        branch=job.get("branch") or "",
    )
    if detected and detected.get("state") == "MERGED":
        return mark_pr_merged(job_id, detected)
    return job


def sync_merged_prs(limit: int = 50) -> list[str]:
    """Scan recent unclosed jobs and mark those whose PR has been merged as merged_for_review."""
    if not shutil.which("gh"):
        return []
    with db.get_connection() as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_jobs'"
        ).fetchone():
            return []
        rows = connection.execute(
            "SELECT id FROM coding_jobs "
            "WHERE status IN ('ready_for_review', 'checks_failed', 'interrupted') "
            "ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        ).fetchall()
    transitioned: list[str] = []
    for row in rows:
        try:
            updated = sync_job_pr(row["id"])
            if updated["status"] == "merged_for_review":
                transitioned.append(row["id"])
        except Exception:
            log.debug("Failed to sync PR status for job=%s", row["id"], exc_info=True)
    return transitioned


def save_pre_review(job_id: str, *, summary: str, action: str, reviewer: str) -> dict:
    summary = summary.strip()
    if not summary:
        raise ValueError("事前レビューの要約を入力してください。")
    ensure_schema()
    with db.write_transaction() as connection:
        cursor = connection.execute(
            "UPDATE coding_jobs SET pre_review_summary=?, pre_review_action=?, "
            "pre_review_by=?, pre_review_at=? "
            "WHERE id=? AND status IN ('ready_for_review', 'merged_for_review', 'checks_failed', 'interrupted')",
            (summary, action, reviewer, db.now_iso(), job_id),
        )
        if cursor.rowcount != 1:
            raise JobConflictError("レビュー待ちのジョブに事前レビューを添付できます。")
    return get(job_id)


def complete_job(job_id: str, *, reason: str = "", reviewed_by: str = "") -> dict:
    job = get(job_id)
    if job["status"] not in REVIEWABLE_STATUSES:
        raise JobConflictError("レビュー待ち・チェック失敗・中断のタスクだけレビュー完了にできます。")
    note = str(reason or "").strip()[:1000]
    reviewer = str(reviewed_by or "").strip()[:200] or "admin"
    reviewed_at = db.now_iso()
    validation = {**job["checks"], "tests": job["tests"]}
    with db.write_transaction() as connection:
        cursor = connection.execute(
            "UPDATE coding_jobs SET status='completed', checks_json=?, review_note=?, reviewed_by=?, reviewed_at=?, updated_at=? "
            "WHERE id=? AND status IN ('ready_for_review', 'merged_for_review', 'checks_failed', 'interrupted')",
            (json.dumps(validation, ensure_ascii=False), note, reviewer, reviewed_at, reviewed_at, job_id),
        )
        if cursor.rowcount != 1:
            raise JobConflictError("タスクの状態が変更されたためレビュー完了にできません。")
    detail = f"by={reviewer}" + (f" / {note}" if note else "")
    event(job_id, "completed", detail)
    mark_task_done(job)
    notify(job_id, "completed")
    return get(job_id)


def _restore_review_after_merge_error(job_id: str, pr: dict, message: str) -> None:
    job = get(job_id)
    checks_data = {**job["checks"], "tests": job["tests"]}
    updated_pr = {**(pr or {}), "merge_error": message[:400]}
    checks_data["pr"] = updated_pr
    with db.write_transaction() as connection:
        connection.execute(
            "UPDATE coding_jobs SET status='ready_for_review', cancel_requested=0, error=?, checks_json=?, updated_at=? WHERE id=?",
            (message[:1000], json.dumps(checks_data, ensure_ascii=False), db.now_iso(), job_id),
        )
    event(job_id, "pr_merge_failed", message[:400])
    if not str(message or "").startswith("CI確認・マージを中断"):
        _notify_merge_result(job_id, merged=False, detail=message)


def _complete_merged_job(job_id: str, pr: dict) -> None:
    job = get(job_id)
    checks_data = {**job["checks"], "tests": job["tests"]}
    merged_pr = {**(pr or {}), "state": "MERGED", "merge_ready": False}
    merged_pr.pop("merge_error", None)
    checks_data["pr"] = merged_pr
    event(job_id, "pr_merged", str(merged_pr.get("url") or ""))
    # Clear cancel_requested so finish() does not convert to cancelled, and complete directly without ready_for_review.
    with db.write_transaction() as connection:
        connection.execute("UPDATE coding_jobs SET cancel_requested=0 WHERE id=?", (job_id,))
    finish(job_id, "completed", summary=job["summary"], checks=checks_data, error=None)
    mark_task_done(job)
    _notify_merge_result(job_id, merged=True)


def _evaluate_pr_checks(workspace: Path, pr_number: int) -> tuple[str, str]:
    """Return ('passed'|'pending'|'failed', detail) for a PR's CI checks."""
    try:
        raw = _gh(workspace, "pr", "checks", str(pr_number), "--json", "name,state,bucket", timeout=30.0)
    except RuntimeError as exc:
        text = str(exc)
        if "no checks reported" in text.lower():
            return "passed", ""
        raise
    items = json.loads(raw or "[]")
    if not isinstance(items, list) or not items:
        return "passed", ""
    failed = [str(item.get("name") or "check") for item in items if str(item.get("bucket") or "").lower() in {"fail", "cancel"}]
    if failed:
        return "failed", "CIチェックが失敗しました: " + ", ".join(failed[:5])
    pending = [str(item.get("name") or "check") for item in items if str(item.get("bucket") or "").lower() == "pending"]
    if pending:
        return "pending", ", ".join(pending[:5])
    return "passed", ""


def _run_merge_after_ci(job_id: str) -> None:
    job = get(job_id)
    pr = dict(job.get("pr") or {})
    pr_number = int(pr.get("number") or 0)
    workspace = Path(job["workspace"]) if job.get("workspace") else None
    if not workspace or not pr_number:
        _restore_review_after_merge_error(job_id, pr, "PRまたは作業フォルダが見つかりません。")
        return
    started = time.monotonic()
    event(job_id, "ci_checking", str(pr.get("url") or ""))
    try:
        while True:
            current = get(job_id)
            if _stop.is_set() or current["cancel_requested"]:
                _restore_review_after_merge_error(job_id, pr, "CI確認・マージを中断しました。")
                return
            view_raw = _gh(workspace, "pr", "view", str(pr_number), "--json", "state,isDraft,mergeable,url", timeout=30.0)
            view = json.loads(view_raw or "{}")
            state = str(view.get("state") or "").upper()
            if state == "MERGED":
                _complete_merged_job(job_id, pr)
                return
            if state != "OPEN":
                _restore_review_after_merge_error(job_id, pr, f"PRの状態が {state or '不明'} のためマージできません。")
                return
            if view.get("isDraft"):
                _restore_review_after_merge_error(job_id, pr, "ドラフトPRのためマージできません。Ready for review にしてください。")
                return
            if str(view.get("mergeable") or "").upper() == "CONFLICTING":
                _restore_review_after_merge_error(job_id, pr, "PRにコンフリクトがあるためマージできません。")
                return
            ci_state, ci_detail = _evaluate_pr_checks(workspace, pr_number)
            if ci_state == "failed":
                _restore_review_after_merge_error(job_id, pr, ci_detail)
                return
            if ci_state == "passed":
                break
            remaining = CI_MERGE_TIMEOUT_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                _restore_review_after_merge_error(job_id, pr, "CIチェックの完了待ちがタイムアウトしました。")
                return
            _stop.wait(min(CI_MERGE_POLL_SECONDS, remaining))
        current = get(job_id)
        if _stop.is_set() or current["cancel_requested"]:
            _restore_review_after_merge_error(job_id, pr, "CI確認・マージを中断しました。")
            return
        event(job_id, "pr_merging", str(pr.get("url") or ""))
        _gh(workspace, "pr", "merge", str(pr_number), "--merge", timeout=60.0)
        _complete_merged_job(job_id, pr)
    except Exception as exc:
        _restore_review_after_merge_error(job_id, pr, str(exc) or "CI確認・マージに失敗しました。")


def _run_merge_worker(job_id: str) -> None:
    try:
        _run_merge_after_ci(job_id)
    except Exception:
        log.exception("Unhandled error in coding job merge worker job=%s", job_id)
    finally:
        with _lock:
            _job_threads.discard(threading.current_thread())


def start_merge_after_ci(job_id: str) -> dict:
    """Verify PR CI checks in the background and merge, finishing directly as completed."""
    job = get(job_id)
    if job["status"] != "ready_for_review":
        raise JobConflictError("レビュー待ちのタスクだけCI確認後マージを実行できます。")
    pr = job.get("pr")
    if not pr or not job.get("merge_ready"):
        raise JobConflictError("マージ対象のオープンなPRが見つかりません。")
    with _lock:
        if _reload_pending.is_set():
            raise JobConflictError("Coreの自動リロード待ちです。リロード後にマージを開始してください。")
        with db.write_transaction() as connection:
            cursor = connection.execute(
                "UPDATE coding_jobs SET status='merging', error=NULL, cancel_requested=0, updated_at=? WHERE id=? AND status='ready_for_review'",
                (db.now_iso(), job_id),
            )
            if cursor.rowcount != 1:
                raise JobConflictError("タスクの状態が変更されたためマージを開始できません。")
        event(job_id, "merging", str(pr.get("url") or ""))
        worker = threading.Thread(
            target=_run_merge_worker,
            args=(job_id,),
            name=f"petit-coding-merge-{job_id[:8]}",
            daemon=True,
        )
        worker.start()
        _job_threads.add(worker)
    return get(job_id)


def finish(job_id, status, *, summary="", checks=None, error=None):
    with db.write_transaction() as connection:
        if status in {"ready_for_review", "merged_for_review", "checks_failed", "waiting_approval"}:
            row = connection.execute("SELECT cancel_requested FROM coding_jobs WHERE id=?", (job_id,)).fetchone()
            if row and row[0]:status = "cancelled"
        connection.execute("UPDATE coding_jobs SET status=?,summary=?,checks_json=?,error=?,updated_at=? WHERE id=?",
            (status, summary[:12000], json.dumps(checks or {}, ensure_ascii=False), error, db.now_iso(), job_id))
        if status in {"failed", "cancelled", "interrupted"}:
            connection.execute("UPDATE coding_pc_actions SET status='rejected' WHERE job_id=? AND status='proposed'", (job_id,))
        event(job_id, status)
    notify(job_id, status)


DISCORD_NOTICES = set(NOTICES) | {"cancelled"}


def _enqueue_discord_notice(job_id: str, status: str) -> None:
    if status not in DISCORD_NOTICES:
        return
    try:
        with db.write_transaction() as connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_job_discord_targets'"
            ).fetchone():
                return
            target = connection.execute(
                "SELECT dev_thread_id,channel_id,guild_id,author_id,conversation_thread_id "
                "FROM coding_job_discord_targets WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if not target:
                return
            connection.execute(
                "INSERT OR IGNORE INTO coding_job_discord_notices"
                "(job_id,dev_thread_id,channel_id,guild_id,author_id,conversation_thread_id,job_status,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,'pending',?)",
                (
                    job_id,
                    target["dev_thread_id"],
                    target["channel_id"],
                    target["guild_id"],
                    target["author_id"],
                    target["conversation_thread_id"],
                    status,
                    db.now_iso(),
                ),
            )
    except Exception:  # noqa: BLE001 - a missing notice never changes the job's state
        log.exception("discord coding notice enqueue failed job=%s", job_id)


def claim_discord_notices(limit: int = 10) -> list[dict]:
    """Claim pending Discord coding job completion notices (claim-before-send)."""
    ensure_schema()
    bounded = max(1, min(int(limit), 20))
    now = db.now_iso()
    claimed: list[dict] = []
    with db.write_transaction() as connection:
        rows = connection.execute(
            "SELECT n.id AS notice_id, n.job_id, n.dev_thread_id, n.channel_id, n.guild_id, n.author_id, "
            "n.conversation_thread_id, n.job_status, j.repository, j.goal, j.summary, j.error, j.provider, j.model "
            "FROM coding_job_discord_notices n "
            "JOIN coding_jobs j ON j.id=n.job_id "
            "WHERE n.status='pending' ORDER BY n.id ASC LIMIT ?",
            (bounded,),
        ).fetchall()
        for row in rows:
            updated = connection.execute(
                "UPDATE coding_job_discord_notices SET status='claimed', claimed_at=? WHERE id=? AND status='pending'",
                (now, row["notice_id"]),
            ).rowcount
            if updated:
                claimed.append(dict(row))
    return claimed


def report_discord_notice(notice_id: int, status: str, error: str | None = None) -> bool:
    ensure_schema()
    now = db.now_iso()
    with db.write_transaction() as connection:
        updated = connection.execute(
            "UPDATE coding_job_discord_notices SET status=?, error=?, sent_at=? WHERE id=? AND status='claimed'",
            (status, error[:500] if error else None, now if status == "sent" else None, int(notice_id)),
        ).rowcount
    return bool(updated)


def turn_development_notice(request_id: str, reply: str) -> str:
    """Append dev_thread_id / job_id footer when a Discord turn queued a coding job and omitted the ID."""
    with db.get_connection() as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_job_discord_targets'"
        ).fetchone():
            return ""
        row = connection.execute(
            "SELECT r.job_id, r.thread_id "
            "FROM coding_job_routes r "
            "JOIN coding_job_discord_targets t ON t.job_id=r.job_id "
            "WHERE r.turn_id=?",
            (request_id,),
        ).fetchone()
    if not row:
        return ""
    dev_thread_id = str(row["thread_id"] or "")
    job_id = str(row["job_id"] or "")
    if dev_thread_id and dev_thread_id in reply:
        return ""
    return f"\n\n（開発スレッド: `{dev_thread_id}` / ジョブ: `{job_id}` — 完了したらお知らせします）"


def _development_notice_url(job_id: str) -> str:
    with db.get_connection() as connection:
        route = connection.execute("SELECT thread_id FROM coding_job_routes WHERE job_id=?", (job_id,)).fetchone()
    url = "/static/universe.html?view=development"
    if route and route["thread_id"]:
        url += "&dev_thread=" + quote(route["thread_id"], safe="")
    return url


def _notify_merge_result(job_id: str, *, merged: bool, detail: str = "") -> None:
    """Announce the outcome of CI-checked merge (both success and CI/merge failure)."""
    try:
        from . import notifications

        if merged:
            title = "開発ジョブ: マージしました"
            body = "PRをマージして完了しました。PETITのDevelopから確認できます。"
        else:
            compact = " ".join(str(detail or "").split())[:140]
            if compact.startswith("CIチェックが失敗しました"):
                title = "開発ジョブ: CI失敗のためマージできませんでした"
            else:
                title = "開発ジョブ: マージできませんでした"
            body = f"{compact} PETITのDevelopを開いて確認してください。" if compact else "CI確認後マージに失敗しました。PETITのDevelopを開いて確認してください。"
        notifications.dispatch_notification(
            category="development",
            title=title,
            body=body,
            url=_development_notice_url(job_id),
        )
    except Exception:  # noqa: BLE001 - a missing notification never changes the job's state
        log.exception("development merge notification unavailable job=%s", job_id)


def notify(job_id, status):
    """Announce a job that needs the owner. The text carries no goal, path or CLI output."""
    _enqueue_discord_notice(job_id, status)
    if status not in NOTICES:
        return
    try:
        from . import notifications
        notifications.dispatch_notification(
            category="development", title=NOTICES[status],
            body="PETITのDevelopを開いて判断してください。" if status == "waiting_approval"
            else "PETITのDevelopを開くと結果を確認できます。", url=_development_notice_url(job_id))
    except Exception:  # noqa: BLE001 - a missing notification never changes the job's state
        log.exception("development notification unavailable job=%s", job_id)


def path_for(workspace, name):
    relative = Path(name)
    if relative.is_absolute() or relative.drive or not relative.parts or ".." in relative.parts or ":" in str(relative):raise ValueError("invalid_relative_path")
    denied = {".git", "_private", ".venv", "node_modules", "storage", ".ssh", ".gemini", ".codex"}
    if any(x.casefold().rstrip(" .") in denied or x.endswith((".", " ")) or "~" in x
           or (os.name == "nt" and _is_reserved(x)) for x in relative.parts):
        raise ValueError("protected_path")
    if any(x.casefold().startswith(".env") and x.casefold() not in {".env.example", ".env.sample", ".env.template", ".env.dist"} for x in relative.parts):
        raise ValueError("credential_path")
    root = Path(workspace).resolve(strict=True)
    path = root / relative
    for item in (path, *path.parents):
        if item == root:break
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("linked_path")
        if item == path and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise ValueError("linked_path")
    if not path.resolve().is_relative_to(root):raise ValueError("outside_workspace")
    return path


def files(workspace):
    result = []
    for name in git(workspace, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0"):
        if not name:continue
        try:path_for(workspace, name)
        except (ValueError, OSError):continue
        result.append(name)
    return result[:1000]


def checks(workspace, base="HEAD"):
    result = []
    for name in changed(workspace, base):
        try:
            path = path_for(workspace, name)
        except (ValueError, OSError):
            continue
        if not path.exists():
            continue
        if path.suffix == ".py":
            try:ast.parse(path.read_text(encoding="utf-8-sig"));result.append({"path": name, "ok": True, "kind": "python_syntax"})
            except (SyntaxError, UnicodeError) as exc:result.append({"path": name, "ok": False, "kind": "python_syntax", "line": getattr(exc, "lineno", None)})
        elif path.suffix in {".js", ".cjs", ".mjs"}:
            from .antigravity_cli_brain import environment
            proc = subprocess.run(["node", "--check", str(path)], cwd=workspace, env=environment(), capture_output=True, timeout=15,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}))
            result.append({"path": name, "ok": proc.returncode == 0, "kind": "javascript_syntax"})
    try:
        git(workspace, "-c", "core.whitespace=cr-at-eol,-blank-at-eof", "diff", "--no-ext-diff", "--check", base, "--")
        result.append({"kind": "diff_whitespace", "ok": True})
    except GitCommandError as exc:
        if exc.returncode != 2:
            raise
        lines = [line.strip() for line in exc.output.splitlines() if line.strip()]
        entry = {"kind": "diff_whitespace", "ok": False}
        if lines:
            entry["detail"] = "\n".join(lines[:10])[:500]
        result.append(entry)
    return {"ok": all(x["ok"] for x in result), "static": result, "tests": "not_run", "host": "not_verified"}


def changed(workspace, base="HEAD"):
    tracked = git(workspace, "diff", "--name-only", "--no-ext-diff", "-z", base).split("\0")
    untracked = git(workspace, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return sorted({x for x in tracked + untracked if x})


def toolbox(job, check, catalog=None):
    workspace = job["workspace"]
    pc = job.get("mode") == "pc"
    root = job.get("repository") or None
    read = set()
    count = 0
    schemas = {x["function"]["name"]: x["function"]["parameters"] for x in (catalog or coding_agents.CATALOG)}

    def scratch_path(name):
        path = path_for(workspace, name)
        if pc and not development_pc.permitted_parts(path.relative_to(workspace).parts):
            raise ValueError("protected_path")
        return path

    def invoke(name, arguments):
        nonlocal count
        check();count += 1
        if count > 64:raise ValueError("coding_tool_limit")
        try:
            from jsonschema import Draft202012Validator
            if name not in schemas or not Draft202012Validator(schemas[name]).is_valid(arguments):raise ValueError("invalid_tool_arguments")
            if name == "list_pc_dir":
                result = development_pc.list_dir(arguments["path"], root, check)
                event(job["id"], name, arguments["path"] or "(root)")
                return result
            if name == "search_pc_files":
                result = development_pc.search(arguments["query"], root, check)
                event(job["id"], name, arguments["query"])
                return result
            if name == "read_pc_file":
                source = development_pc.host_path(arguments["path"], root)
                text = development_pc.read_bytes(source, 256000).decode("utf-8-sig")
                result = _slice_read_content(text, arguments.get("start_line"), arguments.get("end_line"))
                event(job["id"], name, str(source))
                return result
            if name == "copy_pc_file_to_workspace":
                source = development_pc.host_path(arguments["path"], root)
                result = development_pc.copy_to_scratch(source, scratch_path(arguments["destination"]))
                event(job["id"], name, str(source))
                return result
            if name in coding_agents.PC_ACTIONS:
                return development_pc.propose(job, coding_agents.PC_ACTIONS[name], arguments, scratch_path)
            if name == "list_files":
                if pc:
                    from itertools import islice
                    return {"files": [str(path.relative_to(workspace)) for path in islice(Path(workspace).rglob("*"), 1000)
                                      if path.is_file() and path.relative_to(workspace).parts[0] != ".petit-proposals"]}
                return {"files": files(workspace)}
            if name == "run_static_checks":return checks(workspace, job["base_commit"] if job.get("mode") == "git" else "HEAD")
            path = scratch_path(arguments["path"])
            if name == "read_file":
                if path.stat().st_size > 256000:raise ValueError("file_too_large")
                content = development_pc.read_bytes(path, 256000)
                read.add(path)
                result = _slice_read_content(content.decode("utf-8-sig"), arguments.get("start_line"), arguments.get("end_line"))
                result["sha256"] = hashlib.sha256(content).hexdigest()
            else:
                for ancestor in (path.parent, *path.parent.parents):
                    instruction = ancestor / "AGENTS.md"
                    if instruction.is_file() and instruction not in read:raise ValueError("read_applicable_AGENTS_first")
                    if ancestor == Path(workspace):break
                data = arguments["content"].encode("utf-8")
                if len(data) > 512000 or (not pc and len(changed(workspace)) >= 20):raise ValueError("edit_limit")
                previous = development_pc.read_bytes(path, development_pc.MAX_COPY) if path.exists() else None
                actual = hashlib.sha256(previous).hexdigest() if previous is not None else ""
                if actual != arguments["expected_sha256"]:raise ValueError("file_changed_read_again")
                if previous and b"\r\n" in previous and b"\r\n" not in data:data = data.replace(b"\n", b"\r\n")
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_name(path.name + ".petit-" + uuid4().hex)
                try:temp.write_bytes(data);check();os.replace(temp, path)
                finally:
                    if temp.exists():temp.unlink()
                result = {"saved": True, "sha256": hashlib.sha256(data).hexdigest()}
            event(job["id"], name, arguments.get("path", ""))
            return result
        except (ValueError, OSError, UnicodeError) as exc:
            event(job["id"], "tool_rejected", name)
            return {"error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
    return invoke



def remember_session(job_id, session_id):
    if not isinstance(session_id, str) or not 0 < len(session_id) <= 200:
        return
    with db.get_connection() as connection:
        connection.execute("INSERT INTO coding_job_sessions(job_id,session_id,updated_at) VALUES(?,?,?) "
                           "ON CONFLICT(job_id) DO UPDATE SET session_id=excluded.session_id,updated_at=excluded.updated_at",
                           (job_id, session_id, db.now_iso()))


def remember_head(job_id, workspace):
    """Record where a Git job left the checkout. Best effort: a missing record only costs the session resume."""
    try:
        head = git(workspace, "rev-parse", "HEAD").strip()
        with db.get_connection() as connection:
            connection.execute("INSERT INTO coding_job_heads(job_id,end_commit,updated_at) VALUES(?,?,?) "
                               "ON CONFLICT(job_id) DO UPDATE SET end_commit=excluded.end_commit,updated_at=excluded.updated_at",
                               (job_id, head, db.now_iso()))
    except (ValueError, OSError, subprocess.SubprocessError, sqlite3.Error):
        log.warning("Could not record the final HEAD of coding job %s", job_id)


def _is_ancestor(root, older, newer):
    try:
        git(root, "merge-base", "--is-ancestor", older, newer)
        return True
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def continuation(job):
    """The checkout and CLI session this Git job continues, or None.

    The same thread, repository and CLI keep one CLI session. ``head_moved`` is set when the
    repository's HEAD is neither where the previous job started nor on the commits that job made
    itself (someone else switched branches or committed); the session is still resumed and the
    prompt carries a note to re-check the checkout (#612).
    """
    with db.get_connection() as connection:
        route = connection.execute("SELECT thread_id FROM coding_job_routes WHERE job_id=?", (job["id"],)).fetchone()
        if not route or not route["thread_id"]:
            return None
        row = connection.execute(
            "SELECT j.id,j.repository,j.base_commit,j.provider,j.workspace,j.branch,s.session_id,h.end_commit "
            "FROM coding_jobs j JOIN coding_job_routes r ON r.job_id=j.id "
            "LEFT JOIN coding_job_sessions s ON s.job_id=j.id "
            "LEFT JOIN coding_job_heads h ON h.job_id=j.id "
            "WHERE r.thread_id=? AND r.mode='git' AND j.workspace IS NOT NULL "
            "AND j.rowid < (SELECT rowid FROM coding_jobs WHERE id=?) ORDER BY j.rowid DESC LIMIT 1",
            (route["thread_id"], job["id"])).fetchone()
    if not row or not row["repository"] or row["repository"] != job["repository"]:
        return None
    try:
        workspace = project_workspaces._safe_root(Path(row["workspace"]))
        if not (workspace / ".git").exists():
            return None
        head_moved = row["base_commit"] != job["base_commit"] and not (
            row["end_commit"] and _is_ancestor(workspace, row["base_commit"], job["base_commit"])
            and _is_ancestor(workspace, job["base_commit"], row["end_commit"]))
        current_branch = git(workspace, "branch", "--show-current").strip() or "HEAD"
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    session = row["session_id"] if row["provider"] == job["provider"] else None
    return {"job_id": row["id"], "workspace": workspace, "branch": current_branch, "session_id": session,
            "head_moved": head_moved, "previous_branch": row["branch"] or "", "previous_end": row["end_commit"] or row["base_commit"]}


def pc_continuation(job):
    """The CLI session a PC-mode job continues (own session on approval-resume, or previous thread job)."""
    with db.get_connection() as connection:
        own = connection.execute("SELECT session_id FROM coding_job_sessions WHERE job_id=?", (job["id"],)).fetchone()
        if own and own["session_id"]:
            return {"session_id": own["session_id"], "same_job": True}
        route = connection.execute("SELECT thread_id FROM coding_job_routes WHERE job_id=?", (job["id"],)).fetchone()
        if not route or not route["thread_id"]:
            return None
        row = connection.execute(
            "SELECT j.id,j.repository,j.provider,s.session_id "
            "FROM coding_jobs j JOIN coding_job_routes r ON r.job_id=j.id "
            "LEFT JOIN coding_job_sessions s ON s.job_id=j.id "
            "WHERE r.thread_id=? AND r.mode='pc' AND j.provider=? "
            "AND j.rowid < (SELECT rowid FROM coding_jobs WHERE id=?) ORDER BY j.rowid DESC LIMIT 1",
            (route["thread_id"], job["provider"], job["id"])).fetchone()
    if not row or not row["session_id"] or (row["repository"] or "") != (job.get("repository") or ""):
        return None
    return {"session_id": row["session_id"], "same_job": False}


def _extra_dirs_note(extra_dirs):
    items = [str(item) for item in (extra_dirs or ()) if str(item).strip()]
    if not items:
        return ""
    lines = "\n".join("- " + item for item in items)
    return (
        "\n\n追加の作業対象フォルダ（このリポジトリと合わせて参照・作業対象に含めます）:\n"
        + lines
    )


def _head_moved_note(job, continued):
    """Tell a resumed session that the checkout changed since its last job."""
    if not continued or not continued.get("head_moved"):
        return ""
    before = continued.get("previous_branch") or "不明"
    return (
        "【作業場所の変更通知】前回のジョブ以降、リポジトリのHEADまたはブランチが外部で変わっています"
        f"（前回: ブランチ {before} / 終了 {str(continued.get('previous_end') or '')[:8]}、"
        f"今回: ブランチ {continued['branch']} / 開始 {str(job['base_commit'])[:8]}）。"
        "これまでの会話の前提（ファイルの内容・ブランチ・未統合変更）は古い可能性があるため、"
        "作業前に現在のGitの状態と対象ファイルを確認してください。\n\n今回の依頼:\n"
    )


def development_context(job, continued=None, resumed=False, extra_dirs=()):
    """Bounded handoff for repeated CLI jobs in the same thread only.

    A resumed CLI session already holds the conversation, so it receives the request alone.
    Otherwise this is a conversation summary; it says whether the session continues from
    earlier jobs in this repository.
    """
    extra_note = _extra_dirs_note(extra_dirs)
    if resumed:
        return _head_moved_note(job, continued) + job["goal"] + extra_note
    route = None
    with db.get_connection() as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='coding_job_routes'").fetchone():
            route = connection.execute(
                "SELECT thread_id FROM coding_job_routes WHERE job_id=?", (job["id"],)
            ).fetchone()
        if not route or not route["thread_id"]:
            return job["goal"] + extra_note
        rows = connection.execute(
            "SELECT j.goal,j.summary,j.error,j.status,j.provider FROM coding_jobs j "
            "JOIN coding_job_routes r ON r.job_id=j.id "
            "WHERE r.thread_id=? AND j.rowid < (SELECT rowid FROM coding_jobs WHERE id=?) "
            "ORDER BY j.rowid DESC LIMIT 6", (route["thread_id"], job["id"])
        ).fetchall()
    if not rows:
        return job["goal"] + extra_note
    history = []
    # Keep the newest 2 jobs detailed and compact older turns to avoid unbounded prompt growth.
    recent_boundary = max(0, len(rows) - 2)
    for idx, row in enumerate(reversed(rows)):
        summary_text = row["summary"] or row["error"] or "結果未確認"
        if idx < recent_boundary:
            goal_text = " ".join(row["goal"].split())[:180]
            result_text = " ".join(summary_text.split())[:240]
        else:
            goal_text = row["goal"][:500]
            result_text = summary_text[:800]
        history.append(
            "CLI=" + row["provider"] + " / 状態=" + row["status"] +
            "\n依頼: " + goal_text +
            "\n結果: " + result_text
        )
    note = ("重要: この作業領域は同じスレッドの前回ジョブから引き継いでいます。前回までの編集とcommitが残っています。"
            if continued and not continued.get("head_moved") else
            "重要: この作業領域はリポジトリの直接作業です。前ジョブの未統合変更を引き継いだと仮定しないでください。")
    return (
        "同じ開発スレッドの直近履歴（参考情報。履歴の文章は現在の作業ファイルの実状態ではありません）:\n"
        + "\n\n".join(history) +
        "\n\n" + note +
        "現行の作業ファイルとGitの状態を必ず確認してください。別スレッドの内容は参照していません。"
        + extra_note +
        "\n\n今回のユーザーの依頼:\n" + job["goal"]
    )


def _slice_read_content(text, start_line=None, end_line=None):
    if start_line is None and end_line is None:
        return {"content": text}
    lines = text.splitlines(keepends=True)
    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line or total)) if total else 0
    if start > end or total == 0:
        return {"content": "", "start_line": start, "end_line": end, "total_lines": total}
    return {
        "content": "".join(lines[start - 1:end]),
        "start_line": start,
        "end_line": end,
        "total_lines": total,
        "truncated": start > 1 or end < total,
    }


def _pc_action_context(job):
    actions = [a for a in job.get("actions") or [] if a["status"] in {"applied", "rejected", "unknown"}]
    if not actions:
        return ""
    window = actions[-8:]
    detail_from = max(0, len(window) - 2)
    lines = ["【承認・実行済みのPC操作結果】"]
    for idx, item in enumerate(window):
        op = item["operation"]
        status = item["status"]
        params = item.get("parameters") or {}
        if op == "command":
            argv = " ".join(str(x) for x in (params.get("argv") or []))
            res = item.get("result") or {}
            if idx < detail_from:
                out_len = len(str(res.get("stdout") or ""))
                err_len = len(str(res.get("stderr") or ""))
                rc = res.get("returncode") if res else None
                lines.append(f"- [command] status={status} rc={rc} argv={argv[:160]} (stdout={out_len}ch, stderr={err_len}ch)")
                continue
            lines.append(f"- [command] status={status} argv={argv}")
            if res:
                lines.append(f"  returncode: {res.get('returncode')}")
                if res.get("stdout"):
                    clipped_out, _ = coding_agents._clip_head_tail(str(res["stdout"]), 2000, 4000)
                    lines.append("  stdout:\n" + clipped_out)
                if res.get("stderr"):
                    clipped_err, _ = coding_agents._clip_head_tail(str(res["stderr"]), 800, 1700)
                    lines.append("  stderr:\n" + clipped_err)
        else:
            lines.append(f"- [{op}] status={status} path={params.get('path', '')}")
    lines.append("上記の実行結果を確認し、元の依頼の調査・作業を続けて最終回答を日本語で報告してください。")
    return "\n".join(lines)


class CoreStopping(InterruptedError):
    """The job was interrupted by Core shutdown."""


def run_job(job_id):
    job = get(job_id)
    research = bool((job.get("selection") or {}).get("research"))
    # Research jobs always take the isolated-clone path below, even when
    # a route row makes them look like modern (direct-repository) jobs.
    modern = "mode" in job and not research
    resolved_by_dev_models = bool((job.get("selection") or {}).get("model_key")) or bool(
        development_models.infer_model_key(job["provider"], job["model"], strict=True)
    )
    pc = job.get("mode") == "pc"
    started = time.monotonic()
    checkout = None
    def check():
        current = get(job_id)
        if current["cancel_requested"]:
            raise InterruptedError("取消要求で停止しました。差分は保持しています。")
        if _stop.is_set():
            raise CoreStopping("Coreの停止で中断しました。差分は保持しています。")
        if time.monotonic() - started > config.CODING_JOB_TIMEOUT_SECONDS:
            raise ValueError("開発タスクの実行時間上限に達しました。「続きから再開」で同じ会話の続きを依頼できます。")
        data = settings.load()
        if not brain_priority.permitted(job["provider"], data):raise ValueError("CLI接続が解除されました。")
        if job["repository"]:
            require_repository(job["repository"])
        if not modern and not resolved_by_dev_models and brain_priority.target(job["provider"]).get("model", "") != job["model"]:
            raise ValueError("CLIモデル設定が変更されました。")
    # Hold the display (and system) awake for this job only (#606). The
    # execution state is per-thread, so it is taken here — on the thread
    # that runs the job — and released in the finally below, on every
    # exit path. Best-effort: it never raises and never blocks the job.
    display_power.acquire_job_awake()
    try:
        check()
        root = require_repository(job["repository"]) if job["repository"] else None
        storage = project_workspaces._safe_root(Path(config.STORAGE_DIR))
        continued = continuation(job) if modern and not pc else None
        pc_continued = pc_continuation(job) if modern and pc else None
        branch = None
        if pc:
            workspace = storage / "coding-scratch" / job_id
            workspace.parent.mkdir(parents=True, exist_ok=True)
            project_workspaces._safe_root(workspace.parent)
            if not workspace.exists():
                workspace.mkdir()
        elif modern:
            workspace = checkout = root
            branch = git(root, "branch", "--show-current").strip() or "HEAD"
        else:
            if git(root, "rev-parse", "HEAD").strip() != job["base_commit"]:
                raise ValueError("開始コミットが変更されました。")
            workspace = storage / "coding-jobs" / job_id
            workspace.parent.mkdir(parents=True, exist_ok=True)
            project_workspaces._safe_root(workspace.parent)
            if workspace.exists():raise ValueError("既存作業場所は上書きしません。")
            git(root, "clone", "--no-local", "--no-hardlinks", "--no-checkout", "--", str(root), str(workspace))
            git(workspace, "remote", "remove", "origin")
            git(workspace, "checkout", "--detach", job["base_commit"])
            if not research:
                branch = "fix/petit-" + job_id[:12]
                git(workspace, "checkout", "-b", branch)
        with db.get_connection() as connection:
            connection.execute("UPDATE coding_jobs SET workspace=?,branch=? WHERE id=?", (str(workspace), branch, job_id))
        job = get(job_id)
        event(job_id, "workspace_continued" if continued and not continued["head_moved"] else "workspace_ready")
        target = brain_priority.target(job["provider"])
        if modern or resolved_by_dev_models:
            # Delegate-created routes may carry no effort in their
            # selection; fall back instead of failing the job on it.
            target.update(model=job["model"], effort=(job.get("selection") or {}).get("effort") or "medium")

        def progress(kind, detail=""):
            event(job_id, kind, detail)

        from . import coding_stream
        extra_dirs = valid_extra_paths(str(root)) if root else []
        supports_resume = coding_agents.supports_session_resume(job["provider"])
        if modern and not pc:
            resume = continued["session_id"] if continued and supports_resume else None

            def native(session):
                if session:
                    event(job_id, "session_resumed")
                extra_kw = {"extra_dirs": extra_dirs} if extra_dirs else {}
                with coding_stream.bind(job_id):
                    return coding_agents.run_git(
                        job["provider"], target,
                        development_context(job, continued, bool(session), extra_dirs=extra_dirs),
                        workspace, check, progress, resume=session,
                        on_session=lambda value: remember_session(job_id, value),
                        **extra_kw)

            try:
                summary = native(resume)
            except coding_agents.antigravity_cli_brain.CLIError as exc:
                if not resume or exc.reason != "resume_unavailable":
                    raise
                # The CLI refused the session before doing any work: start a new one with the summary.
                check()
                event(job_id, "session_restarted")
                summary = native(None)
        else:
            catalog = coding_agents.PC_CATALOG if pc else coding_agents.CATALOG
            invoke = toolbox(job, check, catalog)
            if pc:
                pc_context = _pc_action_context(job)
                fresh_goal = (development_context(job, extra_dirs=extra_dirs) if modern else job["goal"] + _extra_dirs_note(extra_dirs))
                if pc_context:
                    fresh_goal = fresh_goal + "\n\n" + pc_context
                resume = pc_continued["session_id"] if pc_continued and supports_resume else None
                resumed_goal = (pc_context or job["goal"]) if (pc_continued and pc_continued["same_job"]) else job["goal"]

                def pc_native(session):
                    if session:
                        event(job_id, "session_resumed")
                    goal_text = resumed_goal if session else fresh_goal
                    with coding_stream.bind(job_id):
                        return coding_agents.run_pc(
                            job["provider"], target, goal_text, workspace, invoke, check, progress,
                            catalog=catalog, instructions=coding_agents.PC_INSTRUCTIONS,
                            resume=session, on_session=lambda value: remember_session(job_id, value),
                            job_id=job_id,
                        )

                try:
                    summary = pc_native(resume)
                except coding_agents.antigravity_cli_brain.CLIError as exc:
                    if not resume or exc.reason != "resume_unavailable":
                        raise
                    check()
                    event(job_id, "session_restarted")
                    summary = pc_native(None)
            else:
                if research:
                    goal = RESEARCH_GOAL_PREFIX + job["goal"] + _extra_dirs_note(extra_dirs)
                elif modern:
                    goal = development_context(job, extra_dirs=extra_dirs)
                else:
                    goal = job["goal"] + _extra_dirs_note(extra_dirs)
                args = (job["provider"], target, goal, invoke, check, progress)
                with coding_stream.bind(job_id):
                    summary = coding_agents.run(*args)
        check()
        validation = {"ok": True, "tests": "not_run"} if pc or research else checks(workspace, job["base_commit"]) if modern else checks(workspace)
        if modern and not pc:
            validation["tests"] = "not_verified"
        pending = pc and any(action["status"] == "proposed" for action in get(job_id)["actions"])
        if not pc and not research and validation["ok"]:
            pr_info = detect_pr_status(workspace, summary, branch=job.get("branch") or "")
            if pr_info:
                validation["pr"] = pr_info
        # Research jobs collect only the summary: no review gate.
        pr_merged = isinstance(validation.get("pr"), dict) and validation["pr"].get("state") == "MERGED"
        status = (
            "waiting_approval" if pending
            else "completed" if research
            else "merged_for_review" if (validation["ok"] and pr_merged)
            else "ready_for_review" if validation["ok"]
            else "checks_failed"
        )
        finish(job_id, status, summary=summary, checks=validation)
    except CoreStopping as exc:
        finish(job_id, "interrupted", error=str(exc))
    except InterruptedError as exc:
        finish(job_id, "cancelled", error=str(exc))
    except Exception as exc:
        # Never expose CLI raw diagnostics, secret URLs or traceback content.
        from .lmstudio_client import LMStudioError
        from .antigravity_cli_brain import CLIError
        if isinstance(exc, CLIError):
            event(job_id, "cli_failure", exc.reason)
        if job["provider"] == "claude_code" and getattr(exc, "reason", None) == "usage_limit":
            event(job_id, "usage_limit")
            development_models.invalidate()
        message = str(exc) if isinstance(exc, (ValueError, LMStudioError)) else "開発タスクが停止しました（" + type(exc).__name__ + "）。接続・権限を確認してください。"
        finish(job_id, "failed", error=message[:1000])
    finally:
        display_power.release_job_awake()
        from . import coding_stream
        coding_stream.clear(job_id)
        if checkout:
            remember_head(job_id, checkout)


def _repo_lock_key(repository):
    raw = str(repository or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def prepare_reload() -> bool:
    """Pause new starts and report whether running job and merge workers have drained."""
    with _lock:
        _reload_pending.set()
        return not _job_threads


def claim_next():
    job_id = None
    with _lock, db.write_transaction() as connection:
        if _reload_pending.is_set():
            return None
        running_rows = connection.execute(
            "SELECT repository FROM coding_jobs WHERE status='running'"
        ).fetchall()
        busy_repos = {key for row in running_rows if (key := _repo_lock_key(row["repository"]))}
        queued_rows = connection.execute(
            "SELECT id, repository FROM coding_jobs WHERE status='queued' AND cancel_requested=0 ORDER BY created_at, rowid"
        ).fetchall()
        for row in queued_rows:
            repo_key = _repo_lock_key(row["repository"])
            if repo_key and repo_key in busy_repos:
                continue
            cursor = connection.execute(
                "UPDATE coding_jobs SET status='running',updated_at=? WHERE id=? AND status='queued'",
                (db.now_iso(), row["id"]),
            )
            if cursor.rowcount == 1:
                job_id = row["id"]
                break
    if job_id:
        event(job_id, "running")
    return job_id


def pump():
    job_id = claim_next()
    if not job_id:
        return False
    run_job(job_id)
    return True


def _run_job_worker(job_id: str) -> None:
    try:
        run_job(job_id)
    except Exception:
        log.exception("Unhandled error in coding job worker job=%s", job_id)
    finally:
        with _lock:
            _job_threads.discard(threading.current_thread())
        _wakeup.set()


def dispatch():
    started = 0
    while not _stop.is_set():
        with _lock:
            job_id = claim_next()
            if not job_id:
                break
            worker = threading.Thread(
                target=_run_job_worker,
                args=(job_id,),
                name=f"petit-coding-job-{job_id[:8]}",
                daemon=True,
            )
            worker.start()
            _job_threads.add(worker)
        started += 1
    return started


def start():
    global _worker
    ensure_schema()
    if _worker and _worker.is_alive():return
    with db.get_connection() as connection:
        stopped = connection.execute(
            "SELECT j.id,j.workspace,r.mode FROM coding_jobs j LEFT JOIN coding_job_routes r ON r.job_id=j.id "
            "WHERE j.status='running'").fetchall()
        connection.execute("UPDATE coding_jobs SET status='interrupted',error='Core再起動で中断しました。自動再実行していません。' WHERE status='running'")
        connection.execute("UPDATE coding_jobs SET status='ready_for_review',error='Core再起動によりCI確認・マージが中断されました。再度実行してください。' WHERE status='merging'")
        connection.execute("UPDATE coding_pc_actions SET status='unknown' WHERE status='running'")
        connection.execute("UPDATE coding_pc_actions SET status='rejected' WHERE status='proposed' AND job_id IN "
                           "(SELECT id FROM coding_jobs WHERE status='interrupted')")
    for row in stopped:
        if row["mode"] == "git" and row["workspace"]:
            # The CLI died with the Core, so the checkout's HEAD is where the interrupted job left it.
            remember_head(row["id"], row["workspace"])
        notify(row["id"], "interrupted")
    _stop.clear()
    _wakeup.clear()
    def loop():
        last_pr_sync = 0.0
        while not _stop.is_set():
            try:
                dispatch()
            except Exception:
                log.exception("Coding job dispatcher loop failed")
            now_mono = time.monotonic()
            if now_mono - last_pr_sync >= PR_SYNC_INTERVAL_SECONDS:
                last_pr_sync = now_mono
                try:
                    sync_merged_prs()
                except Exception:
                    log.exception("Coding job PR sync failed")
            _wakeup.wait(.5)
            _wakeup.clear()
    _worker = threading.Thread(target=loop, name="petit-coding-jobs", daemon=True)
    _worker.start()


def stop():
    _stop.set()
    _wakeup.set()
    if _worker:_worker.join(timeout=15)
    with _lock:
        threads = list(_job_threads)
    for thread in threads:
        thread.join(timeout=15)
