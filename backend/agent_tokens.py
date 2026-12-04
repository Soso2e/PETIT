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

Initial stage: read-only. The middleware (``setup_api.install``) lets a token
through only for GET/HEAD requests whose path maps to a scope the token
holds. Everything else fails closed (401/403). Write scopes are designed
into the ``resource:action`` format but are neither issued nor honoured yet.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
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
    """Normalise and validate scopes for issuance (read-only stage).

    Accepted: ``resource:read`` for a known resource, and ``*:read``.
    Anything else (including ``*:*`` and write actions) is rejected so the
    read-only boundary of this stage cannot be widened by configuration.
    """
    cleaned: list[str] = []
    for raw in scopes:
        scope = str(raw or "").strip().lower()
        if scope == "*:read":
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
    """True when ``granted`` covers ``required`` (``*:read`` covers all reads)."""
    resource, _, action = required.partition(":")
    for scope in granted:
        if scope == required or scope == "*:read":
            return True
        if action == "read" and scope == f"{resource}:*":
            return True
    return False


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
