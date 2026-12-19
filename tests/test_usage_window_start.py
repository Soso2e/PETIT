from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import coding_api, config, usage_window_start as windows


@pytest.mark.parametrize(("idle_group", "model"), [("gemini", "gemini-helium-low"), ("3p", "claude-sonnet-5-5-low")])
def test_antigravity_starts_each_idle_group_once(monkeypatch, tmp_path, idle_group, model):
    future = "2099-01-01T00:00:00Z"
    groups = [
        {"buckets": [
            {"id": "gemini-5h", "remaining_fraction": 1, "reset_time": None if idle_group == "gemini" else future},
            {"id": "gemini-weekly", "remaining_fraction": 0.5},
        ]},
        {"buckets": [
            {"id": "3p-5h", "remaining_fraction": 1, "reset_time": None if idle_group == "3p" else future},
            {"id": "3p-weekly", "remaining_fraction": 0.5},
        ]},
    ]
    payload = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}
    cli = Mock(side_effect=lambda argv, *_: payload if argv[1] == "usage" else {"status": "SUCCESS"})
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(windows, "_cli_json", cli)
    monkeypatch.setattr(windows.antigravity_cli, "executable", lambda: "agy")
    monkeypatch.setattr(windows.setup_store, "load", lambda: {
        "brain_enabled": True, "connected": ["antigravity_cli"], "antigravity_cli_enabled": True,
    })
    for index in range(2):
        workspace = tmp_path / str(index)
        workspace.mkdir()
        windows._antigravity(workspace)

    requests = [call.args[0] for call in cli.call_args_list if call.args[0][1] == "-p"]
    assert len(requests) == 1
    assert requests[0][2] == "Say HI"
    assert model in requests[0]
    assert '"useG1Credits":false' in requests[0][requests[0].index("--settings") + 1]


def test_concurrent_claims_survive_separate_connections_and_expire(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(windows._claim, ["codex"] * 6)) == 1
    assert windows._claim("claude_code")
    assert not windows._claim("codex")
    now = windows.time.time()
    monkeypatch.setattr(windows.time, "time", lambda: now + windows.WINDOW_SECONDS)
    assert windows._claim("codex")


def test_timeout_after_dispatch_keeps_claim(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(windows, "_permitted", lambda *_: True)
    send = Mock(side_effect=TimeoutError)
    windows._send("codex", "codex", send)
    windows._send("codex", "codex", send)
    send.assert_called_once_with()


def test_codex_requires_unstarted_meter_and_included_usage():
    account = {"type": "chatgpt", "planType": "plus"}
    primary = {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": None}
    credits = {"hasCredits": False, "unlimited": False}
    result = {"ordinaryUsageAllowed": True, "rateLimits": {
        "limitId": "codex", "primary": primary, "credits": credits,
        "secondary": {"usedPercent": 30, "windowDurationMins": 10080},
    }}
    assert windows._codex_idle(account, result)
    primary["resetsAt"] = "2099-01-01T00:00:00Z"
    assert not windows._codex_idle(account, result)
    primary["resetsAt"] = "invalid"
    assert not windows._codex_idle(account, result)
    primary.pop("resetsAt")
    assert not windows._codex_idle(account, result)
    primary["resetsAt"] = None
    credits["hasCredits"] = True
    assert not windows._codex_idle(account, result)


def test_claude_requires_explicit_window_state_and_no_overage():
    windows_data = {"five_hour": None, "seven_day": {"utilization": 12}, "extra_usage": {"is_enabled": False}}
    assert windows._claude_idle(windows_data)
    windows_data["five_hour"] = {"utilization": 0, "resets_at": "2099-01-01T00:00:00Z"}
    assert not windows._claude_idle(windows_data)
    windows_data["five_hour"] = {"utilization": 0}
    assert not windows._claude_idle(windows_data)
    windows_data["five_hour"] = None
    windows_data["seven_day"]["utilization"] = 100
    assert not windows._claude_idle(windows_data)
    assert not windows._claude_idle(None)


def test_start_endpoint_requires_admin_and_same_origin(monkeypatch):
    worker = Mock()
    monkeypatch.setattr(windows, "run", worker)
    monkeypatch.setattr(coding_api.settings, "valid_session", lambda token: token == "admin")
    app = FastAPI()
    app.include_router(coding_api.router)
    client = TestClient(app)
    path = "/api/coding/usage/start-idle-windows"
    assert client.post(path, headers={"X-Petit-Request": "1"}).status_code == 401
    client.cookies.set("petit_admin", "admin")
    assert client.post(path, headers={"Origin": "https://example.org"}).status_code == 403
    assert client.get(path).status_code == 405
    worker.assert_not_called()
    assert client.post(path, headers={"X-Petit-Request": "1"}).status_code == 202
    worker.assert_called_once_with()
