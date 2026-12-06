"""#608: per-token auto-approval for delegate_coding_task.

An admin may flag a token with ``auto_approve_delegation``. A flagged
token's development-mode ``delegate_coding_task`` then queues without
the approval stop (delegation works on an isolated copy of HEAD and
never pushes/PRs/merges; review happens at ``ready_for_review``), while
the approval-consumption re-validation (live token, scope, repository
allowlist) still runs before queueing. Research mode, unflagged tokens
and every other Tool keep the existing approval flow, and the flag is
admin-managed only — a token can never grant it to itself.
"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, coding_api, config, conversation_api, db, durable_reads, setup_api, tools
from backend import coding_jobs as jobs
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
    monkeypatch.setattr("backend.conversation_api.process", lambda request_id: None)
    monkeypatch.setattr("backend.antigravity_cli.executable", lambda: "synthetic-agy")
    monkeypatch.setattr("backend.codex_brain.executable", lambda: "synthetic-codex")
    setup_api._attempts.clear()
    settings._sessions.clear()
    db.init_db()
    agent_tokens.ensure_schema()
    store.ensure_schema()
    durable_reads.ensure_schema()
    jobs.ensure_schema()
    tools.register_builtin_tools()
    settings.set_password("test-password-1234")
    settings.update({"completed": True})
    jobs._stop.clear()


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


def _make_repo(tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    jobs.git(root, "init", "-q")
    (root / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    jobs.git(root, "add", "--", "main.py")
    jobs.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    return root


@pytest.fixture
def repositories(tmp_path):
    root_a = _make_repo(tmp_path, "repo-a")
    root_b = _make_repo(tmp_path, "repo-b")
    settings.update({"coding_roots": [str(root_a), str(root_b)], "connected": ["codex", "antigravity_cli"],
                     "antigravity_cli_enabled": True})
    return root_a, root_b


def issue(client, scopes, agent_name="muse", repositories=None, auto_approve=None):
    payload = {"agent_name": agent_name, "scopes": list(scopes)}
    if repositories is not None:
        payload["allowed_repositories"] = [str(path) for path in repositories]
    if auto_approve is not None:
        payload["auto_approve_delegation"] = auto_approve
    response = client.post("/api/setup/agent-tokens", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def call(client, token, tool, arguments):
    return client.post(f"/api/agent/tools/{tool}", headers=bearer(token), json=arguments)


def head(root):
    return jobs.git(root, "rev-parse", "HEAD").strip()


def job_rows():
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM coding_jobs").fetchall()]


def pending_approvals():
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM turn_approvals WHERE request_id LIKE 'agent-%' AND status='pending'"
        ).fetchone()[0]


def delegate_args(root, **overrides):
    args = {"repository": str(root), "goal": "委任された作業", "provider": "codex", "base_commit": head(root)}
    args.update(overrides)
    return args


def set_flag(client, token_id, enabled):
    return client.patch(
        f"/api/setup/agent-tokens/{token_id}/auto-approve-delegation",
        json={"auto_approve_delegation": enabled},
    )


# --- Flag administration -------------------------------------------------


def test_flag_is_admin_managed_only(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    # Default is off, at issuance and in the admin listing.
    assert created["auto_approve_delegation"] is False
    listed = client.get("/api/setup/agent-tokens").json()["tokens"]
    assert next(t for t in listed if t["id"] == created["id"])["auto_approve_delegation"] is False

    # The admin can set and clear it without touching the token value.
    response = set_flag(client, created["id"], True)
    assert response.status_code == 200, response.text
    assert response.json()["auto_approve_delegation"] is True
    response = set_flag(client, created["id"], False)
    assert response.status_code == 200
    assert response.json()["auto_approve_delegation"] is False

    # The token itself can never grant itself auto-approval.
    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/auto-approve-delegation",
        headers=bearer(created["token"]),
        json={"auto_approve_delegation": True},
    )
    assert response.status_code == 403
    record = agent_tokens.active_record(created["id"])
    assert record["auto_approve_delegation"] is False

    # Unknown token id is a 404, and issuance may set the flag directly.
    assert set_flag(client, 999999, True).status_code == 404
    flagged = issue(client, ["*:read", "coding:write"], agent_name="flagged", auto_approve=True)
    assert flagged["auto_approve_delegation"] is True


def test_flag_survives_reissue(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a], auto_approve=True)
    reissued = client.post(f"/api/setup/agent-tokens/{created['id']}/reissue")
    assert reissued.status_code == 200, reissued.text
    assert reissued.json()["auto_approve_delegation"] is True


def test_tools_discovery_reports_the_flag(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    response = client.get("/api/agent/tools", headers=bearer(created["token"]))
    assert response.json()["auto_approve_delegation"] is False
    assert set_flag(client, created["id"], True).status_code == 200
    response = client.get("/api/agent/tools", headers=bearer(created["token"]))
    assert response.json()["auto_approve_delegation"] is True


# --- Auto-approved delegation ---------------------------------------------


def test_auto_approved_delegate_queues_without_approval(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    assert set_flag(client, created["id"], True).status_code == 200

    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    assert body["auto_approved"] is True

    # No approval was proposed; the job is queued straight away.
    assert pending_approvals() == 0
    rows = job_rows()
    assert len(rows) == 1
    assert rows[0]["repository"] == str(root_a)
    assert rows[0]["status"] == "queued"
    assert store.load_turn(body["request_id"])["status"] == "completed"

    # The audit trail marks the start as auto-approved.
    audit = client.get("/api/setup/agent-tokens/audit", params={"agent_name": "muse"}).json()["audit"]
    assert any(
        entry["detail"] == "tool=delegate_coding_task auto_approved" and entry["status"] == 200
        for entry in audit
    )


def test_unflagged_delegate_still_waits_for_approval(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])

    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "awaiting_user_approval"
    assert "auto_approved" not in response.json()
    assert job_rows() == []

    # The normal approval flow still consumes it and creates the job.
    result = conversation_api.decide(response.json()["approval_id"], True)
    assert result["status"] == "completed"
    assert len(job_rows()) == 1 and job_rows()[0]["status"] == "queued"


def test_auto_approve_still_blocked_for_unlisted_repository(client, repositories):
    root_a, root_b = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a], auto_approve=True)
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_b))
    assert response.status_code == 400
    assert job_rows() == []
    assert pending_approvals() == 0


def test_auto_approve_revalidation_blocks_when_allowlist_no_longer_covers(client, repositories, monkeypatch):
    """The pre-queue re-validation mirrors approval consumption: if the
    freshest record no longer allows the delegation, nothing is queued
    even though the call-time check passed."""
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a], auto_approve=True)

    real_active_record = agent_tokens.active_record

    def shrunk_record(token_id):
        record = real_active_record(token_id)
        if record is not None:
            record = {**record, "allowed_repositories": []}
        return record

    monkeypatch.setattr(agent_tokens, "active_record", shrunk_record)
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 422, response.text
    assert job_rows() == []
    assert store.load_turn(response.json()["request_id"])["status"] == "failed"


def test_auto_approve_research_mode_still_waits_for_approval(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a], auto_approve=True)
    response = call(
        client, created["token"], "delegate_coding_task", delegate_args(root_a, research=True)
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "awaiting_user_approval"
    assert job_rows() == []


def test_auto_approve_does_not_widen_to_other_tools(client, repositories):
    """The flag is scoped to delegate_coding_task: another confirmation-
    required Tool from the same token still stops at approval."""
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write", "notifications:write"], repositories=[root_a], auto_approve=True)
    response = call(client, created["token"], "create_reminder", {"title": "確認", "trigger_at": "2030-01-01T09:00:00"})
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "awaiting_user_approval"
