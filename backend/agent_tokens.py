"""External agent tokens (#584).

Long-lived, per-agent Bearer tokens for external AI agents (Muse, Dots, ...)
that use PETIT Core as a shared execution base. This is deliberately separate
from the three existing auth systems, which it does not replace:

- admin session cookie (``setup_api``) — unchanged, still the only way to
  manage these tokens;
- agent-bridge tokens (``agent_bridge``) — short-lived, bound to one Turn,
  issued internally for CLI agents;
- channel service tokens (Discord etc.) — one shared secret per channel.

Only the sha256 hash of a token is stored, in SQLite (``storage/app.db``),
next to the conversation/approval/effect-receipt ledger. The plaintext is
returned exactly once, at issue/reissue time.

Stage 1 was read-only. Stage 2 (#590) opened exactly one write path:
``POST /api/agent/tasks`` with the ``tasks:write`` scope, which creates a
task through the existing Tool execution path (see ``request_create_task``).

Stage 3 (#597) completes the write surface so a token can be issued once
with every scope it will ever need:

- every public-catalog write Tool is callable through
  ``POST /api/agent/tools/{tool}`` when the token holds the Tool's scope
  (see ``TOOL_SCOPES``); execution still goes through the same Tool path
  (schema validation, confirmation proposals, effect receipts);
- the few writes with no Tool counterpart are opened as scoped REST paths
  (conversation threads/turns, agent-task cancellation);
- everything else still fails closed (401/403): ``*:write`` can never be
  issued, setup/secret paths stay admin-only, and approvals themselves can
  be proposed by a token but never decided by one.

Stage 4 (#602) opens CLI delegation (development / research jobs):

- ``delegate_coding_task`` joins the whitelist. It lives outside the
  public catalog, so the adapter falls back to the Tool Registry schema
  for whitelisted Tools only (the public catalog itself is unchanged);
- both delegation entry points (``propose_development_job`` and
  ``delegate_coding_task``) are gated by a per-agent repository
  allowlist (``allowed_repositories``, admin-managed, empty = no
  delegation), re-checked when an approval is consumed;
- ``GET /api/agent/tools`` lets a token discover the schemas of the
  whitelisted Tools its scopes cover, plus its own allowlist;
- ``delegate_coding_task`` gains a research mode (read-only, no branch,
  summary only) alongside the existing development mode.

Stage 5 (#604) opens exactly one setup operation — Core restart:

- ``POST /api/agent/core/restart`` requires the pinpoint scope
  ``core:restart`` (no other setup path opens; ``system:write``-style
  generic scopes do not exist). It reuses the admin restart mechanism
  (``core_restart.requested``) unchanged, but refuses with 409 while a
  coding job occupies the execution system (``queued`` / ``running``),
  because a restart interrupts running jobs without re-running them;
- admins can replace a token's scopes in place
  (``PATCH /api/setup/agent-tokens/{id}/scopes``) so a new scope never
  forces a reissue (rotation of the token value) on its own.

Stage 6 (#606) opens one more pinpoint operation — display wake:

- ``POST /api/agent/display/wake`` requires the pinpoint scope
  ``display:wake`` and turns the host display back on via
  ``display_power`` (a SendInput micro-move). It unlocks nothing and
  cannot wake a PC that is itself asleep — a sleeping PC never answers
  the call, which is exactly how callers tell the two states apart.
  No other host/OS operation opens with it.

Stage 7 (#608) lets an admin flag a token for delegation auto-approval:

- a token with ``auto_approve_delegation`` (admin-managed only, like
  the repository allowlist) calling ``delegate_coding_task`` in
  development mode skips the approval stop and queues immediately —
  delegation works on an isolated copy of HEAD and never pushes,
  opens PRs or merges, so review happens later at
  ``ready_for_review``. Research mode and every other Tool keep the
  approval stop, and the approval flow itself is untouched;
- the re-validation approval consumption performs (live token, Tool
  scope, repository allowlist) still runs, against a fresh record,
  before anything is queued; auto-approved calls are marked in the
  audit detail so they can be told apart from user-approved ones.

#610 builds on it for the agent side of the round trip:

- every delegation from a token opens a new Develop thread unless
  ``dev_thread_id`` continues one on the same repository, so unrelated
  requests never share a checkout or CLI session;
- ``propose_development_job`` follows the same ``auto_approve_delegation``
  flag: flagged tokens queue the job at once instead of ``proposed``;
- delegation responses carry ``job_id`` / ``dev_thread_id`` at the top
  level, so the agent polls ``GET /api/coding/jobs/{job_id}``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import db
from . import setup_store as settings

TOKEN_PREFIX = "petit_agent_"

# Known resources for ``resource:read`` scopes. Issuance rejects anything
# outside this set so a typo cannot silently grant nothing (or everything).
READ_RESOURCES = {
    "tasks",
    "schedule",
    "briefing",
    "work",
    "coding",
    "conversations",
    "memory",
    "jobs",
    "delegations",
    "workspace",
    "system",
}

# Write scopes that can be issued (stage 3, #597). ``*:write`` is never
# issuable: an "everything" token enumerates these explicitly, so a scope
# added later never silently widens an already-issued token.
WRITE_SCOPES = {
    "tasks:write",
    "schedule:write",
    "notifications:write",
    "work:write",
    "coding:write",
    "jobs:write",
    "memory:write",
    "delegations:write",
    "conversations:write",
}
TASK_CREATE_PATH = "/api/agent/tasks"
TOOLS_PATH_PREFIX = "/api/agent/tools/"
TOOLS_LIST_PATH = "/api/agent/tools"
CORE_RESTART_PATH = "/api/agent/core/restart"
DISPLAY_WAKE_PATH = "/api/agent/display/wake"

# Pinpoint scopes: a single named operation that is neither a resource
# read nor one of the stage 3 write surfaces. ``core:restart`` (#604)
# opens Core restart — and nothing else — to a token; the rest of
# ``/api/setup/*`` stays admin-only. ``display:wake`` (#606) likewise
# opens only waking the host display. Generic names such as
# ``system:write`` are deliberately not offered: the scope name itself
# states the one operation it grants.
PINPOINT_SCOPES = {
    "core:restart",
    "display:wake",
}

# Tools that hand work to a local CLI on a repository. Calling one needs
# ``coding:write`` *and* a repository inside the token's per-agent
# allowlist (``allowed_repositories``); the check runs before any Turn or
# proposal is created, and again when an approval is consumed.
DELEGATION_TOOLS = {"propose_development_job", "delegate_coding_task"}

# Public-catalog write Tools an external agent may call, and the scope each
# one needs. Tools outside this whitelist can never be called with a token,
# even when they are public in chat (home-file writes, persona edits,
# project registration and external sends stay admin/chat-only; see
# docs/ops/external-agent-tokens.md). Execution always goes through the
# Tool path — confirmation-required Tools stop at a proposal.
TOOL_SCOPES: dict[str, str] = {
    # tasks (task deletion does not exist in PETIT; cancel via update_task)
    "create_task": "tasks:write",
    "update_task": "tasks:write",
    "complete_task": "tasks:write",
    "set_task_parent": "tasks:write",
    "retry_task_sync": "tasks:write",
    # schedule (local events only; enforced in request_tool_call)
    "add_schedule": "schedule:write",
    # reminders / notifications
    "create_reminder": "notifications:write",
    "manage_reminder": "notifications:write",
    # work sessions
    "start_work_session": "work:write",
    "update_work_session": "work:write",
    "record_past_work": "work:write",
    "delete_work_session": "work:write",
    # coding jobs (propose = proposal path, delegate = direct delegation;
    # both are gated by the per-agent repository allowlist, see below)
    "propose_development_job": "coding:write",
    "delegate_coding_task": "coding:write",
    "add_coding_repository": "coding:write",
    "complete_coding_task": "coding:write",
    "cancel_coding_task": "coding:write",
    # background jobs (start; cancellation has no Tool, see REST rule below)
    "delegate_background_research": "jobs:write",
    # memory
    "save_memory": "memory:write",
    # delegations to other agents / CLIs
    "delegate_to_agent": "delegations:write",
    "cancel_delegation": "delegations:write",
}

# Path prefix -> required scope. The single place this mapping lives.
# Longest prefixes are matched first; a path with no entry is admin-only
# (tokens never pass), which keeps new endpoints fail-closed by default.
_SCOPE_BY_PREFIX: tuple[tuple[str, str], ...] = (
    ("/api/notifications/tasks", "tasks:read"),
    ("/api/notifications/reminders", "schedule:read"),
    ("/api/notifications/status", "system:read"),
    ("/api/briefing", "briefing:read"),
    ("/api/work-sessions", "work:read"),
    ("/api/coding", "coding:read"),
    ("/api/threads", "conversations:read"),
    ("/api/turns", "conversations:read"),
    ("/api/conversations", "conversations:read"),
    ("/api/summaries", "memory:read"),
    ("/api/activity/jobs", "jobs:read"),
    ("/api/agent-tasks", "jobs:read"),
    ("/api/jobs", "jobs:read"),
    ("/api/delegations", "delegations:read"),
    ("/api/workspace-context", "workspace:read"),
    ("/api/connections", "system:read"),
    ("/api/model-routing", "system:read"),
    ("/api/health", "system:read"),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name   TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,
    scopes       TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    revoked_at   TEXT,
    last_used_at TEXT,
    allowed_repositories TEXT NOT NULL DEFAULT '[]',
    auto_approve_delegation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agent_token_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL,
    method     TEXT NOT NULL,
    path       TEXT NOT NULL,
    scope      TEXT,
    status     INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    detail     TEXT
);
"""


