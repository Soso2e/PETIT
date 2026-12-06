"""#602: external agent tokens — CLI delegation entrance.

An external agent may delegate development/research work to local CLIs
through two gated paths: ``propose_development_job`` (proposal path —
the job waits for the owner to start it) and ``delegate_coding_task``
(direct delegation — stops at PETIT approval, then queues). Both need
``coding:write`` *and* a repository inside the token's per-agent
allowlist (admin-managed, empty = no delegation). ``GET /api/agent/tools``
exposes the whitelisted schemas so agents stop guessing arguments, and
research jobs run read-only without a branch.
"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, coding_api, coding_agents, config, conversation_api, db, development_models, durable_reads, setup_api, tools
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


@pytest.fixture
def development_quota(monkeypatch):
    quota = {key: {"available": key == "codex_sol", "five_hour": 80, "weekly": 50} for key in development_models.MODELS}
    monkeypatch.setattr(development_models, "usage", lambda: quota)


def issue(client, scopes, agent_name="muse", repositories=None, auto_approve=False):
    payload = {"agent_name": agent_name, "scopes": list(scopes), "auto_approve_delegation": auto_approve}
    if repositories is not None:
        payload["allowed_repositories"] = [str(path) for path in repositories]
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


def delegate_args(root, **overrides):
    args = {"repository": str(root), "goal": "委任された作業", "provider": "codex", "base_commit": head(root)}
    args.update(overrides)
    return args


# --- Schema discovery -------------------------------------------------


def test_schema_discovery_lists_whitelisted_tools_for_the_tokens_scopes(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    response = client.get("/api/agent/tools", headers=bearer(created["token"]))
    assert response.status_code == 200, response.text
    body = response.json()
    by_name = {entry["name"]: entry for entry in body["tools"]}

    # The delegation entrance is discoverable with its full argument shape.
    delegate = by_name["delegate_coding_task"]
    assert delegate["scope"] == "coding:write"
    assert set(delegate["parameters"]["required"]) == {"repository", "goal", "provider", "base_commit"}
    assert "research" in delegate["parameters"]["properties"]
    assert "propose_development_job" in by_name
    # Nothing outside the whitelist is ever listed.
    for hidden in ("write_home_file", "update_persona_file", "register_project"):
        assert hidden not in by_name
    # The agent learns its own delegation targets from the same response.
    assert body["allowed_repositories"] == [str(root_a)]

    # A token without coding:write does not see the delegation Tools.
    other = issue(client, ["tasks:read", "tasks:write"], agent_name="tasker")
    response = client.get("/api/agent/tools", headers=bearer(other["token"]))
    names = {entry["name"] for entry in response.json()["tools"]}
    assert "create_task" in names and "delegate_coding_task" not in names

    anon = TestClient(client.app, headers={"Origin": "http://testserver"})
    assert anon.get("/api/agent/tools").status_code == 401


# --- Allowlist administration ------------------------------------------


def test_allowlist_is_admin_managed_and_resolved(client, repositories, tmp_path):
    root_a, root_b = repositories
    created = issue(client, ["*:read", "coding:write"])
    assert created["allowed_repositories"] == []

    # Registered by folder name or path; the resolved root is stored.
    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/repositories",
        json={"allowed_repositories": [root_a.name, str(root_b)]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["allowed_repositories"] == [str(root_a), str(root_b)]

    # Unregistered folders are refused.
    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/repositories",
        json={"allowed_repositories": [str(tmp_path / "nowhere")]},
    )
    assert response.status_code == 400

    # The token itself can never widen its own list.
    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/repositories",
        headers=bearer(created["token"]),
        json={"allowed_repositories": [str(root_a)]},
    )
    assert response.status_code == 403


# --- Delegation gating ---------------------------------------------------


def test_delegate_requires_coding_write_scope(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "tasks:write"], repositories=[root_a])
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 403
    assert job_rows() == []


def test_delegate_blocked_without_allowlist_and_audited(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"])
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 400
    # Nothing was proposed and no job exists: the gate runs first.
    assert job_rows() == []
    with db.get_connection() as conn:
        pending = conn.execute(
            "SELECT COUNT(*) FROM turn_approvals WHERE request_id LIKE 'agent-%' AND status='pending'"
        ).fetchone()[0]
    assert pending == 0
    audit = client.get("/api/setup/agent-tokens/audit", params={"agent_name": "muse"}).json()["audit"]
    assert any(
        entry["detail"] == "tool=delegate_coding_task" and entry["status"] == 400
        for entry in audit
    )


def test_delegate_blocked_for_unlisted_repository(client, repositories):
    root_a, root_b = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_b))
    assert response.status_code == 400
    assert job_rows() == []


def test_delegate_is_auto_approved_and_returns_job_handles(client, repositories, monkeypatch):
    """#608/#610: a flagged token's delegation queues at once (no owner
    gate) and the response carries the handles the agent polls with."""
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a], auto_approve=True)
    run = Mock(side_effect=AssertionError("agent Turn must not continue with brain.run"))
    monkeypatch.setattr("backend.brain.run", run)

    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    run.assert_not_called()

    rows = job_rows()
    assert len(rows) == 1
    assert body["job_id"] == rows[0]["id"]
    assert rows[0]["repository"] == str(root_a)
    assert rows[0]["provider"] == "codex"
    assert rows[0]["base_commit"] == head(root_a)
    assert rows[0]["status"] == "queued"
    # No approval was left behind, and the job lives in its own Develop thread.
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM turn_approvals").fetchone()[0] == 0
    assert body["dev_thread_id"] and not body["dev_thread_id"].startswith("agent-token-")
    assert jobs.get(body["job_id"])["thread_id"] == body["dev_thread_id"]

    # The agent reads the result through the regular coding read path.
    detail = client.get(f"/api/coding/jobs/{body['job_id']}", headers=bearer(created["token"]))
    assert detail.status_code == 200
    assert detail.json()["status"] == "queued"


def test_each_delegation_gets_its_own_develop_thread(client, repositories):
    root_a, root_b = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a, root_b], auto_approve=True)
    token = created["token"]
    first = call(client, token, "delegate_coding_task", delegate_args(root_a, goal="件A")).json()
    second = call(client, token, "delegate_coding_task", delegate_args(root_a, goal="件B")).json()
    other = call(client, token, "delegate_coding_task", delegate_args(root_b, goal="件C")).json()
    threads = {first["dev_thread_id"], second["dev_thread_id"], other["dev_thread_id"]}
    assert len(threads) == 3

    # Continuing a thread is explicit, and only on the thread's own repository.
    again = call(client, token, "delegate_coding_task",
                 delegate_args(root_a, goal="件Aの続き", dev_thread_id=first["dev_thread_id"]))
    assert again.status_code == 200, again.text
    assert again.json()["dev_thread_id"] == first["dev_thread_id"]
    mismatch = call(client, token, "delegate_coding_task",
                    delegate_args(root_b, goal="別リポジトリで続き", dev_thread_id=first["dev_thread_id"]))
    assert mismatch.status_code == 422
    assert len(job_rows()) == 4


def test_delegate_still_blocked_outside_allowlist_without_side_effects(client, repositories):
    root_a, root_b = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_b))
    assert response.status_code == 400
    assert job_rows() == []
    from backend import development_threads
    development_threads.ensure_schema()
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM coding_develop_threads").fetchone()[0] == 0


def test_pending_delegate_approval_blocked_after_allowlist_removed(client, repositories):
    """Approvals proposed before #610 (or via any future gated path) are
    still re-checked against the allowlist when consumed."""
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    record = agent_tokens.authenticate(created["token"])
    thread_id = f"agent-token-{record['id']}"
    store.create_thread(thread_id, source="agent_token")
    store.accept(thread_id, "agent-legacy", {"message": "legacy", "source": "agent_token"})
    store.claim("agent-legacy")
    arguments = delegate_args(root_a)
    call_obj = {"id": "legacy-call", "type": "function",
                "function": {"name": "delegate_coding_task", "arguments": store.encode(arguments)}}
    approval_id = store.propose("agent-legacy", call_obj, arguments)
    store.finish("agent-legacy", {"reply": "", "used_tools": []}, status="waiting_approval")

    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/repositories",
        json={"allowed_repositories": []},
    )
    assert response.status_code == 200

    result = conversation_api.decide(approval_id, True)
    assert result["status"] == "failed"
    assert job_rows() == []


# --- Proposal path -------------------------------------------------------


def test_propose_development_job_without_flag_waits_for_owner_in_a_new_thread(client, repositories, development_quota):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    body = call(client, created["token"], "propose_development_job", {"repository": str(root_a), "goal": "調べて"}).json()
    assert body["result"]["status"] == "proposed"
    assert body["job_id"] == body["result"]["job_id"]
    assert body["dev_thread_id"] and not body["dev_thread_id"].startswith("agent-token-")


def test_unflagged_delegate_still_stops_at_approval_then_opens_its_own_thread(client, repositories):
    root_a, _ = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a])
    response = call(client, created["token"], "delegate_coding_task", delegate_args(root_a))
    assert response.status_code == 202
    assert job_rows() == []
    conversation_api.decide(response.json()["approval_id"], True)
    rows = job_rows()
    assert len(rows) == 1 and rows[0]["status"] == "queued"
    thread_id = jobs.get(rows[0]["id"])["thread_id"]
    assert thread_id and not thread_id.startswith("agent-token-")


def test_propose_development_job_via_token_queues_in_a_new_thread(client, repositories, development_quota):
    root_a, root_b = repositories
    created = issue(client, ["*:read", "coding:write"], repositories=[root_a], auto_approve=True)
    token = created["token"]

    first = call(client, token, "propose_development_job", {"repository": str(root_a), "goal": "現状を調査して"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["result"]["status"] == "queued"
    assert body["job_id"] == body["result"]["job_id"]
    second = call(client, token, "propose_development_job", {"repository": str(root_a), "goal": "別件"}).json()
    assert second["dev_thread_id"] != body["dev_thread_id"]
    assert not body["dev_thread_id"].startswith("agent-token-")
    rows = {row["id"]: row for row in job_rows()}
    assert rows[body["job_id"]]["status"] == "queued"

    # Continuing an existing Develop thread by id.
    cont = call(client, token, "propose_development_job",
                {"repository": str(root_a), "goal": "続き", "dev_thread_id": body["dev_thread_id"]}).json()
    assert cont["dev_thread_id"] == body["dev_thread_id"]

    # The whole-PC form (empty repository) and unlisted repositories are refused.
    response = call(client, token, "propose_development_job", {"repository": "", "goal": "全部見て"})
    assert response.status_code == 400
    response = call(client, token, "propose_development_job", {"repository": str(root_b), "goal": "そっちも見て"})
    assert response.status_code == 400
    assert len(job_rows()) == 3


# --- Research mode ---------------------------------------------------------


def test_research_job_runs_read_only_without_branch(tmp_path, monkeypatch):
    config.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    root = _make_repo(tmp_path, "research-repo")
    settings.update({"coding_roots": [str(root)], "connected": ["codex"]})
    seen = {}

    def research_agent(provider, target, goal, invoke, check, progress):
        seen["goal"] = goal
        assert "main.py" in invoke("list_files", {})["files"]
        return "調査結果の要約です。"

    monkeypatch.setattr(coding_agents, "run", Mock(side_effect=research_agent))
    job_id = jobs.create("research-1", str(root), "構成を調べて", "codex", approved=True, research=True)["job_id"]
    assert jobs.pump()

    result = jobs.get(job_id)
    assert result["status"] == "completed"
    assert result["summary"] == "調査結果の要約です。"
    assert result["branch"] is None
    assert result["workspace"] != str(root)
    assert seen["goal"].startswith("【調査専用ジョブ】")
    # The source repository gained no branch and no edits.
    assert jobs.git(root, "branch", "--list", "fix/petit-*").strip() == ""
    assert (root / "main.py").read_text() == "VALUE = 1\n"


@pytest.mark.parametrize(
    ("provider", "expected_model_key", "expected_model"),
    [
        ("antigravity_cli", "antigravity_hydrogen", "gemini-4-hydrogen-medium"),
        ("codex", "codex_sol", "gpt-6.2-sol"),
        ("claude_code", "claude_sonnet", "sonnet"),
    ],
)
def test_delegate_coding_task_uses_development_model_not_legacy_setup_model(
    client, repositories, monkeypatch, provider, expected_model_key, expected_model
):
    root_a, _ = repositories
    admin_setup = {
        "connected": ["antigravity_cli", "codex", "claude_code"],
        "antigravity_cli_enabled": True,
        "claude_code_enabled": True,
        "antigravity_cli_model": "gemini-3.8-flash-medium",
        "codex_model": "legacy-codex-model",
        "claude_code_model": "legacy-claude-model",
    }
    settings.update(admin_setup)
    issued = issue(client, ["coding:read", "coding:write"], repositories=[root_a], auto_approve=True)
    token = issued["token"]

    response = call(client, token, "delegate_coding_task", delegate_args(root_a, provider=provider))
    assert response.status_code == 200, response.text
    job = jobs.get(response.json()["job_id"])
    assert job["model"] == expected_model
    assert job["selection"]["model_key"] == expected_model_key
    assert job["selection"]["effort"] == "medium"

    if provider == "antigravity_cli":
        config.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        seen = {}

        def fake_run(run_provider, target, goal, invoke, check, progress):
            seen["provider"] = run_provider
            seen["model"] = target.get("model")
            seen["effort"] = target.get("effort")
            return "調査完了"

        monkeypatch.setattr(coding_agents, "run", Mock(side_effect=fake_run))
        res_resp = call(
            client, token, "delegate_coding_task",
            delegate_args(root_a, provider="antigravity_cli", research=True),
        )
        assert res_resp.status_code == 202, res_resp.text
        conversation_api.decide(res_resp.json()["approval_id"], True)
        res_job_id = [r["id"] for r in job_rows() if r["id"] != job["id"]][0]
        jobs.cancel(job["id"])
        assert jobs.pump()
        assert jobs.get(res_job_id)["status"] == "completed", jobs.get(res_job_id)["error"]
        assert seen == {"provider": "antigravity_cli", "model": "gemini-4-hydrogen-medium", "effort": "medium"}

