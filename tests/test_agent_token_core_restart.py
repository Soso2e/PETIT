"""#604: external agent tokens — Core restart under a pinpoint scope.

``POST /api/agent/core/restart`` is the one setup operation opened to
tokens, under ``core:restart`` only. It reuses the admin restart
mechanism (``core_restart.requested``) but refuses while a coding job
occupies the execution system (``queued`` / ``running``), because a
restart interrupts running jobs and never re-runs them. Admins can add
the scope to an existing token in place (PATCH .../scopes) so the new
scope never forces a reissue.
"""
import threading
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, config, core_restart, db, setup_api
from backend import coding_jobs as jobs
from backend import setup_store as settings

RESTART = "/api/agent/core/restart"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PETIT_SETTINGS_DIR", str(tmp_path / "settings"))
    monkeypatch.delenv("PETIT_BOOTSTRAP_TOKEN", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr("backend.chroma_client.add", Mock())
    monkeypatch.setattr("backend.chroma_client.sync_structured_data", Mock())
    # Never actually restart anything: the request flag is a fresh
    # Event per test and no managed launcher is consuming it.
    monkeypatch.setattr(core_restart, "requested", threading.Event())
    monkeypatch.setattr(core_restart, "managed", True)
    setup_api._attempts.clear()
    settings._sessions.clear()
    db.init_db()
    agent_tokens.ensure_schema()
    jobs.ensure_schema()
    settings.set_password("test-password-1234")
    settings.update({"completed": True})


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(setup_api.router)
    app.include_router(agent_tokens.router)
    app.include_router(agent_tokens.agent_router)
    setup_api.install(app)
    test_client = TestClient(app, headers={"Origin": "http://testserver"})
    login = test_client.post("/api/setup/login", json={"password": "test-password-1234"})
    assert login.status_code == 200
    return test_client


def issue(client, scopes, agent_name="muse"):
    response = client.post(
        "/api/setup/agent-tokens", json={"agent_name": agent_name, "scopes": list(scopes)}
    )
    assert response.status_code == 201, response.text
    return response.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def add_job(status, cancel_requested=0):
    job_id = uuid4().hex
    now = db.now_iso()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO coding_jobs (id, request_id, input_hash, repository, base_commit,"
            " provider, model, goal, status, cancel_requested, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, f"req-{job_id}", "hash", "/tmp/repo", "base", "codex", "auto",
             "goal", status, cancel_requested, now, now),
        )
    return job_id


def audit_rows():
    return agent_tokens.list_audit(agent_name="muse")


def test_restart_requires_the_pinpoint_scope(client):
    created = issue(client, ["*:read", "coding:write"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 403
    assert not core_restart.requested.is_set()


def test_restart_without_jobs_sets_the_existing_request_flag(client):
    created = issue(client, ["core:restart"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["restarting"] is True
    assert body["active_coding_jobs"] == {"queued": 0, "running": 0}
    assert core_restart.requested.is_set()
    rows = [row for row in audit_rows() if row["path"] == RESTART]
    assert rows and rows[0]["status"] == 202 and rows[0]["scope"] == "core:restart"
    assert rows[0]["detail"] == "core_restart"


def test_restart_is_refused_while_a_job_is_running(client):
    add_job("running")
    created = issue(client, ["core:restart"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 409
    assert "running: 1件" in response.json()["detail"]
    assert not core_restart.requested.is_set()
    rows = [row for row in audit_rows() if row["path"] == RESTART]
    assert rows and rows[0]["status"] == 409
    assert rows[0]["detail"] == "core_restart blocked queued=0 running=1"


def test_restart_is_refused_while_a_job_is_queued(client):
    add_job("queued")
    created = issue(client, ["core:restart"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 409
    assert "queued: 1件" in response.json()["detail"]
    assert not core_restart.requested.is_set()


def test_cancel_requested_queued_job_does_not_block(client):
    add_job("queued", cancel_requested=1)
    created = issue(client, ["core:restart"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 202
    assert core_restart.requested.is_set()


def test_decision_waiting_jobs_do_not_block(client):
    for status in ("proposed", "waiting_approval", "ready_for_review", "checks_failed"):
        add_job(status)
    created = issue(client, ["core:restart"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 202, response.text
    assert core_restart.requested.is_set()


def test_restart_requires_the_managed_launcher(client, monkeypatch):
    monkeypatch.setattr(core_restart, "managed", False)
    created = issue(client, ["core:restart"])
    response = client.post(RESTART, headers=bearer(created["token"]))
    assert response.status_code == 409
    assert not core_restart.requested.is_set()


def test_repeated_restart_requests_are_idempotent(client):
    created = issue(client, ["core:restart"])
    headers = bearer(created["token"])
    assert client.post(RESTART, headers=headers).status_code == 202
    assert client.post(RESTART, headers=headers).status_code == 202
    assert core_restart.requested.is_set()


def test_admin_can_add_the_scope_without_reissuing(client):
    created = issue(client, ["tasks:read"])
    headers = bearer(created["token"])
    assert client.post(RESTART, headers=headers).status_code == 403

    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/scopes",
        json={"scopes": ["tasks:read", "core:restart"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["scopes"] == ["core:restart", "tasks:read"]
    # The token value is unchanged: the same plaintext now restarts.
    assert client.post(RESTART, headers=headers).status_code == 202
    assert core_restart.requested.is_set()


def test_scope_replacement_keeps_the_issuance_boundary(client):
    created = issue(client, ["tasks:read"])
    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/scopes",
        json={"scopes": ["*:write"]},
    )
    assert response.status_code == 400
    missing = client.patch(
        "/api/setup/agent-tokens/999999/scopes", json={"scopes": ["core:restart"]}
    )
    assert missing.status_code == 404


def test_tokens_cannot_change_scopes(client):
    created = issue(client, ["core:restart"])
    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/scopes",
        json={"scopes": ["core:restart", "tasks:write"]},
        headers=bearer(created["token"]),
    )
    assert response.status_code == 403
    listed = client.get("/api/setup/agent-tokens").json()["tokens"]
    assert listed[0]["scopes"] == ["core:restart"]