def ensure_schema() -> None:
    with db.get_connection() as conn:
        conn.executescript(_SCHEMA)
        # Stage 3 (#597): audit detail column (e.g. the Tool name) for
        # databases created before it existed.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(agent_token_audit)")}
        if "detail" not in columns:
            conn.execute("ALTER TABLE agent_token_audit ADD COLUMN detail TEXT")
        # Stage 4 (#602): per-agent repository allowlist for CLI
        # delegation, for databases created before it existed.
        token_columns = {row["name"] for row in conn.execute("PRAGMA table_info(agent_tokens)")}
        if "allowed_repositories" not in token_columns:
            conn.execute(
                "ALTER TABLE agent_tokens ADD COLUMN allowed_repositories TEXT NOT NULL DEFAULT '[]'"
            )
        # Stage 7 (#608): per-token delegation auto-approval flag, for
        # databases created before it existed.
        if "auto_approve_delegation" not in token_columns:
            conn.execute(
                "ALTER TABLE agent_tokens ADD COLUMN auto_approve_delegation INTEGER NOT NULL DEFAULT 0"
            )


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def validate_scopes(scopes: list[str]) -> list[str]:
    """Normalise and validate scopes for issuance.

    Accepted: ``resource:read`` for a known resource, ``*:read``, the
    write scopes in ``WRITE_SCOPES``, and the pinpoint scopes in
    ``PINPOINT_SCOPES``. Anything else (including ``*:*`` and
    ``*:write``) is rejected so the write boundary cannot be widened by
    configuration, and an "everything" token must enumerate its scopes.
    """
    cleaned: list[str] = []
    for raw in scopes:
        scope = str(raw or "").strip().lower()
        if scope == "*:read" or scope in WRITE_SCOPES or scope in PINPOINT_SCOPES:
            cleaned.append(scope)
            continue
        resource, sep, action = scope.partition(":")
        if not sep or action != "read" or resource not in READ_RESOURCES:
            raise ValueError(f"スコープが不正です: {raw}")
        cleaned.append(scope)
    if not cleaned:
        raise ValueError("スコープを1つ以上指定してください。")
    return sorted(set(cleaned))


