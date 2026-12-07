"""Job-scoped MCP tool bridge for PC-mode coding jobs.

Core issues a short-lived Bearer token bound to one running PC-mode coding job.
The stdio MCP server (``python -m backend.petit_mcp`` with
``PETIT_BRIDGE_BASE_PATH=/api/coding-bridge``) relays tools/list and tools/call
here so Claude Code / Antigravity CLI can invoke PC tools inside a single CLI
session without restarting the CLI process on every step, while keeping all
Core path checks, scratch boundaries, and L2 approval gates intact.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Callable

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from . import coding_stream, config

router = APIRouter()

DEFAULT_TTL_SECONDS = max(3600, config.CODING_JOB_TIMEOUT_SECONDS + 300)
MAX_CALLS = 128

_lock = threading.Lock()
_tokens: dict[str, dict] = {}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(
    job_id: str,
    invoke: Callable[[str, dict], dict],
    catalog: list[dict],
    *,
    check: Callable[[], None] | None = None,
    progress: Callable[[str, str], None] | None = None,
    ttl: int = DEFAULT_TTL_SECONDS,
) -> str:
    token = secrets.token_urlsafe(32)
    with _lock:
        now = time.time()
        for key in [k for k, v in _tokens.items() if v["expires_at"] < now]:
            _tokens.pop(key, None)
        _tokens[_hash(token)] = {
            "job_id": job_id,
            "invoke": invoke,
            "catalog": list(catalog),
            "check": check,
            "progress": progress,
            "expires_at": now + ttl,
            "calls": 0,
        }
    return token


def revoke(token: str) -> None:
    if not token:
        return
    with _lock:
        _tokens.pop(_hash(token), None)


def _grant(authorization: str | None, *, counting: bool) -> dict:
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not supplied:
        raise HTTPException(401, "認証できませんでした。")
    key = _hash(supplied)
    with _lock:
        grant = next((v for k, v in _tokens.items() if hmac.compare_digest(k, key)), None)
        if grant is None or grant["expires_at"] < time.time():
            raise HTTPException(401, "トークンが無効か期限切れです。")
        if counting:
            if grant["calls"] >= MAX_CALLS:
                raise HTTPException(429, "このジョブのTool呼び出し上限に達しました。")
            grant["calls"] += 1
        return dict(grant)


def core_available(base_url: str, token: str) -> bool:
    """Return True if the local PETIT Core HTTP server answers this bridge token."""
    try:
        import httpx
        response = httpx.post(
            base_url.rstrip("/") + "/api/coding-bridge/tools/list",
            headers={"Authorization": "Bearer " + token},
            timeout=2.0,
        )
        return response.status_code == 200
    except Exception:
        return False


class ToolCall(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    arguments: dict = Field(default_factory=dict)


@router.post("/api/coding-bridge/tools/list")
def list_tools(authorization: str | None = Header(default=None)) -> dict:
    grant = _grant(authorization, counting=False)
    items = []
    for entry in grant["catalog"]:
        fn = entry.get("function") or {}
        name = fn.get("name", "")
        if not name:
            continue
        items.append({
            "name": name,
            "description": fn.get("description", ""),
            "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
            "risk": "safe_read" if name in {"list_pc_dir", "search_pc_files", "read_pc_file", "list_files", "read_file"} else "write",
        })
    return {"tools": items}


@router.post("/api/coding-bridge/tools/call")
def call_tool(payload: ToolCall, authorization: str | None = Header(default=None)) -> dict:
    from . import coding_agents
    grant = _grant(authorization, counting=True)
    job_id = grant["job_id"]
    check = grant["check"]
    if check is not None:
        try:
            check()
        except Exception as exc:
            return {"isError": True, "result": {"error": str(exc), "stop": True}}
    # Accept both plain tool names and mcp__petit__<name> prefixes just in case.
    name = payload.name.removeprefix("mcp__petit__")
    arguments = payload.arguments if isinstance(payload.arguments, dict) else {}
    label = coding_agents._describe_tool_call(name, arguments)
    coding_stream.publish_tool(job_id, name)
    coding_stream.add_activity(job_id, "実行: " + label)
    raw = grant["invoke"](name, arguments)
    result_summary = coding_agents._describe_tool_result(name, raw)
    coding_stream.add_activity(job_id, "結果: " + result_summary)
    progress = grant.get("progress")
    if progress is not None:
        coding_agents._emit(progress, "tool_result", result_summary)
    compact = coding_agents._compact_tool_output(name, raw)
    return {
        "isError": bool(isinstance(raw, dict) and raw.get("error")),
        "result": compact,
    }
