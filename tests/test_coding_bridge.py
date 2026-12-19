"""Tests for the PC-mode coding bridge, direct write_pc_file content, and PC session resume."""
from pathlib import Path
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from backend import (
    antigravity_cli_brain,
    coding_agents,
    coding_bridge,
    coding_jobs as jobs,
    config,
    db,
    development_models,
    development_pc,
    petit_mcp,
    setup_store as settings,
)
from tests.test_setup_integrations import isolated


def test_coding_bridge_lists_and_calls_tools_with_mcp(isolated, tmp_path):
    app = FastAPI()
    app.include_router(coding_bridge.router)
    client = TestClient(app)

    calls = []

    def invoke(name, arguments):
        calls.append((name, arguments))
        if name == "list_pc_dir":
            return {"path": arguments.get("path", ""), "entries": ["a.txt"]}
        return {"error": "unknown_tool"}

    token = coding_bridge.issue("job-1", invoke, coding_agents.PC_CATALOG, check=lambda: None)
    try:
        # Unauthenticated requests are rejected.
        assert client.post("/api/coding-bridge/tools/list").status_code == 401

        bridge = petit_mcp.Bridge(
            "http://testserver",
            token,
            base_path="/api/coding-bridge",
        )
        bridge._client = client
        bridge._client.headers["Authorization"] = f"Bearer {token}"
        listed = petit_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bridge)
        names = {item["name"] for item in listed["result"]["tools"]}
        assert {"list_pc_dir", "write_pc_file", "run_pc_command"} <= names

        res = petit_mcp.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "mcp__petit__list_pc_dir", "arguments": {"path": str(tmp_path)}},
            },
            bridge,
        )
        assert res["result"]["isError"] is False
        assert json.loads(res["result"]["content"][0]["text"])["entries"] == ["a.txt"]
        assert calls == [("list_pc_dir", {"path": str(tmp_path)})]
    finally:
        coding_bridge.revoke(token)

    assert client.post("/api/coding-bridge/tools/list", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_write_pc_file_direct_content_preview_and_apply(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path / "storage")
    config.STORAGE_DIR.mkdir()
    settings.update({"coding_roots": [str(tmp_path)]})
    workspace = config.STORAGE_DIR / "coding-scratch" / "job-write"
    workspace.mkdir(parents=True)
    target = tmp_path / "sample.txt"
    target.write_bytes(b"line1\r\nline2\r\n")

    jobs.ensure_schema()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO coding_jobs(id,request_id,input_hash,repository,base_commit,provider,model,goal,status,workspace,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("job-write", "req-write", "h1", str(tmp_path), "", "claude_code", "sonnet", "update", "running", str(workspace), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO coding_job_routes(job_id,mode,thread_id,selection_json) VALUES(?,?,?,?)",
            ("job-write", "pc", "thread-write", "{}"),
        )

    job = jobs.get("job-write")
    invoke = jobs.toolbox(job, lambda: None, coding_agents.PC_CATALOG)

    # Rejects specifying neither or both of source/content.
    both_err = invoke("write_pc_file", {"path": str(target), "source": "a.txt", "content": "x"})
    assert "error" in both_err

    # Direct content proposal succeeds in one step and preserves CRLF.
    res = invoke("write_pc_file", {"path": str(target), "content": "line1\nupdated\n"})
    assert res["approval_required"] is True
    action_id = res["action_id"]

    # .petit-proposals is hidden from list_files.
    listed = invoke("list_files", {})
    assert not any(".petit-proposals" in item for item in listed["files"])

    jobs.ensure_schema()
    with db.get_connection() as conn:
        conn.execute("UPDATE coding_jobs SET status='waiting_approval' WHERE id='job-write'")
    preview = development_pc.preview(jobs.get("job-write"), action_id)
    assert "-line2" in preview["preview"]
    assert "+updated" in preview["preview"]

    resolved = development_pc.resolve(jobs.get("job-write"), action_id, True)
    assert resolved["status"] == "applied"
    assert target.read_bytes() == b"line1\r\nupdated\r\n"


def test_pc_mode_saves_and_resumes_session_across_approval_and_thread(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path / "storage")
    config.STORAGE_DIR.mkdir()
    settings.update({"connected": ["claude_code"], "claude_code_enabled": True})
    monkeypatch.setattr("backend.claude_code_brain.executable", lambda: "synthetic-claude")
    monkeypatch.setattr(development_models, "select", lambda *a, **kw: ("claude_code", "sonnet", {"model_key": "claude_sonnet", "effort": "medium", "lightweight": False}))
    monkeypatch.setattr(jobs.brain_priority, "permitted", lambda provider, data=None: True)

    seen_calls = []
    monkeypatch.setattr(jobs, "roots", lambda: [])

    # 1. First PC job proposes a command and pauses for approval.
    def fake_run_pc_first(provider, target, goal, workspace, invoke, check, progress, **kwargs):
        seen_calls.append(("first", kwargs.get("resume"), goal))
        kwargs["on_session"]("sess-pc-1")
        invoke("run_pc_command", {"path": str(tmp_path), "argv": ["python", "--version"]})
        return "承認待ちです"

    monkeypatch.setattr(coding_agents, "run_pc", fake_run_pc_first)
    job1 = jobs.create_development(
        "req-pc-1", "", "PCの状態を確認して", model_key="claude_sonnet", direct=True, thread_id="thread-pc-1",
    )
    jobs.run_job(job1["id"])
    assert jobs.get(job1["id"])["status"] == "waiting_approval"

    # Approve the command so the job becomes queued again.
    action_id = jobs.get(job1["id"])["actions"][0]["id"]
    monkeypatch.setattr(development_pc, "_execute", lambda job, op, params: {"returncode": 0, "stdout": "Python 3.12", "stderr": ""})
    resolved = development_pc.resolve(jobs.get(job1["id"]), action_id, True)
    assert resolved["resumed"] is True

    # 2. Resumed run receives own session_id and only the action context.
    def fake_run_pc_resumed(provider, target, goal, workspace, invoke, check, progress, **kwargs):
        seen_calls.append(("resume_approval", kwargs.get("resume"), goal))
        return "Python 3.12を確認しました"

    monkeypatch.setattr(coding_agents, "run_pc", fake_run_pc_resumed)
    jobs.run_job(job1["id"])
    assert jobs.get(job1["id"])["status"] == "ready_for_review"
    assert seen_calls[1][1] == "sess-pc-1"
    assert "Python 3.12" in seen_calls[1][2]

    # 3. Follow-up job in the same thread inherits session_id and falls back once on resume_unavailable.
    attempts = []

    def fake_run_pc_followup(provider, target, goal, workspace, invoke, check, progress, **kwargs):
        attempts.append(kwargs.get("resume"))
        if kwargs.get("resume") == "sess-pc-1":
            raise antigravity_cli_brain.CLIError("resume_unavailable", "expired")
        kwargs["on_session"]("sess-pc-2")
        return "続きを完了しました"

    monkeypatch.setattr(coding_agents, "run_pc", fake_run_pc_followup)
    job2 = jobs.create_development(
        "req-pc-2", "", "さらに詳細も見て", model_key="claude_sonnet", direct=True, thread_id="thread-pc-1",
    )
    jobs.run_job(job2["id"])
    assert attempts == ["sess-pc-1", None]
    assert jobs.get(job2["id"])["status"] == "ready_for_review"


def test_run_pc_launches_single_session_mcp_for_claude_and_antigravity(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.claude_code_brain.executable", lambda: "synthetic-claude")
    monkeypatch.setattr("backend.antigravity_cli.executable", lambda: "synthetic-agy")
    monkeypatch.setattr(coding_bridge, "core_available", lambda base_url, token: True)

    captured = []

    def fake_invoke(command, workspace, prompt, check, **kwargs):
        captured.append((list(command), str(workspace), prompt))
        on_line = kwargs["on_line"]
        if "synthetic-claude" in command[0]:
            on_line(json.dumps({"type": "system", "subtype": "init", "session_id": "claude-pc-sess"}))
            on_line(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Claude完了", "session_id": "claude-pc-sess"}))
        else:
            conv = "22222222-2222-4222-8222-222222222222"
            on_line(json.dumps({"event": "init", "conversation_id": conv, "init": {}}))
            on_line(json.dumps({"status": "SUCCESS", "response": "Agy完了", "conversation_id": conv}))
        return 0, "", ""

    monkeypatch.setattr(antigravity_cli_brain, "invoke", fake_invoke)

    sessions = []
    res_claude = coding_agents.run_pc(
        "claude_code", {"model": "sonnet", "effort": "medium"}, "調査して", tmp_path,
        lambda n, a: {}, lambda: None, lambda *a: None,
        resume="claude-prev", on_session=sessions.append, job_id="j-claude",
    )
    assert res_claude == "Claude完了"
    assert sessions == ["claude-pc-sess"]
    claude_cmd = captured[0][0]
    assert "--strict-mcp-config" in claude_cmd
    assert "--mcp-config" in claude_cmd
    assert "--tools" in claude_cmd and "" in claude_cmd
    assert "--resume" in claude_cmd and "claude-prev" in claude_cmd

    sessions.clear()
    res_agy = coding_agents.run_pc(
        "antigravity_cli", {"model": "gemini-helium-medium", "effort": "medium"}, "調査して", tmp_path,
        lambda n, a: {}, lambda: None, lambda *a: None,
        resume="22222222-2222-4222-8222-222222222222", on_session=sessions.append, job_id="j-agy",
    )
    assert res_agy == "Agy完了"
    assert sessions == ["22222222-2222-4222-8222-222222222222"]
    agy_cmd = captured[1][0]
    assert "--agent" in agy_cmd and "petit-pc-agent" in agy_cmd
    assert "--settings" in agy_cmd
    assert "--conversation" in agy_cmd
    assert agy_cmd[agy_cmd.index("--model") + 1] == "gemini-helium-medium"