def has_scope(granted: list[str], required: str) -> bool:
    """True when ``granted`` covers ``required``.

    ``*:read`` covers reads only — it never covers a write scope.
    As a *requirement*, ``*:read`` (used only for the agent's own
    discovery endpoint, ``GET /api/agent/tools``) is satisfied by any
    granted read scope: the response is filtered to what the token may
    actually call, so no extra power is exposed.
    """
    if required == "*:read":
        return any(
            scope == "*:read" or scope.endswith(":read") or scope.endswith(":*")
            for scope in granted
        )
    resource, _, action = required.partition(":")
    for scope in granted:
        if scope == required:
            return True
        if action == "read" and scope in {"*:read", f"{resource}:*"}:
            return True
    return False


def required_scope_for(method: str, path: str) -> str | None:
    """Scope required for a token to call ``method path``, or None.

    Reads use the path mapping below. Writes are the Tool-call endpoints
    (scope per Tool), the stage 2 task creation endpoint, and the few REST
    writes that have no Tool counterpart (conversation threads/turns and
    agent-task cancellation). Everything else returns None (admin-only),
    keeping unmapped methods and paths fail-closed.
    """
    if method in {"GET", "HEAD", "OPTIONS"}:
        if path == TOOLS_LIST_PATH:
            # Discovery of the caller's own callable Tools and allowlist.
            return "*:read"
        return required_scope(path)
    if method == "POST" and path == TASK_CREATE_PATH:
        return "tasks:write"
    if method == "POST" and path == CORE_RESTART_PATH:
        return "core:restart"
    if method == "POST" and path == DISPLAY_WAKE_PATH:
        return "display:wake"
    if method == "POST" and path.startswith(TOOLS_PATH_PREFIX):
        tool = path[len(TOOLS_PATH_PREFIX):]
        if tool and "/" not in tool:
            return TOOL_SCOPES.get(tool)
        return None
    if method == "POST" and path == "/api/threads":
        return "conversations:write"
    if method == "POST" and path.startswith("/api/threads/") and path.endswith("/turns"):
        return "conversations:write"
    if method == "PATCH" and path.startswith("/api/threads/"):
        return "conversations:write"
    if method == "POST" and path.startswith("/api/turns/") and path.endswith("/cancel"):
        return "conversations:write"
    if method == "POST" and path.startswith("/api/agent-tasks/") and path.endswith("/cancel"):
        return "jobs:write"
    if method == "POST" and path.startswith("/api/coding/jobs/") and path.endswith(("/complete", "/pre-review")):
        return "coding:write"
    if method == "POST" and (
        path == "/api/coding/jobs/sync-prs"
        or (path.startswith("/api/coding/jobs/") and path.endswith("/sync-pr"))
    ):
        return "coding:write"
    return None


def audit_detail_for(method: str, path: str) -> str | None:
    """Extra audit detail for Tool-call paths: the Tool name, nothing else."""
    if method == "POST" and path.startswith(TOOLS_PATH_PREFIX):
        tool = path[len(TOOLS_PATH_PREFIX):]
        if tool and "/" not in tool:
            return f"tool={tool}"
    if method == "POST" and path == TASK_CREATE_PATH:
        return "tool=create_task"
    if method == "POST" and path == CORE_RESTART_PATH:
        return "core_restart"
    if method == "POST" and path == DISPLAY_WAKE_PATH:
        return "display_wake"
    if method == "POST" and path.startswith("/api/coding/jobs/") and path.endswith("/complete"):
        job_id = path[len("/api/coding/jobs/"):-len("/complete")]
        if job_id and "/" not in job_id:
            return f"complete_job={job_id}"
    if method == "POST" and path.startswith("/api/coding/jobs/") and path.endswith("/pre-review"):
        job_id = path[len("/api/coding/jobs/"):-len("/pre-review")]
        if job_id and "/" not in job_id:
            return f"pre_review_job={job_id}"
    return None


def required_scope(path: str) -> str | None:
    """Scope required for a token to read ``path``, or None (admin-only)."""
    best: tuple[int, str] | None = None
    for prefix, scope in _SCOPE_BY_PREFIX:
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
            if best is None or len(prefix) > best[0]:
                best = (len(prefix), scope)
    return best[1] if best else None


