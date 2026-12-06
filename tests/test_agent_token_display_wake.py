"""#606: external agent tokens — display wake under a pinpoint scope.

``POST /api/agent/display/wake`` is the second pinpoint operation
opened to tokens (after ``core:restart``), under ``display:wake``
only. It lights the host display again (a SendInput micro-move via
``display_power``) when the PC is awake but its display has powered
off. The real OS calls are never executed in tests: the endpoint is
tested against a mocked ``display_power`` and the module itself is
tested against a mocked ctypes layer. Coding jobs additionally hold
the display awake while they run; that is verified with recorders in
place of the OS calls.
"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import agent_tokens, coding_agents, config, db, display_power, setup_api
from backend import coding_jobs as jobs
from backend import setup_store as settings

WAKE = "/api/agent/display/wake"

WAKE_OK = {
    "supported": True,
    "platform": "win32",
    "host_awake": True,
    "idle_seconds_before": 3720.0,
    "attempted": True,
    "method": "send_input_mouse_move",
    "input_injected": True,
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PETIT_SETTINGS_DIR", str(tmp_path / "settings"))
    monkeypatch.delenv("PETIT_BOOTSTRAP_TOKEN", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr("backend.chroma_client.add", Mock())
    monkeypatch.setattr("backend.chroma_client.sync_structured_data", Mock())
    # Jobs need a "connected" CLI; do not depend on one being installed here.
    monkeypatch.setattr("backend.codex_brain.executable", lambda: "synthetic-codex")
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


def audit_rows():
    return agent_tokens.list_audit(agent_name="muse")


# --- endpoint: scope gate, audit, result shaping ---


def test_wake_requires_the_pinpoint_scope(client, monkeypatch):
    wake = Mock(return_value=dict(WAKE_OK))
    monkeypatch.setattr(display_power, "wake_display", wake)
    created = issue(client, ["*:read", "coding:write", "core:restart"])
    response = client.post(WAKE, headers=bearer(created["token"]))
    assert response.status_code == 403
    wake.assert_not_called()


def test_wake_without_a_token_is_unauthorized(client, monkeypatch):
    wake = Mock(return_value=dict(WAKE_OK))
    monkeypatch.setattr(display_power, "wake_display", wake)
    assert client.post(WAKE).status_code == 401
    wake.assert_not_called()


def test_wake_calls_the_os_layer_and_audits(client, monkeypatch):
    wake = Mock(return_value=dict(WAKE_OK))
    monkeypatch.setattr(display_power, "wake_display", wake)
    created = issue(client, ["display:wake"])
    response = client.post(WAKE, headers=bearer(created["token"]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["host_awake"] is True
    assert body["idle_seconds_before"] == 3720.0
    assert body["input_injected"] is True
    wake.assert_called_once_with()
    rows = [row for row in audit_rows() if row["path"] == WAKE]
    assert rows and rows[0]["status"] == 200 and rows[0]["scope"] == "display:wake"
    assert rows[0]["detail"] == "display_wake"


def test_wake_reports_unsupported_platform_as_a_safe_no_op(client, monkeypatch):
    # The real module, told the platform is unsupported: it must not
    # touch any OS input API and must say so in the result.
    monkeypatch.setattr(display_power, "is_supported", lambda: False)
    monkeypatch.setattr(
        display_power, "_send_micro_move", Mock(side_effect=AssertionError("must not be called"))
    )
    created = issue(client, ["display:wake"])
    response = client.post(WAKE, headers=bearer(created["token"]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["supported"] is False
    assert body["attempted"] is False
    assert body["input_injected"] is False
    # The state distinction still holds: Core answered, so the PC is
    # not asleep — only the wake itself is unsupported here.
    assert body["host_awake"] is True
    assert body["idle_seconds_before"] is None


def test_wake_that_cannot_inject_input_is_not_a_silent_success(client, monkeypatch):
    failed = dict(WAKE_OK, input_injected=False)
    monkeypatch.setattr(display_power, "wake_display", Mock(return_value=failed))
    created = issue(client, ["display:wake"])
    response = client.post(WAKE, headers=bearer(created["token"]))
    assert response.status_code == 502
    rows = [row for row in audit_rows() if row["path"] == WAKE]
    assert rows and rows[0]["status"] == 502
    assert rows[0]["detail"] == "display_wake failed"


def test_admin_can_add_the_scope_without_reissuing(client, monkeypatch):
    monkeypatch.setattr(display_power, "wake_display", Mock(return_value=dict(WAKE_OK)))
    created = issue(client, ["tasks:read"])
    headers = bearer(created["token"])
    assert client.post(WAKE, headers=headers).status_code == 403

    response = client.patch(
        f"/api/setup/agent-tokens/{created['id']}/scopes",
        json={"scopes": ["tasks:read", "display:wake"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["scopes"] == ["display:wake", "tasks:read"]
    # The token value is unchanged: the same plaintext now wakes.
    assert client.post(WAKE, headers=headers).status_code == 200


# --- display_power module: OS layer mocked, no real display touched ---


def test_wake_display_measures_idle_before_injecting(monkeypatch):
    order = []
    monkeypatch.setattr(display_power, "is_supported", lambda: True)
    monkeypatch.setattr(display_power, "idle_seconds", lambda: order.append("idle") or 12.5)
    monkeypatch.setattr(display_power, "_send_micro_move", lambda: order.append("move") or True)
    result = display_power.wake_display()
    assert result["idle_seconds_before"] == 12.5
    assert result["attempted"] is True
    assert result["input_injected"] is True
    assert order == ["idle", "move"]


def test_wake_display_injection_failure_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(display_power, "is_supported", lambda: True)
    monkeypatch.setattr(display_power, "idle_seconds", lambda: None)
    monkeypatch.setattr(display_power, "_send_micro_move", Mock(side_effect=OSError("no desktop")))
    result = display_power.wake_display()
    assert result["attempted"] is True
    assert result["input_injected"] is False


def test_keep_awake_sets_then_clears_the_execution_state(monkeypatch):
    calls = []
    monkeypatch.setattr(display_power, "is_supported", lambda: True)
    monkeypatch.setattr(display_power, "_set_execution_state", lambda flags: calls.append(flags) or True)
    assert display_power.acquire_job_awake() is True
    assert display_power.release_job_awake() is True
    assert calls == [
        display_power.ES_CONTINUOUS | display_power.ES_SYSTEM_REQUIRED | display_power.ES_DISPLAY_REQUIRED,
        display_power.ES_CONTINUOUS,
    ]


def test_keep_awake_off_windows_is_a_no_op(monkeypatch):
    setter = Mock(return_value=True)
    monkeypatch.setattr(display_power, "is_supported", lambda: False)
    monkeypatch.setattr(display_power, "_set_execution_state", setter)
    assert display_power.acquire_job_awake() is False
    assert display_power.release_job_awake() is False
    setter.assert_not_called()


def test_keep_awake_failure_never_raises(monkeypatch):
    monkeypatch.setattr(display_power, "is_supported", lambda: True)
    monkeypatch.setattr(
        display_power, "_set_execution_state", Mock(side_effect=OSError("kernel32 gone"))
    )
    assert display_power.acquire_job_awake() is False
    assert display_power.release_job_awake() is False


# --- coding jobs: the hold spans exactly one job execution ---


@pytest.fixture
def repository(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path / "storage")
    config.STORAGE_DIR.mkdir()
    root = tmp_path / "repository"
    root.mkdir()
    jobs.git(root, "init", "-q")
    (root / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    jobs.git(root, "add", "--", "main.py")
    jobs.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    settings.update({"coding_roots": [str(root)], "connected": ["codex"]})
    jobs._stop.clear()
    jobs.ensure_schema()
    return root


@pytest.fixture
def awake_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(display_power, "acquire_job_awake", lambda: calls.append("acquire") or True)
    monkeypatch.setattr(display_power, "release_job_awake", lambda: calls.append("release") or True)
    return calls


def test_job_holds_the_display_awake_while_it_runs(repository, monkeypatch, awake_calls):
    monkeypatch.setattr(coding_agents, "run", Mock(return_value="完了しました。"))
    job_id = jobs.create("one", str(repository), "目的", "codex", approved=True)["job_id"]
    assert jobs.pump()
    assert jobs.get(job_id)["status"] == "ready_for_review"
    assert awake_calls == ["acquire", "release"]


def test_job_releases_the_hold_when_it_fails(repository, monkeypatch, awake_calls):
    monkeypatch.setattr(coding_agents, "run", Mock(side_effect=RuntimeError("boom")))
    job_id = jobs.create("one", str(repository), "目的", "codex", approved=True)["job_id"]
    assert jobs.pump()
    assert jobs.get(job_id)["status"] == "failed"
    assert awake_calls == ["acquire", "release"]
