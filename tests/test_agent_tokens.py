"""#584: external agent tokens — read-only, scoped, revocable, audited."""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, config, db, setup_api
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
    settings.set_password("test-password-1234")
    settings.update({"completed": True})


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(setup_api.router)
    app.include_router(agent_tokens.router)
    setup_api.install(app)

    @app.get("/api/notifications/tasks")
    def tasks():
        return {"tasks": []}

    @app.get("/api/briefing")
    def briefing():
        return {"briefing": {}}

    @app.post("/api/notifications/tasks")
    def create_task():
        return {"created": True}

    test_client = TestClient(app, headers={"Origin": "http://testserver"})
    login = test_client.post("/api/setup/login", json={"password": "test-password-1234"})
    assert login.status_code == 200
    return test_client


def issue(
    client,
    scopes=("tasks:read",),
    agent_name="muse",
    allowed_repositories=None,
    auto_approve_delegation=False,
):
    payload = {"agent_name": agent_name, "scopes": list(scopes)}
    if allowed_repositories is not None:
        payload["allowed_repositories"] = list(allowed_repositories)
    if auto_approve_delegation:
        payload["auto_approve_delegation"] = True
    response = client.post("/api/setup/agent-tokens", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_issue_returns_plaintext_once_and_stores_only_hash(client):
    created = issue(client)
    assert created["token"].startswith(agent_tokens.TOKEN_PREFIX)
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM agent_tokens WHERE id=?", (created["id"],)).fetchone()
    assert row["token_hash"] != created["token"]
    assert created["token"] not in row["token_hash"]
    assert created["token"] not in (row["token_prefix"] or "")
    listed = client.get("/api/setup/agent-tokens").json()["tokens"]
    assert listed[0]["agent_name"] == "muse" and "token" not in listed[0] and "token_hash" not in listed[0]


def test_token_reads_only_its_scope(client):
    created = issue(client)
    headers = bearer(created["token"])
    assert client.get("/api/notifications/tasks", headers=headers).status_code == 200
    # Another resource is outside the granted scope.
    assert client.get("/api/briefing", headers=headers).status_code == 403
    # The token management API itself is admin-only.
    assert client.get("/api/setup/agent-tokens", headers=headers).status_code in {401, 403}


def test_token_cannot_write(client):
    created = issue(client, scopes= ["*:read"])
    response = client.post("/api/notifications/tasks", headers=bearer(created["token"]), json={})
    assert response.status_code == 403


def test_write_scope_issuance_rules(client):
    # Stage 3 (#597): the nine catalogued write scopes are issuable, but
    # wildcard writes and unknown scopes stay unissuable — an "everything"
    # token enumerates its scopes explicitly.
    for scopes in (["*:write"], ["*:*"], ["unknown:write"], ["tasks:delete"]):
        response = client.post("/api/setup/agent-tokens", json={"agent_name": "muse", "scopes": scopes})
        assert response.status_code == 400, scopes
    created = issue(client, scopes=sorted(agent_tokens.WRITE_SCOPES))
    assert created["scopes"] == sorted(agent_tokens.WRITE_SCOPES)


def test_missing_and_invalid_tokens_are_401(client):
    fresh = TestClient(client.app, headers={"Origin": "http://testserver"})
    assert fresh.get("/api/notifications/tasks").status_code == 401
    assert fresh.get("/api/notifications/tasks", headers=bearer("petit_agent_nope")).status_code == 401
    # An invalid agent token fails closed even alongside an admin session.
    assert client.get("/api/notifications/tasks", headers=bearer("petit_agent_nope")).status_code == 401


def test_revoke_then_reissue(client):
    created = issue(client)
    headers = bearer(created["token"])
    assert client.get("/api/notifications/tasks", headers=headers).status_code == 200

    assert client.post(f"/api/setup/agent-tokens/{created['id']}/revoke").status_code == 200
    assert client.get("/api/notifications/tasks", headers=headers).status_code == 401

    reissued = client.post(f"/api/setup/agent-tokens/{created['id']}/reissue")
    assert reissued.status_code == 200
    new_token = reissued.json()["token"]
    assert new_token != created["token"]
    assert client.get("/api/notifications/tasks", headers=bearer(new_token)).status_code == 200
    assert client.get("/api/notifications/tasks", headers=headers).status_code == 401


def test_audit_records_agent_requests(client):
    created = issue(client)
    headers = bearer(created["token"])
    client.get("/api/notifications/tasks", headers=headers)
    client.get("/api/briefing", headers=headers)
    audit = client.get("/api/setup/agent-tokens/audit", params={"agent_name": "muse"}).json()["audit"]
    entries = {(entry["method"], entry["path"], entry["status"]) for entry in audit}
    assert ("GET", "/api/notifications/tasks", 200) in entries
    assert ("GET", "/api/briefing", 403) in entries
    assert all(entry["agent_name"] == "muse" for entry in audit)


def test_admin_auth_still_required_and_works(client):
    fresh = TestClient(client.app, headers={"Origin": "http://testserver"})
    assert fresh.get("/api/setup/agent-tokens").status_code == 401
    assert fresh.get("/api/notifications/tasks").status_code == 401
    # Admin session (logged in by the fixture) still reaches protected reads.
    assert client.get("/api/notifications/tasks").status_code == 200


def test_scope_helpers():
    assert agent_tokens.required_scope("/api/notifications/tasks/12") == "tasks:read"
    assert agent_tokens.required_scope("/api/coding/jobs") == "coding:read"
    assert agent_tokens.required_scope("/api/setup/config") is None
    assert agent_tokens.has_scope(["*:read"], "coding:read")
    assert agent_tokens.has_scope(["tasks:read"], "tasks:read")
    assert not agent_tokens.has_scope(["tasks:read"], "coding:read")
    # *:read never covers a write; write scopes cover only themselves.
    assert not agent_tokens.has_scope(["*:read"], "tasks:write")
    assert agent_tokens.has_scope(["tasks:write"], "tasks:write")
    assert not agent_tokens.has_scope(["tasks:write"], "coding:write")
    assert agent_tokens.required_scope_for("POST", "/api/agent/tasks") == "tasks:write"
    assert agent_tokens.required_scope_for("POST", "/api/notifications/tasks") is None
    assert agent_tokens.required_scope_for("GET", "/api/notifications/tasks") == "tasks:read"
    # Stage 3 (#597): generic Tool calls resolve their scope per Tool.
    assert agent_tokens.required_scope_for("POST", "/api/agent/tools/update_task") == "tasks:write"
    assert agent_tokens.required_scope_for("POST", "/api/agent/tools/add_schedule") == "schedule:write"
    assert agent_tokens.required_scope_for("POST", "/api/agent/tools/write_home_file") is None
    assert agent_tokens.required_scope_for("POST", "/api/agent/tools/no_such_tool") is None
    assert agent_tokens.required_scope_for("POST", "/api/agent/tools/") is None
    # REST writes without a Tool counterpart.
    assert agent_tokens.required_scope_for("POST", "/api/threads") == "conversations:write"
    assert agent_tokens.required_scope_for("POST", "/api/threads/abc/turns") == "conversations:write"
    assert agent_tokens.required_scope_for("PATCH", "/api/threads/abc") == "conversations:write"
    assert agent_tokens.required_scope_for("POST", "/api/turns/req-1/cancel") == "conversations:write"
    assert agent_tokens.required_scope_for("POST", "/api/agent-tasks/3/cancel") == "jobs:write"
    assert agent_tokens.required_scope_for("POST", "/api/agent-tasks") is None
    assert agent_tokens.validate_scopes(["tasks:write"]) == ["tasks:write"]
    assert agent_tokens.validate_scopes(["schedule:write"]) == ["schedule:write"]
    with pytest.raises(ValueError):
        agent_tokens.validate_scopes(["*:write"])
    assert agent_tokens.required_scope_for("POST", "/api/agent/tools/complete_coding_task") == "coding:write"
    assert agent_tokens.required_scope_for("POST", "/api/coding/jobs/job-1/complete") == "coding:write"
    assert agent_tokens.required_scope_for("POST", "/api/coding/jobs/job-1/sync-pr") == "coding:write"
    assert agent_tokens.required_scope_for("POST", "/api/coding/jobs/sync-prs") == "coding:write"


def test_agent_token_complete_coding_task_via_tool_and_rest(client, tmp_path, monkeypatch):
    from backend import coding_api, coding_jobs as jobs, development_models

    repo = tmp_path / "repo"
    repo.mkdir()
    settings.update({"coding_roots": [str(repo)]})
    jobs.ensure_schema()
    monkeypatch.setattr(development_models, "select", lambda *a, **kw: ("codex", "test-model", {"model_key": "codex_sol"}))

    app = client.app
    app.include_router(agent_tokens.agent_router)
    app.include_router(coding_api.router)

    muse_write = issue(client, scopes=("coding:read", "coding:write"), agent_name="Muse")
    muse_read = issue(client, scopes=("coding:read",), agent_name="MuseReader")

    # Tool discovery includes complete_coding_task for coding:write token
    tools_res = client.get("/api/agent/tools", headers=bearer(muse_write["token"]))
    assert tools_res.status_code == 200
    assert any(item["name"] == "complete_coding_task" for item in tools_res.json()["tools"])

    # 1. Close via Tool call (POST /api/agent/tools/complete_coding_task)
    j1 = jobs.create_development("agent-complete-1", str(repo), "Goal 1", direct=True)
    jobs.finish(j1["id"], "checks_failed", summary="Investigated", checks={"ok": False, "tests": "not_verified"})

    # Read-only token is forbidden
    assert client.post(
        "/api/agent/tools/complete_coding_task",
        json={"job_id": j1["id"], "reason": "denied"},
        headers=bearer(muse_read["token"]),
    ).status_code == 403

    tool_res = client.post(
        "/api/agent/tools/complete_coding_task",
        json={"job_id": j1["id"], "reason": "調査報告のみ完了済み"},
        headers=bearer(muse_write["token"]),
    )
    assert tool_res.status_code == 200, tool_res.text
    loaded1 = jobs.get(j1["id"])
    assert loaded1["status"] == "completed"
    assert loaded1["review_note"] == "調査報告のみ完了済み"
    assert loaded1["reviewed_by"] == "agent:Muse"

    # 2. Close via direct REST API (POST /api/coding/jobs/{job_id}/complete)
    j2 = jobs.create_development("agent-complete-2", str(repo), "Goal 2", direct=True)
    jobs.finish(j2["id"], "interrupted", summary="Interrupted", checks={"ok": True, "tests": "not_verified"})

    assert client.post(
        f"/api/coding/jobs/{j2['id']}/complete",
        json={"reason": "denied"},
        headers=bearer(muse_read["token"]),
    ).status_code == 403

    rest_res = client.post(
        f"/api/coding/jobs/{j2['id']}/complete",
        json={"reason": "PR #185マージ確認"},
        headers=bearer(muse_write["token"]),
    )
    assert rest_res.status_code == 200, rest_res.text
    body2 = rest_res.json()
    assert body2["status"] == "completed"
    assert body2["review_note"] == "PR #185マージ確認"
    assert body2["reviewed_by"] == "agent:Muse"
    assert agent_tokens.audit_detail_for("POST", "/api/coding/jobs/job-1/complete") == "complete_job=job-1"
    assert agent_tokens.audit_detail_for("POST", "/api/coding/jobs/job-1/pre-review") == "pre_review_job=job-1"


def test_external_delegation_schedules_thread_title_refinement(client, tmp_path, monkeypatch):
    import subprocess
    from unittest.mock import patch

    from backend import (
        coding_api,
        coding_jobs as jobs,
        conversation_store as store,
        development_models,
        thread_titles,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    settings.update({"coding_roots": [str(repo)]})
    jobs.ensure_schema()
    monkeypatch.setattr(development_models, "select", lambda *a, **kw: ("codex", "test-model", {"model_key": "codex_sol"}))
    monkeypatch.setattr(
        development_models,
        "default_for_provider",
        lambda p: (p, "test-model", {"model_key": "codex_sol"}),
    )
    monkeypatch.setattr("backend.brain_priority.permitted", lambda *a, **kw: True)
    monkeypatch.setattr("backend.brain_priority.target", lambda p: {"configured": True, "model": "test-model"})

    app = client.app
    app.include_router(agent_tokens.agent_router)
    app.include_router(coding_api.router)

    # 1. auto_approve_delegation=True: propose_development_job and delegate_coding_task
    auto_tok = issue(
        client,
        scopes=("coding:read", "coding:write"),
        agent_name="MuseAuto",
        allowed_repositories=[str(repo)],
        auto_approve_delegation=True,
    )
    with patch("backend.chat._artifact_executor.submit") as submit_mock:
        res_propose = client.post(
            "/api/agent/tools/propose_development_job",
            json={"repository": str(repo), "goal": "外部トークンからの自動承認ジョブで題名改正する"},
            headers=bearer(auto_tok["token"]),
        )
        assert res_propose.status_code == 200, res_propose.text
        dev_tid_1 = res_propose.json()["dev_thread_id"]
        assert store.thread(dev_tid_1)["title"] == ""
        scheduled_1 = [(c.args[0], c.args[1], c.args[2]) for c in submit_mock.call_args_list]
        assert (
            thread_titles.ensure_thread_title,
            dev_tid_1,
            "外部トークンからの自動承認ジョブで題名改正する",
        ) in scheduled_1

        submit_mock.reset_mock()
        res_delegate = client.post(
            "/api/agent/tools/delegate_coding_task",
            json={
                "repository": str(repo),
                "goal": "delegate経路の外部ジョブで題名改正する",
                "provider": "codex",
                "base_commit": head,
            },
            headers=bearer(auto_tok["token"]),
        )
        assert res_delegate.status_code == 200, res_delegate.text
        dev_tid_2 = res_delegate.json()["dev_thread_id"]
        assert store.thread(dev_tid_2)["title"] == ""
        scheduled_2 = [(c.args[0], c.args[1], c.args[2]) for c in submit_mock.call_args_list]
        assert (
            thread_titles.ensure_thread_title,
            dev_tid_2,
            "delegate経路の外部ジョブで題名改正する",
        ) in scheduled_2

    # 2. auto_approve_delegation=False: propose_development_job still schedules title refinement
    manual_tok = issue(
        client,
        scopes=("coding:read", "coding:write"),
        agent_name="MuseManual",
        allowed_repositories=[str(repo)],
        auto_approve_delegation=False,
    )
    with patch("backend.chat._artifact_executor.submit") as submit_mock:
        res_manual = client.post(
            "/api/agent/tools/propose_development_job",
            json={"repository": str(repo), "goal": "承認待ちの外部ジョブでも題名改正する"},
            headers=bearer(manual_tok["token"]),
        )
        assert res_manual.status_code == 200, res_manual.text
        dev_tid_3 = res_manual.json()["dev_thread_id"]
        assert store.thread(dev_tid_3)["title"] == ""
        scheduled_3 = [(c.args[0], c.args[1], c.args[2]) for c in submit_mock.call_args_list]
        assert (
            thread_titles.ensure_thread_title,
            dev_tid_3,
            "承認待ちの外部ジョブでも題名改正する",
        ) in scheduled_3