def _clean_repository_list(paths: list[str] | None) -> list[str]:
    """Normalise an allowlist for storage (format level only).

    Entries are absolute paths of PETIT-registered repositories, stored
    as given (deduplicated case-insensitively). Resolution against the
    registered roots happens in ``validate_repositories`` when an admin
    sets the list, and again at delegation time.
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in paths or []:
        entry = str(raw or "").strip()
        if not entry:
            continue
        key = os.path.normcase(entry)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(entry)
    if len(cleaned) > 20:
        raise ValueError("許可リポジトリは20件までです。")
    return cleaned


def validate_repositories(paths: list[str] | None) -> list[str]:
    """Resolve admin-supplied allowlist entries to registered roots.

    Every entry must name a repository PETIT already knows (registered
    name or path); the resolved absolute root is what gets stored, so a
    display name can never widen the list later.
    """
    from . import coding_jobs

    resolved: list[str] = []
    for raw in paths or []:
        entry = str(raw or "").strip()
        if not entry:
            continue
        try:
            resolved.append(str(coding_jobs.require_repository(entry)))
        except (ValueError, OSError) as exc:
            raise ValueError(f"許可リポジトリを指定できません（{entry}）: {exc}") from None
    return _clean_repository_list(resolved)


def repository_block_reason(record: dict[str, Any], arguments: dict[str, Any] | None) -> str | None:
    """Why a delegation call must not proceed for this token, or None.

    The repository argument is resolved to a registered root and must
    appear in the token's allowlist. An empty allowlist blocks every
    delegation (fail-closed), and an empty repository — which
    ``propose_development_job`` would read as "the whole PC" — is never
    acceptable from an external agent.
    """
    raw = str((arguments or {}).get("repository") or "").strip()
    if not raw:
        return "外部エージェントからの委任では repository の指定が必須です（対象未指定の委任はできません）。"
    from . import coding_jobs

    try:
        root = coding_jobs.require_repository(raw)
    except (ValueError, OSError) as exc:
        return f"対象リポジトリを指定できません: {exc}"
    allowed = {os.path.normcase(str(item)) for item in record.get("allowed_repositories") or []}
    if os.path.normcase(str(root)) not in allowed:
        return "このエージェントに許可されていないリポジトリです（許可リストは管理者が設定します）。"
    return None


def _public(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agent_name": row["agent_name"],
        "token_prefix": row["token_prefix"],
        "scopes": json.loads(row["scopes"] or "[]"),
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
        "last_used_at": row["last_used_at"],
        "active": row["revoked_at"] is None,
        "allowed_repositories": json.loads(row["allowed_repositories"] or "[]"),
        "auto_approve_delegation": bool(row["auto_approve_delegation"]),
    }


def create_token(
    agent_name: str,
    scopes: list[str],
    allowed_repositories: list[str] | None = None,
    auto_approve_delegation: bool = False,
) -> dict[str, Any]:
    """Issue a token. The plaintext is in the result once and never stored."""
    name = str(agent_name or "").strip()
    if not name or len(name) > 100:
        raise ValueError("エージェント名を指定してください（100文字以内）。")
    cleaned = validate_scopes(scopes)
    repositories = _clean_repository_list(allowed_repositories)
    ensure_schema()
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = db.now_iso()
    with db.get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO agent_tokens (agent_name, token_prefix, token_hash, scopes, created_at, allowed_repositories, auto_approve_delegation) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, plaintext[: len(TOKEN_PREFIX) + 8], _hash(plaintext), json.dumps(cleaned), now, json.dumps(repositories), 1 if auto_approve_delegation else 0),
        )
        token_id = cursor.lastrowid
    return {
        "id": token_id,
        "agent_name": name,
        "scopes": cleaned,
        "token": plaintext,
        "created_at": now,
        "allowed_repositories": repositories,
        "auto_approve_delegation": bool(auto_approve_delegation),
    }


def set_allowed_repositories(token_id: int, repositories: list[str]) -> dict[str, Any] | None:
    """Replace one token's repository allowlist (admin operation)."""
    ensure_schema()
    cleaned = _clean_repository_list(repositories)
    with db.get_connection() as conn:
        cursor = conn.execute(
            "UPDATE agent_tokens SET allowed_repositories=? WHERE id=?",
            (json.dumps(cleaned), int(token_id)),
        )
        if cursor.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM agent_tokens WHERE id=?", (int(token_id),)).fetchone()
    return _public(row)


def set_scopes(token_id: int, scopes: list[str]) -> dict[str, Any] | None:
    """Replace one token's scopes in place (admin operation, #604).

    The token value (hash) is untouched, so a scope added later — e.g.
    ``core:restart`` — takes effect for the already-registered plaintext
    without a reissue. Validation is the issuance one, so this endpoint
    cannot widen the boundary either (``*:write`` stays ungrantable).
    """
    ensure_schema()
    cleaned = validate_scopes(scopes)
    with db.get_connection() as conn:
        cursor = conn.execute(
            "UPDATE agent_tokens SET scopes=? WHERE id=?",
            (json.dumps(cleaned), int(token_id)),
        )
        if cursor.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM agent_tokens WHERE id=?", (int(token_id),)).fetchone()
    return _public(row)


def set_auto_approve_delegation(token_id: int, enabled: bool) -> dict[str, Any] | None:
    """Set one token's delegation auto-approval flag (admin operation, #608).

    Admin-only like the allowlist PATCH: a token holder must never be
    able to grant itself auto-approval (that would be privilege
    escalation past the approval gate the flag bypasses).
    """
    ensure_schema()
    with db.get_connection() as conn:
        cursor = conn.execute(
            "UPDATE agent_tokens SET auto_approve_delegation=? WHERE id=?",
            (1 if enabled else 0, int(token_id)),
        )
        if cursor.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM agent_tokens WHERE id=?", (int(token_id),)).fetchone()
    return _public(row)


def list_tokens() -> list[dict[str, Any]]:
    ensure_schema()
    with db.get_connection() as conn:
        rows = conn.execute("SELECT * FROM agent_tokens ORDER BY id DESC").fetchall()
    return [_public(row) for row in rows]


def revoke_token(token_id: int) -> bool:
    ensure_schema()
    with db.get_connection() as conn:
        cursor = conn.execute(
            "UPDATE agent_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
            (db.now_iso(), int(token_id)),
        )
        return cursor.rowcount > 0


def reissue_token(token_id: int) -> dict[str, Any] | None:
    """Revoke the given token and issue a fresh one for the same agent/scopes."""
    ensure_schema()
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM agent_tokens WHERE id=?", (int(token_id),)).fetchone()
    if row is None:
        return None
    revoke_token(token_id)
    return create_token(
        row["agent_name"],
        json.loads(row["scopes"] or "[]"),
        json.loads(row["allowed_repositories"] or "[]"),
        auto_approve_delegation=bool(row["auto_approve_delegation"]),
    )


def authenticate(plaintext: str) -> dict[str, Any] | None:
    """Return the token record for a plaintext token, or None (fail-closed)."""
    if not plaintext or not plaintext.startswith(TOKEN_PREFIX):
        return None
    ensure_schema()
    digest = _hash(plaintext)
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM agent_tokens WHERE token_hash=?", (digest,)).fetchone()
    if row is None or not hmac.compare_digest(row["token_hash"], digest):
        return None
    if row["revoked_at"] is not None:
        return None
    return _public(row)


def touch(token_id: int) -> None:
    ensure_schema()
    with db.get_connection() as conn:
        conn.execute("UPDATE agent_tokens SET last_used_at=? WHERE id=?", (db.now_iso(), int(token_id)))


_AGENT_THREAD_PREFIX = "agent-token-"


