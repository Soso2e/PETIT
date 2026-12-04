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

Stage 1 was read-only. Stage 2 (#590) opens exactly one write path:
``POST /api/agent/tasks`` with the ``tasks:write`` scope, which creates a
task through the existing Tool execution path (see ``request_create_task``).
Everything else still fails closed (401/403): no other write scope can be
issued, and no other non-read method or path passes with a token.
"""
from __future__ import annotations

import hashlib
import hmac
import json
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

# The only write scope that can be issued in stage 2 (#590), and the single
# path it opens. Task creation goes through the Tool execution path, never
# through a direct REST write.
WRITE_SCOPES = {"tasks:write"}
TASK_CREATE_PATH = "/api/agent/tasks"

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
    last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS agent_token_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL,
    method     TEXT NOT NULL,
    path       TEXT NOT NULL,
    scope      TEXT,
    status     INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""


def ensure_schema() -> None:
    with db.get_connection() as conn:
        conn.executescript(_SCHEMA)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def validate_scopes(scopes: list[str]) -> list[str]:
    """Normalise and validate scopes for issuance.

    Accepted: ``resource:read`` for a known resource, ``*:read``, and the
    stage 2 write scopes in ``WRITE_SCOPES`` (only ``tasks:write``). Anything
    else (including ``*:*`` and ``*:write``) is rejected so the write
    boundary cannot be widened by configuration.
    """
    cleaned: list[str] = []
    for raw in scopes:
        scope = str(raw or "").strip().lower()
        if scope == "*:read" or scope in WRITE_SCOPES:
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
    """
    resource, _, action = required.partition(":")
    for scope in granted:
        if scope == required:
            return True
        if action == "read" and scope in {"*:read", f"{resource}:*"}:
            return True
    return False


def required_scope_for(method: str, path: str) -> str | None:
    """Scope required for a token to call ``method path``, or None.

    Reads use the path mapping below. The only write is the task creation
    endpoint, which requires ``tasks:write``. Everything else returns None
    (admin-only), keeping unmapped methods and paths fail-closed.
    """
    if method in {"GET", "HEAD", "OPTIONS"}:
        return required_scope(path)
    if method == "POST" and path == TASK_CREATE_PATH:
        return "tasks:write"
    return None


def required_scope(path: str) -> str | None:
    """Scope required for a token to read ``path``, or None (admin-only)."""
    best: tuple[int, str] | None = None
    for prefix, scope in _SCOPE_BY_PREFIX:
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
            if best is None or len(prefix) > best[0]:
                best = (len(prefix), scope)
    return best[1] if best else None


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
    }


def create_token(agent_name: str, scopes: list[str]) -> dict[str, Any]:
    """Issue a token. The plaintext is in the result once and never stored."""
    name = str(agent_name or "").strip()
    if not name or len(name) > 100:
        raise ValueError("エージェント名を指定してください（100文字以内）。")
    cleaned = validate_scopes(scopes)
    ensure_schema()
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = db.now_iso()
    with db.get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO agent_tokens (agent_name, token_prefix, token_hash, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, plaintext[: len(TOKEN_PREFIX) + 8], _hash(plaintext), json.dumps(cleaned), now),
        )
        token_id = cursor.lastrowid
    return {"id": token_id, "agent_name": name, "scopes": cleaned, "token": plaintext, "created_at": now}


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
    return create_token(row["agent_name"], json.loads(row["scopes"] or "[]"))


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


