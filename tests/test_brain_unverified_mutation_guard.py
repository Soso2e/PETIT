"""Regression tests for preventing unverified write/mutation hallucination replies (#571)."""
from __future__ import annotations

import json
import pytest

from backend import (
    brain,
    config,
    conversation_store as store,
    db,
    delegations,
    lmstudio_client,
    request_context,
    tools,
)


def _setup_isolated_db(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test_guard.db")
    monkeypatch.setattr(config, "STREAM_REPLIES", False)
    db.init_db()
    store.ensure_schema()


def test_front_direct_includes_task_write_tools():
    assert "create_task" in delegations.FRONT_DIRECT
    assert "update_task" in delegations.FRONT_DIRECT
    assert "complete_task" in delegations.FRONT_DIRECT


@pytest.mark.parametrize(
    "reply",
    [
        "パスポート発行のタスク、追加しました！\n- パスポート発行する（id=205・High）→ 新規作成済み",
        "カプコン書類郵送、期限を今日（11/30）にしました！\n- カプコン書類郵送（id=206）→ 期限 2026-11-30 に更新",
        "カプコン書類郵送、完了にしました！",
        "パスポート発行のタスクは、実はもう追加済みなんです！",
        "はい、あります！データベース（SQLite）に登録済みです。",
        "パスポート発行のタスクは、PETITのタスクデータベース（SQLite）に追加しています。",
    ],
)
def test_claims_unverified_mutation_detects_hallucinated_writes(reply):
    assert brain._claims_unverified_mutation(reply, []) is True


@pytest.mark.parametrize(
    "reply,used",
    [
        ("こんにちは！今日は何から進めましょうか？", []),
        ("まだ追加していません。追加しておきますか？", []),
        ("データベースには登録されていませんでした。", []),
        ("パスポート発行する、追加しました！", [{"name": "create_task", "arguments": "{}"}]),
        ("完了にしました！", [{"name": "complete_task", "arguments": "{}"}]),
        ("データベース（SQLite）に登録済みです。", [{"name": "get_tasks", "arguments": "{}"}]),
    ],
)
def test_claims_unverified_mutation_allows_safe_or_verified_replies(reply, used):
    assert brain._claims_unverified_mutation(reply, used) is False


def test_brain_run_retries_and_executes_tool_when_model_hallucinates_write(monkeypatch, tmp_path):
    _setup_isolated_db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        lmstudio_client,
        "endpoint",
        lambda route="chat": {"provider": "deepseek", "model": "deepseek-flash", "base_url": "https://example.invalid"},
    )
    monkeypatch.setattr(
        "backend.setup_store.load",
        lambda: {"connected": [], "secrets": {}, "front_brain_provider": "deepseek"},
    )
    monkeypatch.setattr(brain, "schemas", lambda: [
        s for s in tools.openai_tools_schema() if s["function"]["name"] in {"create_task", "get_tasks"}
    ])

    dispatched: list[tuple[str, dict]] = []

    def fake_dispatch(name: str, args: dict) -> str:
        dispatched.append((name, args))
        return json.dumps({"created": True, "task": {"id": 999, "title": args.get("title")}}, ensure_ascii=False)

    monkeypatch.setattr(tools, "dispatch", fake_dispatch)

    responses = iter([
        {"role": "assistant", "content": "パスポート発行のタスク、追加しました！（id=205）"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_create_1",
                    "type": "function",
                    "function": {
                        "name": "create_task",
                        "arguments": json.dumps({"title": "パスポート発行する", "priority": "High"}, ensure_ascii=False),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "パスポート発行する（id=999）を追加しました！"},
    ])
    seen_messages: list[list[dict]] = []

    def fake_chat_completion(messages, **kwargs):
        seen_messages.append([dict(m) for m in messages])
        return next(responses)

    monkeypatch.setattr(lmstudio_client, "chat_completion", fake_chat_completion)

    with request_context.bind(request_id="req-guard-1", session_id="thread-guard-1", is_admin=True, source="web"):
        store.create_thread("thread-guard-1")
        store.accept("thread-guard-1", "req-guard-1", {"message": "パスポート発行するって言うタスク追加"})
        store.claim("req-guard-1")
        result = brain._run("req-guard-1")

    assert len(dispatched) == 1
    assert dispatched[0][0] == "create_task"
    assert dispatched[0][1]["title"] == "パスポート発行する"
    assert result["reply"] == "パスポート発行する（id=999）を追加しました！"
    assert brain.UNVERIFIED_MUTATION_NOTICE not in result["reply"]
    assert any(u["name"] == "create_task" for u in result["used_tools"])
    assert any(
        m.get("role") == "user" and "システム検知" in str(m.get("content") or "")
        for m in seen_messages[1]
    )


def test_brain_run_appends_notice_if_model_still_skips_tool_after_retry(monkeypatch, tmp_path):
    _setup_isolated_db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        lmstudio_client,
        "endpoint",
        lambda route="chat": {"provider": "deepseek", "model": "deepseek-flash", "base_url": "https://example.invalid"},
    )
    monkeypatch.setattr(
        "backend.setup_store.load",
        lambda: {"connected": [], "secrets": {}, "front_brain_provider": "deepseek"},
    )
    monkeypatch.setattr(brain, "schemas", lambda: [
        s for s in tools.openai_tools_schema() if s["function"]["name"] in {"create_task", "get_tasks"}
    ])

    call_count = 0

    def fake_chat_completion(messages, **kwargs):
        nonlocal call_count
        call_count += 1
        return {"role": "assistant", "content": "パスポート発行のタスク、追加しました！（id=205）"}

    monkeypatch.setattr(lmstudio_client, "chat_completion", fake_chat_completion)

    with request_context.bind(request_id="req-guard-2", session_id="thread-guard-2", is_admin=True, source="web"):
        store.create_thread("thread-guard-2")
        store.accept("thread-guard-2", "req-guard-2", {"message": "パスポート発行するって言うタスク追加"})
        store.claim("req-guard-2")
        result = brain._run("req-guard-2")

    assert call_count == 2
    assert result["used_tools"] == []
    assert brain.UNVERIFIED_MUTATION_NOTICE in result["reply"]

    with db.get_connection() as conn:
        events = conn.execute(
            "SELECT type, payload_json FROM turn_events WHERE request_id=? AND type='unverified_mutation_guard' ORDER BY seq",
            ("req-guard-2",),
        ).fetchall()
    assert len(events) == 2