def thread_auto_approves_delegation(thread_id: str) -> bool:
    """Whether the external-agent Thread's token is flagged for delegation
    auto-approval (#608), read fresh. False for any non-agent Thread."""
    token_id = thread_token_id(thread_id)
    if token_id is None:
        return False
    record = active_record(token_id)
    return bool(record and record.get("auto_approve_delegation"))


def thread_token_id(thread_id: str) -> int | None:
    """Token id bound to an external-agent Thread id, or None.

    The adapter names its internal Threads ``agent-token-<token id>``
    (see ``_run_tool``), which binds every Turn on the Thread — including
    approval proposals made from it — to the issuing token.
    """
    text = str(thread_id or "")
    if not text.startswith(_AGENT_THREAD_PREFIX):
        return None
    suffix = text[len(_AGENT_THREAD_PREFIX):]
    return int(suffix) if suffix.isdigit() else None


def thread_agent_name(thread_id: str) -> str | None:
    """Agent name bound to an external-agent Thread id, or None."""
    token_id = thread_token_id(thread_id)
    if token_id is None:
        return None
    record = active_record(token_id)
    return str(record["agent_name"]) if record and record.get("agent_name") else None


def active_record(token_id: int) -> dict[str, Any] | None:
    """The token record for ``token_id``, or None when missing/revoked."""
    ensure_schema()
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM agent_tokens WHERE id=?", (int(token_id),)).fetchone()
    if row is None or row["revoked_at"] is not None:
        return None
    return _public(row)


