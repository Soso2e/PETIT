"""Shared Thread/Turn API; legacy chat is only a synchronous adapter."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import agent_tokens, brain, conversation_store as store, db, lmstudio_client, request_context, turn_stream

router = APIRouter()
log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="petit-turn")


class ThreadCreate(BaseModel):
    id: str | None = Field(default=None, min_length=1, max_length=200)
    title: str = Field(default="", max_length=160)
    source: Literal["web", "desktop", "voice", "discord"] = "web"
    privacy: Literal["standard", "local_only"] = "standard"


class ThreadTitleUpdate(BaseModel):
    title: str = Field(max_length=160)


class TurnCreate(BaseModel):
    request_id: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=20000)
    conversation_mode: Literal["text", "voice"] = "text"


def process(request_id: str) -> dict:
    request_context.forbid_guild_mode("Core Turn")
    if not store.claim(request_id):
        return store.result(request_id)
    # Display-only live progress; the ledger below remains the source of truth.
    turn_stream.open(request_id)
    status = None
    try:
        result = _process_claimed(request_id)
        status = result.get("status")
        return result
    finally:
        turn_stream.close(request_id, status)


def _schedule_title_if_empty(thread_id: str, message: str) -> None:
    from . import thread_titles
    thread_titles.schedule_if_empty(thread_id, message)


def _process_claimed(request_id: str) -> dict:
    row = store.load_turn(request_id)
    payload = json.loads(row["input_json"])
    is_admin = bool(payload.get("is_admin", False))
    try:
        with request_context.bind(request_id=request_id, session_id=row["thread_id"],
                                  conversation_mode=payload.get("conversation_mode", "text"),
                                  is_admin=is_admin,
                                  discord_author_id=payload.get("discord_author_id"),
                                  discord_guild_id=payload.get("discord_guild_id"),
                                  source=payload.get("source", "web")):
            with lmstudio_client.observe_turn():
                attachment_ids = payload.get("attachment_ids") or []
                if attachment_ids:
                    from . import setup_store
                    settings = setup_store.load()
                    if settings["brain_enabled"] and settings.get("brain_transport") == "cli_only":
                        raise lmstudio_client.LMStudioError("CLIのみの画像付き会話は未対応です。画像を外して送信してください。SDK/APIへ自動送信しません。")
                    from . import attachments, vision, vision_reply
                    brain.check_provider(store.thread(row["thread_id"]))
                    turn_stream.phase(request_id, "vision")
                    observations = vision.analyze(attachment_ids, row["thread_id"])
                    turn_stream.phase(request_id, "thinking")
                    data = vision_reply.run_with_images(payload["message"], observations,
                                                         history=store.history(row["thread_id"]))
                    # Observations retain their existing 24h TTL, not a second
                    # permanent copy in the request ledger.
                    data.get("model_route", {}).pop("vision", None)
                    result = store.finish(request_id, data)
                    attachments.save_observations(store.load_turn(request_id)["conversation_id"],
                                                 row["thread_id"], observations)
                    if result["status"] == "completed":
                        _schedule_title_if_empty(row["thread_id"], payload.get("message", ""))
                    return result
                result = brain.run(request_id)
                from . import delegations
                if (result["status"] == "completed" and store.thread(row["thread_id"])["privacy"] != "local_only"
                        and not delegations.is_work_thread(row["thread_id"])):
                    from .chat import _artifact_executor, _persist_chat_artifacts
                    _artifact_executor.submit(_persist_chat_artifacts, store.load_turn(request_id)["conversation_id"],
                        payload["message"], result["reply"], ", ".join(t["name"] for t in result.get("used_tools", [])) or None)
                if result["status"] == "completed":
                    _schedule_title_if_empty(row["thread_id"], payload.get("message", ""))
                return result
    except brain.TurnCancelled as exc:
        return store.finish(request_id, {"reply": "", "error": str(exc)}, status="cancelled")
    except Exception as exc:
        log.warning("turn failed request_id=%s type=%s", request_id, type(exc).__name__)
        error = str(exc) if isinstance(exc, lmstudio_client.LMStudioError) else "会話処理に失敗しました。結果を照会してください。"
        return store.finish(request_id, {"reply": "", "error": error}, status="failed")


def submit(thread_id: str, request_id: str, message: str, *, source="web", conversation_mode="text",
           attachment_ids: list[str] | None = None, is_admin: bool = False, background=False,
           channel_context: str = "", discord_author_id: str | None = None,
           discord_guild_id: str | None = None) -> dict:
    request_context.forbid_guild_mode("Core Turn")
    store.create_thread(thread_id, source=source)
    input_payload = {"message": message, "conversation_mode": conversation_mode,
                     "source": source, "is_admin": is_admin,
                     "attachment_ids": attachment_ids or []}
    if channel_context.strip():
        input_payload["channel_context"] = channel_context.strip()
    if discord_author_id:
        input_payload["discord_author_id"] = str(discord_author_id)
    if discord_guild_id:
        input_payload["discord_guild_id"] = str(discord_guild_id)
    row, created = store.accept(thread_id, request_id, input_payload)
    if created:
        if background:
            _executor.submit(process, request_id)
        else:
            return process(request_id)
    return store.result(request_id)


@router.post("/api/threads", status_code=201)
def create_thread(payload: ThreadCreate) -> dict:
    return store.create_thread(payload.id, source=payload.source, title=payload.title, privacy=payload.privacy)


@router.patch("/api/threads/{thread_id}")
def update_thread(thread_id: str, payload: ThreadTitleUpdate) -> dict:
    return store.update_thread_title(thread_id, payload.title)


@router.get("/api/threads")
def threads(limit: int = 30) -> dict:
    return {"threads": store.list_threads(limit)}


@router.get("/api/threads/{thread_id}/snapshot")
def snapshot(thread_id: str) -> dict:
    return store.snapshot(thread_id)


@router.get("/api/threads/{thread_id}/events")
def events(thread_id: str, after_seq: int = 0) -> dict:
    data = store.snapshot(thread_id, after_seq)
    return {"events": data["events"], "last_seq": data["events"][-1]["seq"] if data["events"] else after_seq}


@router.post("/api/threads/{thread_id}/turns", status_code=202)
def submit_turn(thread_id: str, payload: TurnCreate, request: Request) -> dict:
    from . import setup_store as settings
    is_admin = settings.valid_session(request.cookies.get("petit_admin", ""))
    store.thread(thread_id)
    return submit(thread_id, payload.request_id, payload.message,
                  conversation_mode=payload.conversation_mode, is_admin=is_admin, background=True)


@router.get("/api/turns/{request_id}")
def get_turn(request_id: str) -> dict:
    return store.result(request_id)


TERMINAL_STATUSES = {"completed", "failed", "cancelled", "waiting_approval"}
STREAM_TICK_SECONDS = 0.1
STREAM_WAIT_FOR_TURN_SECONDS = 15.0
STREAM_MAX_SECONDS = 600.0


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _ledger_status(request_id: str) -> str | None:
    try:
        return store.load_turn(request_id)["status"]
    except HTTPException:
        return None


@router.get("/api/turns/{request_id}/stream")
async def stream_turn(request_id: str, request: Request) -> StreamingResponse:
    """Display-only progress (SSE). The final result stays in /api/turns/{id}.

    The client may connect before /api/chat creates the Turn; it is awaited briefly.
    Drafts are sent as ``append`` or as a full ``text`` replacement after a reset.
    """
    async def events():
        started = last_sent = time.monotonic()
        ledger_checked = 0.0
        sent_text, sent_version = "", None
        yield "retry: 3000\n\n"
        while time.monotonic() - started < STREAM_MAX_SECONDS:
            if await request.is_disconnected():
                return
            now = time.monotonic()
            snap = turn_stream.snapshot(request_id)
            if snap is not None:
                if snap["version"] != sent_version:
                    sent_version = snap["version"]
                    data = {"phase": snap["phase"], "tool": snap["tool"], "round": snap["round"]}
                    text = snap["text"]
                    if text.startswith(sent_text):
                        if len(text) > len(sent_text):
                            data["append"] = text[len(sent_text):]
                    else:
                        data["text"] = text
                    sent_text = text
                    yield _sse("progress", data)
                    last_sent = now
                if snap["closed"]:
                    yield _sse("end", {"status": snap["status"]})
                    return
            elif now - ledger_checked >= 1.0:
                ledger_checked = now
                status = await asyncio.to_thread(_ledger_status, request_id)
                if status in TERMINAL_STATUSES:
                    yield _sse("end", {"status": status})
                    return
                if status is None and now - started > STREAM_WAIT_FOR_TURN_SECONDS:
                    yield _sse("end", {"status": "not_found"})
                    return
                if status and sent_version is None:
                    sent_version = -1
                    yield _sse("progress", {"phase": "queued" if status == "queued" else "thinking",
                                            "tool": None, "round": 0})
                    last_sent = now
            if now - last_sent > 15:
                yield ": keepalive\n\n"
                last_sent = now
            await asyncio.sleep(STREAM_TICK_SECONDS)
        yield _sse("end", {"status": "stream_timeout"})

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/api/turns/{request_id}/cancel")
def cancel_turn(request_id: str) -> dict:
    row = store.load_turn(request_id)
    with db.get_connection() as connection:
        connection.execute("UPDATE turns SET cancel_requested=1 WHERE request_id=?", (request_id,))
        if row["status"] in {"queued", "waiting_approval"}:
            connection.execute("UPDATE turns SET status='cancelled' WHERE request_id=?", (request_id,))
            connection.execute("UPDATE turn_approvals SET status='rejected' WHERE request_id=? AND status='pending'",
                               (request_id,))
        store.event(connection, row["thread_id"], request_id, "cancel_requested", {})
    return store.result(request_id)


def _decide_agent_turn(request_id: str, row: dict, item: dict, call: dict, arguments: dict,
                       approved: bool, token_id: int) -> dict:
    """Consume an approval for an external-agent Turn (#597 review fix).

    An agent Turn holds exactly one proposed Tool call. Only that Tool,
    with the arguments recorded at proposal time, may run — the Turn is
    never continued with ``brain.run``, which would let the model call
    further Tools with admin rights beyond the agent's scopes. The
    originating token is re-verified first: a token revoked (or stripped
    of the Tool's scope) after proposing blocks execution entirely.
    """
    used_tools = json.loads(row["result_json"]).get("used_tools", [])
    if not approved:
        return store.finish(
            request_id,
            {"reply": "", "used_tools": used_tools,
             "error": "ユーザーが承認しなかったため実行しませんでした。"},
            status="cancelled",
        )
    blocked = agent_tokens.approval_block_reason(token_id, item["tool"], arguments)
    if blocked is not None:
        return store.finish(
            request_id,
            {"reply": "", "used_tools": used_tools, "error": blocked},
            status="failed",
        )
    raw = brain.execute(request_id, call, arguments)
    messages = json.loads(row["messages_json"] or "[]")
    for message in messages:
        if message.get("role") == "tool" and message.get("tool_call_id") == item["call_id"]:
            message["content"] = brain.compact(raw, item["tool"])
    store.save_messages(request_id, messages)
    if store.approvals(request_id):
        with db.get_connection() as connection:
            connection.execute("UPDATE turns SET status='waiting_approval' WHERE request_id=?", (request_id,))
        return store.result(request_id)
    failed = brain.failed(raw)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = {}
    error = str(value.get("error") or f"{item['tool']}_failed") if isinstance(value, dict) else f"{item['tool']}_failed"
    return store.finish(
        request_id,
        {
            "reply": "" if failed else f"承認され、外部エージェントの{item['tool']}を実行しました。",
            "used_tools": used_tools,
            **({"error": error} if failed else {}),
        },
        status="failed" if failed else "completed",
    )


def decide(approval_id: str, approved: bool) -> dict | None:
    item = store.approval(approval_id)
    if item is None:
        return None
    request_id = item["request_id"]
    row = store.load_turn(request_id)
    with db.write_transaction() as connection:
        current = connection.execute("SELECT * FROM turn_approvals WHERE id=?", (approval_id,)).fetchone()
        if current["status"] != "pending":
            return store.result(request_id)
        if current["expires_at"] < time.time():
            connection.execute("UPDATE turn_approvals SET status='expired' WHERE id=?", (approval_id,))
            return store.finish(request_id, {"reply": "", "error": "承認の期限が切れました。"}, status="cancelled")
        busy = connection.execute(
            "SELECT request_id FROM turns WHERE thread_id=? AND status IN ('queued','running')",
            (row["thread_id"],)).fetchone()
        if busy:
            raise HTTPException(429, {"error": "thread_busy", "request_id": busy["request_id"]})
        connection.execute("UPDATE turn_approvals SET status=? WHERE id=?",
                           ("approved" if approved else "rejected", approval_id))
        connection.execute("UPDATE turns SET status='running' WHERE request_id=?", (request_id,))
    call = {"id": item["call_id"], "function": {"name": item["tool"]}}
    arguments = json.loads(item["arguments_json"])
    try:
        payload = json.loads(row["input_json"] or "{}")
        source = payload.get("source") or ("discord" if str(row["thread_id"]).startswith("discord:") else "web")
        with request_context.bind(
            request_id=request_id,
            session_id=row["thread_id"],
            is_admin=True,
            discord_author_id=payload.get("discord_author_id"),
            discord_guild_id=payload.get("discord_guild_id"),
            source=source,
        ):
            messages = json.loads(row["messages_json"] or "[]")
            token_id = agent_tokens.thread_token_id(row["thread_id"])
            if token_id is not None:
                # External-agent Turn: run only the approved Tool, under
                # the token's re-verified scopes, and finish — never
                # continue the Turn with brain.run (admin Tool access).
                return _decide_agent_turn(request_id, row, item, call, arguments, approved, token_id)
            raw = brain.execute(request_id, call, arguments) if approved else store.encode({"status": "cancelled_by_user"})
            # Replace only the matching pending result; retain every other call.
            for message in messages:
                if message.get("role") == "tool" and message.get("tool_call_id") == item["call_id"]:
                    message["content"] = brain.compact(raw, item["tool"])
            store.save_messages(request_id, messages)
            if store.approvals(request_id):
                with db.get_connection() as connection:
                    connection.execute("UPDATE turns SET status='waiting_approval' WHERE request_id=?", (request_id,))
                return store.result(request_id)
            used_tools = json.loads(row["result_json"]).get("used_tools", [])
            from . import delegations
            if delegations.is_work_thread(row["thread_id"]):
                return delegations.resume(request_id, lambda: _continue(request_id, row["thread_id"], messages, used_tools))
            return brain.run(request_id, messages=messages, used_tools=used_tools)
    except Exception as exc:
        error = str(exc) if isinstance(exc, lmstudio_client.LMStudioError) else "承認後の結果生成に失敗しました。操作結果を照会してください。"
        return store.finish(request_id, {"reply": "", "error": error}, status="failed")


def _continue(request_id: str, thread_id: str, messages: list, used_tools: list) -> dict:
    """Delegated work continues after approval on its own worker."""
    try:
        with request_context.bind(request_id=request_id, session_id=thread_id, is_admin=True):
            return brain.run(request_id, messages=messages, used_tools=used_tools)
    except brain.TurnCancelled as exc:
        return store.finish(request_id, {"reply": "", "error": str(exc)}, status="cancelled")
    except Exception as exc:
        error = str(exc) if isinstance(exc, lmstudio_client.LMStudioError) else "承認後の結果生成に失敗しました。操作結果を照会してください。"
        return store.finish(request_id, {"reply": "", "error": error}, status="failed")
