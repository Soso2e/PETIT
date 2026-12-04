"""#597: external agent tokens, stage 3 — generic Tool calls and scoped REST writes.

A token may call the whitelisted write Tools through
``POST /api/agent/tools/{tool}`` when it holds the Tool's scope. Execution
goes through the existing Tool path (catalog schema validation,
requires_confirmation proposals, brain.execute effect receipts). The few
writes without a Tool counterpart (conversation threads/turns, agent-task
cancellation) are opened as scoped REST paths, and coding reads work with
``coding:read`` despite the coding router's own admin dependency.
"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, coding_api, config, conversation_api, db, durable_reads, setup_api, tools
from backend import coding_jobs as coding_job_store
from backend import conversation_store as store
from backend import setup_store as settings


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PETIT_SETTINGS_DIR", str(tmp_path / "settings"))
    monkeypatch.delenv("PETIT_BOOTSTRAP_TOKEN", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path / "storage")
    monkeypatch.setattr("backend.chroma_client.add", Mock())
    monkeypatch.setattr("backend.chroma_client.sync_structured_data", Mock())
    # Never actually run a Brain turn for conversation tests.
    monkeypatch.setattr("backend.conversation_api.process", lambda request_id: None)
    setup_api._attempts.clear()
    settings._sessions.clear()
    db.init_db()
    agent_tokens.ensure_schema()
    store.ensure_schema()
    durable_reads.ensure_schema()
    coding_job_store.ensure_schema()
    tools.register_builtin_tools()
    settings.set_password("test-password-1234")
    settings.update({"completed": True})


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(setup_api.router)
    app.include_router(agent_tokens.router)
    app.include_router(agent_tokens.agent_router)
    app.include_router(coding_api.router)
    app.include_router(durable_reads.router)
    app.include_router(conversation_api.router)
    setup_api.install(app)
    test_client = TestClient(app, headers={"Origin": "http://testserver"})
    login = test_client.post("/api/setup/login", json={"password": "test-password-1234"})
    assert login.status_code == 200
    return test_client


def issue(client, scopes, agent_name="muse"):
    response = client.post("/api/setup/agent-tokens", json={"agent_name": agent_name, "scopes": list(scopes)})
    assert response.status_code == 201, response.text
    return response.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def call(client, token, tool, arguments):
    return client.post(f"/api/agent/tools/{tool}", headers=bearer(token), json=arguments)


def task_rows(title):
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM tasks_cache WHERE title=?", (title,)).fetchall()]


def test_create_update_complete_task_via_tool_calls(client):
    created = issue(client, ["tasks:write"])
    token = created["token"]

    response = call(client, token, "create_task", {"title": "汎用経路のタスク", "due_date": "2026-12-09"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed" and body["result"]["created"] is True

    response = call(client, token, "complete_task", {"title_query": "汎用経路のタスク"})
    assert response.status_code == 200, response.text
    rows = task_rows("汎用経路のタスク")
    assert len(rows) == 1 and str(rows[0]["status"]).lower() in {"done", "完了"}

    # Audit names the Tool and the outcome status.
    audit = client.get("/api/setup/agent-tokens/audit", params={"agent_name": "muse"}).json()["audit"]
    details = {(entry["detail"], entry["status"], entry["scope"]) for entry in audit}
    assert ("tool=create_task", 200, "tasks:write") in details
    assert ("tool=complete_task", 200, "tasks:write") in details


def test_tool_call_requires_the_matching_scope(client):
    created = issue(client, ["tasks:write"])
    response = call(client, created["token"], "save_memory", {"content": "覚えてはいけない"})
    assert response.status_code == 403
    with db.get_connection() as conn:
        count = conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
    assert count == 0

    readonly = issue(client, ["*:read"], agent_name="reader")
    response = call(client, readonly["token"], "update_task", {"title_query": "x", "title": "y"})
    assert response.status_code == 403


def test_unlisted_and_unknown_tools_are_rejected(client):
    created = issue(client, sorted(agent_tokens.WRITE_SCOPES) + ["*:read"])
    # Public in chat but deliberately not open to tokens.
    for tool in ("write_home_file", "update_persona_file", "register_project", "send_discord_file"):
        response = call(client, created["token"], tool, {})
        assert response.status_code == 403, tool
    response = call(client, created["token"], "no_such_tool", {})
    assert response.status_code == 403


def test_unknown_argument_is_rejected_by_catalog_schema(client):
    created = issue(client, ["tasks:write"])
    response = call(client, created["token"], "create_task", {"title": "変な引数", "delete_everything": True})
    assert response.status_code == 400
    assert task_rows("変な引数") == []


def test_confirmation_tool_stops_at_approval(client):
    created = issue(client, ["schedule:write"])
    response = call(
        client,
        created["token"],
        "add_schedule",
        {"title": "承認が要る予定", "start_time": "2026-12-09T15:00:00+09:00"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "awaiting_user_approval"

    pending = store.approvals(body["request_id"])
    assert [item["approval_id"] for item in pending] == [body["approval_id"]]
    assert pending[0]["name"] == "add_schedule"

    # Nothing executed: no local event, no effect receipt.
    with db.get_connection() as conn:
        events = conn.execute(
            "SELECT COUNT(*) FROM calendar_events_cache WHERE title=?", ("承認が要る予定",)
        ).fetchone()[0]
        receipts = conn.execute(
            "SELECT COUNT(*) FROM effect_receipts WHERE request_id=?", (body["request_id"],)
        ).fetchone()[0]
    assert events == 0 and receipts == 0


def test_add_schedule_rejects_nonlocal_destination(client):
    created = issue(client, ["schedule:write"])
    response = call(
        client,
        created["token"],
        "add_schedule",
        {"title": "外部カレンダー宛て", "start_time": "2026-12-09T15:00:00+09:00", "destination": "google"},
    )
    assert response.status_code == 400


def test_work_session_and_memory_tools(client):
    created = issue(client, ["tasks:write", "work:write", "memory:write"])
    token = created["token"]

    # start_work_session attaches to an existing task; create it first.
    response = call(client, token, "create_task", {"title": "外部からの作業"})
    assert response.status_code == 200, response.text

    response = call(client, token, "start_work_session", {"task": "外部からの作業"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["started"] is True

    response = call(client, token, "update_work_session", {"action": "end"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["updated"] is True

    response = call(client, token, "save_memory", {"content": "外部エージェント経由の記憶"})
    assert response.status_code == 200, response.text
    with db.get_connection() as conn:
        rows = conn.execute("SELECT content FROM memory").fetchall()
    assert [row["content"] for row in rows] == ["外部エージェント経由の記憶"]


def test_background_research_start_and_rest_cancel(client):
    created = issue(client, ["jobs:write"])
    token = created["token"]

    response = call(client, token, "delegate_background_research", {"kind": "news", "query": "明日の天気"})
    assert response.status_code == 200, response.text
    job_id = response.json()["result"]["id"]

    # Cancellation has no Tool; the scoped REST path covers it.
    response = client.post(f"/api/agent-tasks/{job_id}/cancel", headers=bearer(token))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"

    # Submission via REST stays closed even with jobs:write (the Tool is
    # the start path), and cancellation without the scope is refused.
    response = client.post("/api/agent-tasks", headers=bearer(token), json={"kind": "news", "query": "x"})
    assert response.status_code == 403
    other = issue(client, ["tasks:write"], agent_name="other")
    response = client.post(f"/api/agent-tasks/{job_id}/cancel", headers=bearer(other["token"]))
    assert response.status_code == 403


def test_coding_read_works_with_token(client):
    created = issue(client, ["coding:read"])
    response = client.get("/api/coding/jobs", headers=bearer(created["token"]))
    assert response.status_code == 200, response.text

    other = issue(client, ["tasks:read"], agent_name="other")
    assert client.get("/api/coding/jobs", headers=bearer(other["token"])).status_code == 403

    fresh = TestClient(client.app, headers={"Origin": "http://testserver"})
    assert fresh.get("/api/coding/jobs").status_code == 401
    # Admin session behaviour is unchanged.
    assert client.get("/api/coding/jobs").status_code == 200


def test_conversations_write_creates_thread_and_non_admin_turn(client):
    created = issue(client, ["conversations:write"])
    token = created["token"]
    # A token-only client (no admin cookie): external agents hold no
    # session, and the assertions below pin what a token alone can do.
    anon = TestClient(client.app, headers={"Origin": "http://testserver"})

    response = anon.post("/api/threads", headers=bearer(token), json={"id": "agent-thread-1", "title": "外部から"})
    assert response.status_code == 201, response.text

    response = anon.post(
        "/api/threads/agent-thread-1/turns",
        headers=bearer(token),
        json={"request_id": "agent-turn-1", "message": "こんにちは"},
    )
    assert response.status_code == 202, response.text

    # The Turn is stored as a non-admin conversation: the chat path grants
    # is_admin from the admin cookie only, so a token can talk but can
    # never reach Tools through conversation.
    import json as json_module

    turn = store.load_turn("agent-turn-1")
    payload = json_module.loads(turn["input_json"])
    assert payload["is_admin"] is False

    readonly = issue(client, ["*:read"], agent_name="reader")
    response = anon.post("/api/threads", headers=bearer(readonly["token"]), json={"id": "agent-thread-2"})
    assert response.status_code == 403


def _propose_schedule(client, token, title):
    response = call(
        client, token, "add_schedule",
        {"title": title, "start_time": "2026-12-09T15:00:00+09:00"},
    )
    assert response.status_code == 202, response.text
    return response.json()


def _schedule_event_count(title):
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM calendar_events_cache WHERE title=?", (title,)
        ).fetchone()[0]


def test_approved_agent_tool_runs_once_without_brain_continuation(client, monkeypatch):
    """Review fix (#597): approving an agent proposal runs only that Tool.

    The Turn must not continue with brain.run afterwards — that would let
    the model call further Tools with admin rights beyond the token's
    scopes.
    """
    created = issue(client, ["schedule:write"])
    body = _propose_schedule(client, created["token"], "承認フローの予定")

    run = Mock(side_effect=AssertionError("agent Turn must not continue with brain.run"))
    monkeypatch.setattr("backend.brain.run", run)

    result = conversation_api.decide(body["approval_id"], True)
    assert result["status"] == "completed"
    run.assert_not_called()
    assert _schedule_event_count("承認フローの予定") == 1
    with db.get_connection() as conn:
        receipts = conn.execute(
            "SELECT COUNT(*) FROM effect_receipts WHERE request_id=?", (body["request_id"],)
        ).fetchone()[0]
    assert receipts == 1


def test_approved_agent_tool_not_executed_after_token_revoked(client):
    """Review fix (#597): the token is re-verified when approval is consumed."""
    created = issue(client, ["schedule:write"])
    body = _propose_schedule(client, created["token"], "失効後の予定")

    assert client.post(f"/api/setup/agent-tokens/{created['id']}/revoke").status_code == 200

    result = conversation_api.decide(body["approval_id"], True)
    assert result["status"] == "failed"
    assert _schedule_event_count("失効後の予定") == 0
    with db.get_connection() as conn:
        receipts = conn.execute(
            "SELECT COUNT(*) FROM effect_receipts WHERE request_id=?", (body["request_id"],)
        ).fetchone()[0]
    assert receipts == 0


def test_approved_agent_tool_not_executed_after_scope_removed(client):
    """Review fix (#597): losing the Tool's scope after proposing blocks it."""
    created = issue(client, ["schedule:write"])
    body = _propose_schedule(client, created["token"], "スコープ喪失の予定")

    with db.get_connection() as conn:
        conn.execute("UPDATE agent_tokens SET scopes=? WHERE id=?", ('["tasks:write"]', created["id"]))

    result = conversation_api.decide(body["approval_id"], True)
    assert result["status"] == "failed"
    assert _schedule_event_count("スコープ喪失の予定") == 0


def test_rejected_agent_tool_finishes_cancelled_without_execution(client, monkeypatch):
    created = issue(client, ["schedule:write"])
    body = _propose_schedule(client, created["token"], "却下される予定")

    run = Mock(side_effect=AssertionError("agent Turn must not continue with brain.run"))
    monkeypatch.setattr("backend.brain.run", run)

    result = conversation_api.decide(body["approval_id"], False)
    assert result["status"] == "cancelled"
    run.assert_not_called()
    assert _schedule_event_count("却下される予定") == 0


def test_validation_failure_does_not_block_the_token(client):
    """Review fix (#597): a failed call must close its Turn.

    A Turn stranded in 'running' makes store.accept reject every later
    call on the agent's Thread with 429 (thread_busy), so one bad
    argument would block the token permanently.
    """
    created = issue(client, ["tasks:write"])
    token = created["token"]

    response = call(client, token, "create_task", {"title": "壊れる引数", "delete_everything": True})
    assert response.status_code == 400
    assert task_rows("壊れる引数") == []

    thread_id = f"agent-token-{created['id']}"
    with db.get_connection() as conn:
        stuck = conn.execute(
            "SELECT COUNT(*) FROM turns WHERE thread_id=? AND status IN ('queued','running')",
            (thread_id,),
        ).fetchone()[0]
        failed = conn.execute(
            "SELECT COUNT(*) FROM turns WHERE thread_id=? AND status='failed'", (thread_id,)
        ).fetchone()[0]
    assert stuck == 0 and failed == 1

    response = call(client, token, "create_task", {"title": "復旧後のタスク"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"


def test_setup_and_token_management_stay_admin_only(client):
    created = issue(client, sorted(agent_tokens.WRITE_SCOPES) + ["*:read"])
    headers = bearer(created["token"])
    assert client.get("/api/setup/agent-tokens", headers=headers).status_code == 403
    assert client.post("/api/setup/agent-tokens", headers=headers, json={"agent_name": "x", "scopes": ["*:read"]}).status_code == 403
    assert client.get("/api/setup/core", headers=headers).status_code == 403