def approval_block_reason(
    token_id: int,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> str | None:
    """Why an approved agent-token Tool call must not run, or None.

    Checked again when an approval is consumed. The proposal itself binds
    the Tool and its arguments (``turn_approvals``), but the token may
    have been revoked — or stripped of the Tool's scope — after the
    proposal was made; in that case the approved call must not execute.
    For delegation Tools the repository allowlist is re-checked against
    the bound arguments for the same reason (#602).
    """
    record = active_record(token_id)
    if record is None:
        return "エージェントトークンが失効しているため、承認済みの操作を実行しませんでした。"
    scope = TOOL_SCOPES.get(tool_name)
    if scope is None or not has_scope(record["scopes"], scope):
        return "エージェントのスコープで許可されていないため、承認済みの操作を実行しませんでした。"
    if arguments is not None and tool_name in DELEGATION_TOOLS:
        blocked = repository_block_reason(record, arguments)
        if blocked is not None:
            return f"承認済みの委任を実行しませんでした。{blocked}"
    return None


def record_audit(
    agent_name: str,
    method: str,
    path: str,
    status: int,
    scope: str | None = None,
    detail: str | None = None,
) -> None:
    """Record one token-authenticated request. No bodies or secrets are kept."""
    ensure_schema()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO agent_token_audit (agent_name, method, path, scope, status, created_at, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (agent_name, method, path.split("?")[0], scope, int(status), db.now_iso(), detail),
        )


def list_audit(agent_name: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    ensure_schema()
    bounded = max(1, min(int(limit), 500))
    with db.get_connection() as conn:
        if agent_name:
            rows = conn.execute(
                "SELECT * FROM agent_token_audit WHERE agent_name=? ORDER BY id DESC LIMIT ?",
                (agent_name, bounded),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM agent_token_audit ORDER BY id DESC LIMIT ?", (bounded,)
            ).fetchall()
    return [dict(row) for row in rows]


# --- Admin management API (admin session only; tokens cannot call this) ---


def _admin(request: Request):
    if not settings.valid_session(request.cookies.get("petit_admin", "")):
        raise HTTPException(401, "管理者ログインが必要です。")


router = APIRouter(prefix="/api/setup/agent-tokens", tags=["agent-tokens"])


class TokenCreate(BaseModel):
    agent_name: str = Field(min_length=1, max_length=100)
    # A full-enumeration token (#597) lists every read and write scope.
    scopes: list[str] = Field(min_length=1, max_length=40)
    # Repositories this agent may delegate CLI work to (#602). Entries
    # are resolved to registered roots at issuance; empty = no delegation.
    allowed_repositories: list[str] = Field(default_factory=list, max_length=20)
    # Skip the approval stop for development-mode delegate_coding_task
    # calls from this token (#608). Admin-set only, at issuance or via
    # the dedicated PATCH; never settable by the token itself.
    auto_approve_delegation: bool = False


class RepositoriesUpdate(BaseModel):
    allowed_repositories: list[str] = Field(max_length=20)


class AutoApproveDelegationUpdate(BaseModel):
    auto_approve_delegation: bool


class ScopesUpdate(BaseModel):
    # Full replacement, mirroring the repositories PATCH: the admin
    # sends the token's complete scope list, validated as at issuance.
    scopes: list[str] = Field(min_length=1, max_length=40)


@router.post("", status_code=201, dependencies=[Depends(_admin)])
def issue(payload: TokenCreate):
    try:
        repositories = validate_repositories(payload.allowed_repositories)
        created = create_token(
            payload.agent_name,
            payload.scopes,
            repositories,
            auto_approve_delegation=payload.auto_approve_delegation,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return created


@router.patch("/{token_id}/repositories", dependencies=[Depends(_admin)])
def update_repositories(token_id: int, payload: RepositoriesUpdate):
    try:
        repositories = validate_repositories(payload.allowed_repositories)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    record = set_allowed_repositories(token_id, repositories)
    if record is None:
        raise HTTPException(404, "対象のトークンが見つかりません。")
    return record


@router.patch("/{token_id}/scopes", dependencies=[Depends(_admin)])
def update_scopes(token_id: int, payload: ScopesUpdate):
    try:
        record = set_scopes(token_id, payload.scopes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if record is None:
        raise HTTPException(404, "対象のトークンが見つかりません。")
    return record


@router.patch("/{token_id}/auto-approve-delegation", dependencies=[Depends(_admin)])
def update_auto_approve_delegation(token_id: int, payload: AutoApproveDelegationUpdate):
    record = set_auto_approve_delegation(token_id, payload.auto_approve_delegation)
    if record is None:
        raise HTTPException(404, "対象のトークンが見つかりません。")
    return record


@router.get("", dependencies=[Depends(_admin)])
def list_all():
    return {"tokens": list_tokens()}


@router.get("/audit", dependencies=[Depends(_admin)])
def audit(agent_name: str | None = None, limit: int = 100):
    return {"audit": list_audit(agent_name=agent_name, limit=limit)}


@router.post("/{token_id}/revoke", dependencies=[Depends(_admin)])
def revoke(token_id: int):
    if not revoke_token(token_id):
        raise HTTPException(404, "対象のトークンが見つからないか、既に失効しています。")
    return {"revoked": True, "id": token_id}


@router.post("/{token_id}/reissue", dependencies=[Depends(_admin)])
def reissue(token_id: int):
    created = reissue_token(token_id)
    if created is None:
        raise HTTPException(404, "対象のトークンが見つかりません。")
    return created


# --- Token-authenticated Tool calls (#590 stage 2, #597 stage 3) ---
#
# agent-bridge cannot be reused as-is: its tokens are bound to one running
# Turn issued internally for CLI agents. This adapter is the thin layer in
# front of the same execution path the bridge uses — it opens a dedicated
# internal Thread/Turn for the agent, then follows the bridge's exact steps
# (catalog schema validation, requires_confirmation -> propose, otherwise
# brain.execute with effect receipts). No new write implementation exists
# here: each Tool itself, its sync queues and its receipts are the
# existing ones.

agent_router = APIRouter(prefix="/api/agent", tags=["agent-api"])

_TASK_FIELDS = {"title", "due_date", "priority", "area", "reason"}


class AgentTaskCreate(BaseModel):
    model_config = {"extra": "forbid"}

    title: str = Field(min_length=1, max_length=200)
    due_date: str | None = Field(default=None, max_length=40)
    priority: str | None = Field(default=None, max_length=20)
    area: str | None = Field(default=None, max_length=60)
    reason: str | None = Field(default=None, max_length=1000)


class AgentToolCall(BaseModel):
    model_config = {"extra": "allow"}

    def arguments(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


def _authenticate(request: Request) -> dict[str, Any]:
    authorization = request.headers.get("authorization") or ""
    record = authenticate(authorization.removeprefix("Bearer ").strip())
    if record is None:
        raise HTTPException(401, "エージェントトークンが無効か失効しています。")
    return record


def _agent_record(request: Request, scope: str) -> dict[str, Any]:
    """Re-authenticate the Bearer token for the handler (defense in depth).

    The middleware has already enforced ``scope`` for this path; the
    handler still needs the agent identity for its Turn and never trusts
    the middleware alone.
    """
    record = _authenticate(request)
    if not has_scope(record["scopes"], scope):
        raise HTTPException(403, "このトークンでは許可されていない操作です。")
    return record


def _close_turn_after_error(request_id: str) -> None:
    """Best-effort terminal transition for an agent Turn that raised.

    A Turn left in 'queued'/'running' makes ``store.accept`` reject every
    later call on the agent's Thread with 429 (thread_busy) — a single
    bad argument would block the token for good. ``_run_tool`` therefore
    closes the Turn on every error path; startup recovery
    (``conversation_store.recover``) remains the backstop for crashes.
    """
    from . import conversation_store as store

    try:
        if store.load_turn(request_id)["status"] in ("queued", "running"):
            store.finish(
                request_id,
                {"reply": "", "used_tools": [], "error": "agent_tool_call_failed"},
                status="failed",
            )
    except Exception:
        pass


def _delegation_auto_approved(
    record: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
) -> bool:
    """Whether this call skips the approval stop (#608).

    Only ``delegate_coding_task`` in development mode, and only for a
    token an admin flagged with ``auto_approve_delegation``. Research
    mode keeps the approval stop — the owner's decision covers starting
    development work, whose results are reviewed at
    ``ready_for_review`` — as does every other Tool.
    """
    return (
        tool_name == "delegate_coding_task"
        and not arguments.get("research")
        and bool(record.get("auto_approve_delegation"))
    )


def _run_tool(
    record: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
    *,
    message: str,
    approval_reply: str,
    done_reply: str,
    require_key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run one Tool for an external agent through the Tool execution path.

    Returns ``(status_code, body)`` where the body always carries
    ``status`` (``awaiting_user_approval`` / ``completed`` / ``failed``),
    ``request_id``, ``thread_id`` and ``result``. When the Tool requires
    confirmation the call is proposed and stops — it is never executed
    here; the existing confirmation API consumes the approval.

    Every exit path leaves the Turn in a terminal state: validation and
    execution errors finish it as ``failed`` instead of stranding it in
    ``running`` (which would 429-block the token's Thread, see
    ``_close_turn_after_error``).
    """
    from uuid import uuid4

    from . import brain, request_context, tools
    from . import conversation_store as store
    from .provider_runtime import validate_arguments

    agent_name = record["agent_name"]
    thread_id = f"agent-token-{record['id']}"
    store.create_thread(thread_id, source="agent_token", title=f"外部エージェント: {agent_name}")
    request_id = "agent-" + uuid4().hex
    try:
        store.accept(
            thread_id,
            request_id,
            {
                "message": message,
                "is_admin": True,
                "source": "agent_token",
                "agent_name": agent_name,
            },
        )
        store.claim(request_id)
        with request_context.bind(request_id=request_id, session_id=thread_id, is_admin=True, source="agent_token"):
            catalog = {item["function"]["name"]: item["function"] for item in brain.schemas()}
            if tool_name not in catalog:
                # Whitelisted Tools outside the public catalog (e.g.
                # delegate_coding_task, hidden from chat Brains) validate
                # against the Tool Registry schema instead. This fallback
                # is only reachable for TOOL_SCOPES entries — the callers
                # gate on the whitelist first — and the public catalog
                # itself is unchanged.
                registry = {
                    item["function"]["name"]: item["function"]
                    for item in tools.openai_tools_schema()
                }
                if tool_name in registry:
                    catalog[tool_name] = registry[tool_name]
            if tool_name not in catalog:
                raise ValueError(f"{tool_name} Toolが利用できません。")
            validated = tools.parse_arguments(
                tool_name,
                validate_arguments(catalog[tool_name]["parameters"], json.dumps(arguments, ensure_ascii=False)),
            )
            call = {
                "id": "agent-" + uuid4().hex,
                "type": "function",
                "function": {"name": tool_name, "arguments": store.encode(validated)},
            }
            used = [{"name": tool_name, "arguments": store.encode(validated)}]
            auto_approved = False
            if tools.requires_confirmation(tool_name) and _delegation_auto_approved(record, tool_name, validated):
                # Auto-approval (#608): no proposal is created, but the
                # re-validation approval consumption performs — live
                # token, Tool scope, repository allowlist, against a
                # fresh record — still runs before anything is queued.
                # A block here closes the Turn as failed, exactly like
                # a blocked approval consumption.
                blocked = approval_block_reason(record["id"], tool_name, validated)
                if blocked is not None:
                    store.finish(
                        request_id,
                        {"reply": "", "used_tools": used, "error": blocked},
                        status="failed",
                    )
                    return 422, {
                        "status": "failed",
                        "request_id": request_id,
                        "thread_id": thread_id,
                        "result": {"error": blocked},
                    }
                auto_approved = True
            if tools.requires_confirmation(tool_name) and not auto_approved:
                approval_id = store.propose(request_id, call, validated)
                raw = store.encode(
                    {
                        "status": "awaiting_user_approval",
                        "approval_id": approval_id,
                        "stop": True,
                        "message": "ユーザーの承認待ち。承認されるまで実行していない。実行済みと言わないこと。",
                    }
                )
                store.save_messages(
                    request_id,
                    [
                        {"role": "assistant", "content": "", "tool_calls": [call]},
                        {"role": "tool", "tool_call_id": call["id"], "content": brain.compact(raw, tool_name)},
                    ],
                )
                store.finish(
                    request_id,
                    {"reply": approval_reply, "used_tools": used},
                    status="waiting_approval",
                )
                return 202, {
                    "status": "awaiting_user_approval",
                    "approval_id": approval_id,
                    "request_id": request_id,
                    "thread_id": thread_id,
                    "result": None,
                }
            raw = brain.execute(request_id, call, validated)
            store.save_messages(
                request_id,
                [
                    {"role": "assistant", "content": "", "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": call["id"], "content": brain.compact(raw, tool_name)},
                ],
            )
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = {"text": str(raw)}
        failed = brain.failed(raw)
        if not failed and require_key is not None:
            failed = not (isinstance(value, dict) and value.get(require_key))
        store.finish(
            request_id,
            {
                "reply": done_reply if not failed else "",
                "used_tools": used,
                **({"error": str(value.get("error") or f"{tool_name}_failed")} if failed else {}),
            },
            status="failed" if failed else "completed",
        )
        if failed:
            return 422, {"status": "failed", "request_id": request_id, "thread_id": thread_id, "result": value}
        body = {"status": "completed", "request_id": request_id, "thread_id": thread_id, "result": value}
        if auto_approved:
            body["auto_approved"] = True
        return 200, body
    except Exception:
        _close_turn_after_error(request_id)
        raise


def request_create_task(record: dict[str, Any], arguments: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Create one task for an external agent (stage 2 endpoint, kept).

    Same Tool path as every other call; only the response shape is the
    stage 2 one (201 + the created task) for compatibility.
    """
    unknown = sorted(set(arguments) - _TASK_FIELDS)
    if unknown:
        raise ValueError(f"未対応の項目です: {', '.join(unknown)}")
    arguments = {key: value for key, value in arguments.items() if value is not None}
    if not str(arguments.get("title") or "").strip():
        raise ValueError("titleを指定してください。")

    agent_name = record["agent_name"]
    title = str(arguments.get("title") or "")
    status, body = _run_tool(
        record,
        "create_task",
        arguments,
        message=f"外部エージェント {agent_name} からのタスク作成",
        approval_reply="外部エージェントからのタスク作成が承認待ちです。",
        done_reply=f"外部エージェント {agent_name} がタスク「{title}」を作成しました。",
        require_key="created",
    )
    if status == 202:
        return 202, {**body, "task": None}
    if status != 200:
        return status, body
    value = body["result"] if isinstance(body.get("result"), dict) else {}
    return 201, {
        "status": "created",
        "request_id": body["request_id"],
        "thread_id": body["thread_id"],
        "task": value.get("task"),
        "source": value.get("source"),
    }


def request_tool_call(record: dict[str, Any], tool_name: str, arguments: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Call one whitelisted write Tool for an external agent (#597).

    The caller has already checked ``tool_name`` against ``TOOL_SCOPES``
    and the token's scope. Argument shape is enforced by the catalog
    schema inside ``_run_tool`` (unknown fields are rejected there).
    Two Tool-specific guards live here: schedules an agent adds are
    local events only — the calendar of record is TimeTree and PETIT
    itself never writes anywhere else — and CLI delegation is limited
    to the token's repository allowlist.
    """
    arguments = {key: value for key, value in arguments.items() if value is not None}
    if tool_name in DELEGATION_TOOLS:
        # Checked before any Turn or approval proposal exists, so a
        # delegation to an unlisted repository leaves nothing behind.
        blocked = repository_block_reason(record, arguments)
        if blocked is not None:
            raise ValueError(blocked)
    if tool_name == "add_schedule":
        destination = str(arguments.get("destination") or "local")
        if destination != "local":
            raise ValueError("外部エージェントからの予定追加はローカル予定（destination='local'）だけです。")
        arguments["destination"] = "local"
    agent_name = record["agent_name"]
    status, body = _run_tool(
        record,
        tool_name,
        arguments,
        message=f"外部エージェント {agent_name} からのTool呼び出し: {tool_name}",
        approval_reply=f"外部エージェントからの{tool_name}が承認待ちです。",
        done_reply=f"外部エージェント {agent_name} が {tool_name} を実行しました。",
    )
    if tool_name in DELEGATION_TOOLS and status == 200 and isinstance(body.get("result"), dict):
        # Surface the handles the agent polls with (#610): the result is
        # read from GET /api/coding/jobs/{job_id}.
        body = {
            **body,
            "job_id": body["result"].get("job_id"),
            "dev_thread_id": body["result"].get("dev_thread_id"),
        }
    return status, body


@agent_router.post("/tasks", status_code=201)
def create_task_as_agent(payload: AgentTaskCreate, request: Request):
    record = _agent_record(request, "tasks:write")
    try:
        status, body = request_create_task(record, payload.model_dump())
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from None
    if status != 201:
        return JSONResponse(body, status_code=status)
    return body


@agent_router.post("/tools/{tool_name}")
def call_tool_as_agent(tool_name: str, payload: AgentToolCall, request: Request):
    scope = TOOL_SCOPES.get(tool_name)
    if scope is None:
        raise HTTPException(403, "このToolは外部エージェントには開放されていません。")
    record = _agent_record(request, scope)
    try:
        status, body = request_tool_call(record, tool_name, payload.arguments())
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from None
    if body.get("auto_approved"):
        # Mark auto-approved starts in the audit trail so they can be
        # told apart from user-approved (202) delegations afterwards.
        request.state.agent_audit_detail = f"tool={tool_name} auto_approved"
    return JSONResponse(body, status_code=status)


def _tool_function_schema(tool_name: str) -> dict[str, Any] | None:
    """The argument schema for one Tool: public catalog first, then the
    Tool Registry (for whitelisted Tools the catalog hides)."""
    from . import brain, tools

    for item in brain.schemas():
        if item["function"]["name"] == tool_name:
            return item["function"]
    for item in tools.openai_tools_schema():
        if item["function"]["name"] == tool_name:
            return item["function"]
    return None


@agent_router.get("/tools")
def list_tools_as_agent(request: Request):
    """Discovery for external agents (#602).

    Returns the schemas of exactly the whitelisted Tools this token's
    scopes cover — nothing outside ``TOOL_SCOPES`` is ever listed — plus
    the token's own repository allowlist, so an agent can learn the
    delegation argument shapes and targets through the regular path
    instead of guessing them.
    """
    record = _authenticate(request)
    entries = []
    for tool_name, scope in sorted(TOOL_SCOPES.items()):
        if not has_scope(record["scopes"], scope):
            continue
        function = _tool_function_schema(tool_name)
        if function is None:
            continue
        entries.append(
            {
                "name": tool_name,
                "description": function.get("description", ""),
                "parameters": function.get("parameters", {}),
                "scope": scope,
            }
        )
    return {
        "tools": entries,
        "allowed_repositories": record.get("allowed_repositories") or [],
        "auto_approve_delegation": bool(record.get("auto_approve_delegation")),
    }


# --- Core restart for external agents (#604, stage 5) ---


@agent_router.post("/core/restart", status_code=202)
def restart_core_as_agent(request: Request):
    """Ask the managed launcher to restart Core, for a scoped token.

    This is the one setup operation opened to tokens, under the
    pinpoint scope ``core:restart``. It reuses the admin mechanism
    unchanged — setting ``core_restart.requested`` is all the admin
    endpoint does too — but adds one guard the admin UI gets from the
    human watching the screen: while a coding job occupies the
    execution system the restart is refused, because ``coding_jobs``
    recovery marks running jobs ``interrupted`` and never re-runs them.

    The admin endpoint's ``instance`` check is not carried over: it
    protects against stale browser pages, while a token's request is
    addressed to the very Core answering it.
    """
    from . import coding_jobs, core_restart

    _agent_record(request, "core:restart")
    if not core_restart.managed:
        raise HTTPException(409, "再起動対応のランチャーでPETIT Coreを起動してください。")
    counts = coding_jobs.active_execution_counts()
    if counts["queued"] + counts["running"] > 0:
        # The middleware audit picks this detail up from request.state,
        # so the refusal — and why — is on the token's audit record.
        request.state.agent_audit_detail = (
            f"core_restart blocked queued={counts['queued']} running={counts['running']}"
        )
        raise HTTPException(
            409,
            "実行中の開発ジョブがあるため再起動できません"
            f"（queued: {counts['queued']}件 / running: {counts['running']}件）。"
            "ジョブの完了を待ってから再実行してください。",
        )
    core_restart.requested.set()
    return {
        "managed": True,
        "instance": core_restart.instance,
        "mode": "development" if core_restart.development_mode else "normal",
        "restarting": True,
        "active_coding_jobs": counts,
    }


# --- Display wake for external agents (#606, stage 6) ---


@agent_router.post("/display/wake")
def wake_display_as_agent(request: Request):
    """Turn the host display back on, for a scoped token.

    The second pinpoint operation opened to tokens, under
    ``display:wake``. When the display is off because the PC idled
    (the PC itself is awake — it just answered this call), an external
    agent driving the PC, e.g. through a browser extension, is stuck;
    this endpoint injects a zero-net SendInput mouse move through
    ``display_power`` to light the panel again. It does not unlock the
    machine, and it cannot wake a sleeping PC: a sleeping PC never
    answers, and that timeout is the caller's signal for that state.

    The body reports facts only, so the caller can tell the states
    apart: whether this platform supports waking at all, how long the
    desktop had been idle before the attempt, and whether the input
    was actually injected (it is not, e.g. from session 0). An
    attempted-but-not-injected wake is a 502, not a silent success.
    """
    from . import display_power

    _agent_record(request, "display:wake")
    result = display_power.wake_display()
    if result["attempted"] and not result["input_injected"]:
        request.state.agent_audit_detail = "display_wake failed"
        raise HTTPException(502, "ディスプレイ復帰のための入力を注入できませんでした（セッション状態を確認してください）。")
    return result
