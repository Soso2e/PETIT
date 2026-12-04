"""#590: external agent tokens, stage 2 — task creation via the Tool path.

A token holding ``tasks:write`` may POST /api/agent/tasks. The request runs
through the existing Tool execution path (catalog schema validation,
requires_confirmation, brain.execute effect receipts, Notion sync queue);
it is never a direct REST write.
"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, config, db, setup_api, tools
from backend import conversation_store as store
from backend import setup_store as settings


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PETIT_SETTINGS_DIR", str(tmp_path / "settings"))
    monkeypatch.delenv("PETIT_BOOTSTRAP_TOKEN", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr("backend.chroma_client.add", Mock())
    monkeypatch.setattr("backend.chroma_client.sync_structured_data", Mock())
    setup_api._attempts.clear()
    settings._sessions.clear()
    db.init_db()
    agent_tokens.ensure_schema()
    tools.register_builtin_tools()
    settings.set_password("test-password-1234")
    settings.update({"completed": True})


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(setup_api.router)
    app.include_router(agent_tokens.router)
    app.include_router(agent_tokens.agent_router)
    setup_api.install(app)

    @app.get("/api/notifications/tasks")
    def tasks():
        return {"tasks": []}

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


def task_rows(title):
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM tasks_cache WHERE title=?", (title,)).fetchall()]


def test_readonly_token_cannot_create_task(client):
    created = issue(client, ["*:read"])
    response = client.post(
        "/api/agent/tasks",
        headers=bearer(created["token"]),
        json={"title": "読めないはずのタスク", "due_date": "2026-12-09"},
    )
    assert response.status_code == 403
    assert task_rows("読めないはずのタスク") == []


def test_missing_token_cannot_create_task(client):
    fresh = TestClient(client.app, headers={"Origin": "http://testserver"})
    response = fresh.post("/api/agent/tasks", json={"title": "素通りタスク"})
    assert response.status_code == 401
    assert task_rows("素通りタスク") == []


def test_create_task_with_due_date_through_tool_path(client):
    created = issue(client, ["tasks:write"])
    response = client.post(
        "/api/agent/tasks",
        headers=bearer(created["token"]),
        json={"title": "カプコン最終打ち合わせの準備", "due_date": "2026-12-09", "priority": "High"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "created"
    assert body["task"]["title"] == "カプコン最終打ち合わせの準備"
    assert body["task"]["due_date"] == "2026-12-09"

    rows = task_rows("カプコン最終打ち合わせの準備")
    assert len(rows) == 1 and rows[0]["due_date"] == "2026-12-09"

    # The write went through brain.execute: an applied effect receipt exists
    # on the agent's internal Turn.
    with db.get_connection() as conn:
        receipts = conn.execute(
            "SELECT tool, status FROM effect_receipts WHERE request_id=?", (body["request_id"],)
        ).fetchall()
    assert [(row["tool"], row["status"]) for row in receipts] == [("create_task", "applied")]

    # Middleware audit recorded the write with its scope.
    audit = client.get("/api/setup/agent-tokens/audit", params={"agent_name": "muse"}).json()["audit"]
    entries = {(entry["method"], entry["path"], entry["status"], entry["scope"]) for entry in audit}
    assert ("POST", "/api/agent/tasks", 201, "tasks:write") in entries


def test_confirmation_required_tool_stops_at_approval(client, monkeypatch):
    monkeypatch.setattr("backend.tools.requires_confirmation", lambda name: True)
    created = issue(client, ["tasks:write"])
    response = client.post(
        "/api/agent/tasks",
        headers=bearer(created["token"]),
        json={"title": "承認が要るタスク", "due_date": "2026-12-10"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "awaiting_user_approval"

    pending = store.approvals(body["request_id"])
    assert [item["approval_id"] for item in pending] == [body["approval_id"]]
    assert pending[0]["name"] == "create_task"
    assert pending[0]["arguments"]["due_date"] == "2026-12-10"

    # Nothing was executed: no task row and no effect receipt.
    assert task_rows("承認が要るタスク") == []
    with db.get_connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM effect_receipts WHERE request_id=?", (body["request_id"],)
        ).fetchone()[0]
    assert count == 0


def test_unknown_field_is_rejected(client):
    created = issue(client, ["tasks:write"])
    response = client.post(
        "/api/agent/tasks",
        headers=bearer(created["token"]),
        json={"title": "余計な項目つき", "delete_everything": True},
    )
    assert response.status_code == 422
    assert task_rows("余計な項目つき") == []