def record_audit(agent_name: str, method: str, path: str, status: int, scope: str | None = None) -> None:
    """Record one token-authenticated request. No bodies or secrets are kept."""
    ensure_schema()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO agent_token_audit (agent_name, method, path, scope, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (agent_name, method, path.split("?")[0], scope, int(status), db.now_iso()),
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
    scopes: list[str] = Field(min_length=1, max_length=20)


@router.post("", status_code=201, dependencies=[Depends(_admin)])
def issue(payload: TokenCreate):
    try:
        created = create_token(payload.agent_name, payload.scopes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return created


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


# --- Token-authenticated task creation (#590, stage 2) ---
#
# agent-bridge cannot be reused as-is: its tokens are bound to one running
# Turn issued internally for CLI agents. This adapter is the thin layer in
# front of the same execution path the bridge uses — it opens a dedicated
# internal Thread/Turn for the agent, then follows the bridge's exact steps
# (catalog schema validation, requires_confirmation -> propose, otherwise
# brain.execute with effect receipts). No new write implementation exists
# here: create_task itself, its Notion sync queue and its receipts are the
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


def _agent_record(request: Request) -> dict[str, Any]:
    """Re-authenticate the Bearer token for the handler (defense in depth).

    The middleware has already enforced the ``tasks:write`` scope for this
    path; the handler still needs the agent identity for its Turn and never
    trusts the middleware alone.
    """
    authorization = request.headers.get("authorization") or ""
    record = authenticate(authorization.removeprefix("Bearer ").strip())
    if record is None:
        raise HTTPException(401, "エージェントトークンが無効か失効しています。")
    if not has_scope(record["scopes"], "tasks:write"):
        raise HTTPException(403, "このトークンでは許可されていない操作です。")
    return record


def request_create_task(record: dict[str, Any], arguments: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Create one task for an external agent through the Tool execution path.

    Returns ``(status_code, body)``. When the Tool requires confirmation the
    call is proposed and stops as ``awaiting_user_approval`` — it is never
    executed here; the existing confirmation API consumes the approval.
    """
    from uuid import uuid4

    from . import brain, request_context, tools
    from . import conversation_store as store
    from .provider_runtime import validate_arguments

    unknown = sorted(set(arguments) - _TASK_FIELDS)
    if unknown:
        raise ValueError(f"未対応の項目です: {', '.join(unknown)}")
    arguments = {key: value for key, value in arguments.items() if value is not None}
    if not str(arguments.get("title") or "").strip():
        raise ValueError("titleを指定してください。")

    agent_name = record["agent_name"]
    thread_id = f"agent-token-{record['id']}"
    store.create_thread(thread_id, source="agent_token", title=f"外部エージェント: {agent_name}")
    request_id = "agent-" + uuid4().hex
    store.accept(
        thread_id,
        request_id,
        {
            "message": f"外部エージェント {agent_name} からのタスク作成",
            "is_admin": True,
            "source": "agent_token",
            "agent_name": agent_name,
        },
    )
    store.claim(request_id)
    with request_context.bind(request_id=request_id, session_id=thread_id, is_admin=True, source="agent_token"):
        catalog = {item["function"]["name"]: item["function"] for item in brain.schemas()}
        if "create_task" not in catalog:
            raise ValueError("create_task Toolが利用できません。")
        validated = tools.parse_arguments(
            "create_task",
            validate_arguments(catalog["create_task"]["parameters"], json.dumps(arguments, ensure_ascii=False)),
        )
        call = {
            "id": "agent-" + uuid4().hex,
            "type": "function",
            "function": {"name": "create_task", "arguments": store.encode(validated)},
        }
        used = [{"name": "create_task", "arguments": store.encode(validated)}]
        if tools.requires_confirmation("create_task"):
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
                    {"role": "tool", "tool_call_id": call["id"], "content": brain.compact(raw, "create_task")},
                ],
            )
            store.finish(
                request_id,
                {"reply": "外部エージェントからのタスク作成が承認待ちです。", "used_tools": used},
                status="waiting_approval",
            )
            return 202, {
                "status": "awaiting_user_approval",
                "approval_id": approval_id,
                "request_id": request_id,
                "thread_id": thread_id,
                "task": None,
            }
        raw = brain.execute(request_id, call, validated)
        store.save_messages(
            request_id,
            [
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": brain.compact(raw, "create_task")},
            ],
        )
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = {"text": str(raw)}
    failed = brain.failed(raw) or not (isinstance(value, dict) and value.get("created"))
    title = str(validated.get("title") or "")
    store.finish(
        request_id,
        {
            "reply": f"外部エージェント {agent_name} がタスク「{title}」を作成しました。" if not failed else "",
            "used_tools": used,
            **({"error": str(value.get("error") or "create_task_failed")} if failed else {}),
        },
        status="failed" if failed else "completed",
    )
    if failed:
        return 422, {"status": "failed", "request_id": request_id, "thread_id": thread_id, "result": value}
    return 201, {
        "status": "created",
        "request_id": request_id,
        "thread_id": thread_id,
        "task": value.get("task"),
        "source": value.get("source"),
    }


@agent_router.post("/tasks", status_code=201)
def create_task_as_agent(payload: AgentTaskCreate, request: Request):
    record = _agent_record(request)
    try:
        status, body = request_create_task(record, payload.model_dump())
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from None
    if status != 201:
        return JSONResponse(body, status_code=status)
    return body
