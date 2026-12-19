"""Protocol lifecycle checks; synthetic RPC only, no actual Codex inference."""
import json
from pathlib import Path
from unittest.mock import Mock
import pytest

from backend import coding_agents, codex_brain
from tests.test_codex_brain import FakeRPC, delta, complete, tool


def test_codex_coding_bridge_and_cleanup(monkeypatch):
    FakeRPC.clients=[]
    FakeRPC.scripts=[[tool("list_files",tool="petit_coding_tool"),delta("変更内容と未確認事項"),complete()]]
    monkeypatch.setattr(codex_brain,"RPC",FakeRPC)
    invoke=Mock(return_value={"files":["answer.py"]})
    result=coding_agents.run("codex",{"model":"gpt-6.2-sol", "effort":"high"},"合成開発",invoke,lambda:None,lambda kind:None)
    assert result == "変更内容と未確認事項" and FakeRPC.clients[0].closed
    invoke.assert_called_once_with("list_files",{})
    params=next(p for method,p in FakeRPC.clients[0].requests if method=="thread/start")
    assert params["dynamicTools"][0]["name"] == "petit_coding_tool"
    assert params["model"] == "gpt-6.2-sol"
    turn = next(p for method, p in FakeRPC.clients[0].requests if method == "turn/start")
    assert turn["effort"] == "high"


def test_codex_coding_cancel_closes_client(monkeypatch):
    FakeRPC.clients=[];FakeRPC.scripts=[[]]
    monkeypatch.setattr(codex_brain,"RPC",FakeRPC)
    def check():raise InterruptedError("cancel")
    with pytest.raises(InterruptedError):
        coding_agents.run("codex",{"model":""},"合成開発",Mock(),check,lambda kind:None)
    assert FakeRPC.clients[0].closed


@pytest.mark.parametrize("reason", [
    "timeout", "invalid_cli_response", "cli_start_transient", "temporarily_unavailable", "cli_incomplete",
])
def test_antigravity_coding_retries_model_step_without_replaying_tools(monkeypatch, reason):
    responses = iter([
        ({"role":"assistant","content":"","tool_calls":[{"id":"call","type":"function","function":{"name":"list_files","arguments":"{}"}}]}, {}),
        coding_agents.antigravity_cli_brain.CLIError(reason, "synthetic failure"),
        ({"role":"assistant","content":"完了候補です。実テスト未実施。","tool_calls":[]}, {}),
    ])
    captured=[]
    def completion(target,messages,catalog,check,*,on_progress):
        captured.append(list(messages))
        assert {x["function"]["name"] for x in catalog} == {"list_files","read_file","write_file","run_static_checks"}
        on_progress("cli_initialized")
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(coding_agents.antigravity_cli_brain,"completion",completion)
    invoke = Mock(return_value={"files":["answer.py"]})
    progress = Mock()
    result = coding_agents.run("antigravity_cli",{},"合成開発",invoke,lambda:None,progress)
    assert "実テスト未実施" in result and captured[1][-1]["role"] == "tool"
    assert captured[1] == captured[2]
    invoke.assert_called_once_with("list_files", {})
    assert ("model_retry_" + reason,) in [call.args for call in progress.call_args_list]


@pytest.mark.parametrize(("reason", "calls"), [("timeout", 2), ("authentication_required", 1), ("cli_start_failed", 1)])
def test_antigravity_coding_stops_on_unrecoverable_or_repeated_error(monkeypatch, reason, calls):
    error = coding_agents.antigravity_cli_brain.CLIError(reason, "synthetic failure")
    completion = Mock(side_effect=error)
    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "completion", completion)
    invoke = Mock()
    with pytest.raises(coding_agents.antigravity_cli_brain.CLIError, match="synthetic failure"):
        coding_agents.run("antigravity_cli", {}, "合成開発", invoke, lambda: None, lambda kind: None)
    assert completion.call_count == calls
    invoke.assert_not_called()


@pytest.mark.parametrize("status", ["SUCCESS", "ERROR"])
def test_antigravity_git_uses_one_native_turn(monkeypatch, tmp_path, status):
    conversation = "83d75605-0804-4d10-8787-fef77fe44190"
    monkeypatch.setattr(coding_agents.antigravity_cli, "executable", lambda: "agy")
    def invoke(command, workspace, prompt, check, *, timeout, on_line):
        assert workspace == tmp_path
        assert command == ["agy", "--input-format", "stream-json", "--output-format", "stream-json",
                           "--mode=auto", "--dangerously-skip-permissions",
                           "--model", "gemini-test", "--effort", "medium"]
        assert "合成開発" in prompt
        events = [
            {"event": "init", "conversation_id": conversation, "init": {}},
            {"event": "step_update", "step_update": {
                "conversation_id": conversation, "step_index": 1, "state": "DONE",
                "step_type": "tool", "tool_name": "run_command",
            }},
            {"event": "result", "result": {
                "conversation_id": conversation, "status": status, "response": "確認結果を報告します。",
                "error": "SERVICE UNAVAILABLE" if status == "ERROR" else "",
            }},
        ]
        for event in events:
            on_line(json.dumps(event))
        return (0 if status == "SUCCESS" else 1), "", ""
    launch = Mock(side_effect=invoke)
    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", launch)
    phases = []
    args = ({"model": "gemini-test", "effort": "medium"}, "合成開発", tmp_path, lambda: None, phases.append)
    if status == "SUCCESS":
        assert coding_agents.run_git("antigravity_cli", *args) == "確認結果を報告します。"
        assert phases == ["model_request", "cli_initialized", "cli_responding", "cli_tool",
                          "cli_validating", "model_response"]
    else:
        with pytest.raises(coding_agents.antigravity_cli_brain.CLIError) as exc:
            coding_agents.run_git("antigravity_cli", *args)
        assert exc.value.reason == "temporarily_unavailable"
    launch.assert_called_once()


def test_codex_git_uses_native_workspace_tools(monkeypatch, tmp_path):
    monkeypatch.delenv("PETIT_CODEX_HOME", raising=False)
    class DevelopmentRPC(FakeRPC):
        def __init__(self, *, workspace, development):
            assert workspace == tmp_path and development
            super().__init__(workspace=workspace)

    FakeRPC.clients = []
    FakeRPC.scripts = [[delta("検査を実施しました。"), complete()]]
    monkeypatch.setattr(codex_brain, "RPC", DevelopmentRPC)
    phases = []
    on_session = Mock()
    assert coding_agents.run_git("codex", {"model": "gpt-6.2-sol"}, "目的", tmp_path,
                                 lambda: None, phases.append, on_session=on_session) == "検査を実施しました。"
    client = FakeRPC.clients[0]
    assert client.closed
    params = next(params for method, params in client.requests if method == "thread/start")
    assert params["sandbox"] == "danger-full-access" and "permissions" not in params
    assert "dynamicTools" not in params
    assert params["ephemeral"] is True
    on_session.assert_not_called()
    assert phases[-1] == "model_response"


@pytest.mark.parametrize("denied", [False, True])
def test_claude_git_uses_native_tools_and_reports_denials(monkeypatch, tmp_path, denied):
    monkeypatch.setattr(coding_agents.claude_code_brain, "executable", lambda: "claude")

    def invoke(command, workspace, prompt, check, *, timeout, raw_stdin, env, label, on_line):
        assert workspace == tmp_path and raw_stdin
        assert "--json-schema" not in command and "--tools" not in command
        assert command[command.index("--permission-mode") + 1] == "bypassPermissions"
        on_line(json.dumps({"type": "result", "subtype": "success", "result": "作業報告",
                            "permission_denials": [{"tool_name": "Write"}] if denied else []}))
        return 0, "", ""

    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", invoke)
    args = ("claude_code", {}, "合成開発", tmp_path, lambda: None, lambda _: None)
    if denied:
        with pytest.raises(coding_agents.antigravity_cli_brain.CLIError) as exc:
            coding_agents.run_git(*args)
        assert exc.value.reason == "permission_denied"
    else:
        assert coding_agents.run_git(*args) == "作業報告"


def test_claude_git_resumes_session_and_reports_new_id(monkeypatch, tmp_path):
    monkeypatch.setattr(coding_agents.claude_code_brain, "executable", lambda: "claude")
    commands = []

    def invoke(command, workspace, prompt, check, *, timeout, raw_stdin, env, label, on_line):
        commands.append(command)
        if "--resume" in command and command[command.index("--resume") + 1] == "gone":
            # Shape observed from the official CLI for an unknown session ID.
            on_line(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                                "num_turns": 0, "session_id": "gone"}))
            return 1, "", "No conversation found with session ID: gone"
        on_line(json.dumps({"type": "system", "subtype": "init", "session_id": "s-2"}))
        on_line(json.dumps({"type": "result", "subtype": "success", "result": "続きの報告", "session_id": "s-2"}))
        return 0, "", ""

    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", invoke)
    seen = []
    args = ("claude_code", {}, "続き", tmp_path, lambda: None, lambda _: None)
    assert coding_agents.run_git(*args, resume="s-1", on_session=seen.append) == "続きの報告"
    assert commands[0][commands[0].index("--resume") + 1] == "s-1" and "--no-session-persistence" not in commands[0]
    assert seen == ["s-2"]
    with pytest.raises(coding_agents.antigravity_cli_brain.CLIError) as exc:
        coding_agents.run_git(*args, resume="gone", on_session=seen.append)
    assert exc.value.reason == "resume_unavailable" and seen == ["s-2"]


def test_antigravity_git_resumes_only_the_same_conversation(monkeypatch, tmp_path):
    conversation = "83d75605-0804-4d10-8787-fef77fe44190"
    other = "11111111-2222-4333-8444-555555555555"
    monkeypatch.setattr(coding_agents.antigravity_cli, "executable", lambda: "agy")
    reported = {"id": conversation}

    def invoke(command, workspace, prompt, check, *, timeout, on_line):
        assert command[command.index("--conversation") + 1] == conversation
        on_line(json.dumps({"event": "init", "conversation_id": reported["id"], "init": {}}))
        on_line(json.dumps({"event": "result", "result": {
            "conversation_id": reported["id"], "status": "SUCCESS", "response": "続きの報告"}}))
        return 0, "", ""

    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", invoke)
    seen = []
    args = ("antigravity_cli", {}, "続き", tmp_path, lambda: None, lambda _: None)
    assert coding_agents.run_git(*args, resume=conversation, on_session=seen.append) == "続きの報告"
    assert seen == [conversation]
    reported["id"] = other
    with pytest.raises(coding_agents.antigravity_cli_brain.CLIError) as exc:
        coding_agents.run_git(*args, resume=conversation)
    assert exc.value.reason == "resume_unavailable"
    with pytest.raises(ValueError):
        coding_agents.run_git(*args, resume="--not-an-id")


def test_codex_git_persists_and_resumes_thread(monkeypatch, tmp_path):
    monkeypatch.setenv("PETIT_CODEX_HOME", str(tmp_path / "codex-home"))
    class DevelopmentRPC(FakeRPC):
        def __init__(self, *, workspace, development):
            super().__init__(workspace=workspace)

        def request(self, method, params=None, **kwargs):
            if method == "thread/resume" and params["threadId"] == "gone":
                self.requests.append((method, params))
                raise codex_brain.ResumeUnavailable("synthetic")
            return super().request(method, params, **kwargs)

    monkeypatch.setattr(codex_brain, "RPC", DevelopmentRPC)
    FakeRPC.clients = []
    FakeRPC.scripts = [[delta("初回"), complete()], [delta("続き"), complete()], []]
    seen = []
    args = ("codex", {}, "目的", tmp_path, lambda: None, lambda _: None)
    assert coding_agents.run_git(*args, on_session=seen.append) == "初回"
    start = next(params for method, params in FakeRPC.clients[0].requests if method == "thread/start")
    assert start["ephemeral"] is False
    assert coding_agents.run_git(*args, resume="synthetic-cli-thread", on_session=seen.append) == "続き"
    methods = [method for method, _ in FakeRPC.clients[1].requests]
    assert "thread/resume" in methods and "thread/start" not in methods
    assert seen == ["synthetic-cli-thread", "synthetic-cli-thread"]
    with pytest.raises(coding_agents.antigravity_cli_brain.CLIError) as exc:
        coding_agents.run_git(*args, resume="gone")
    assert exc.value.reason == "resume_unavailable" and FakeRPC.clients[2].closed


def test_codex_pc_uses_ephemeral_thread_when_home_is_shared(monkeypatch, tmp_path):
    monkeypatch.setenv("PETIT_CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setattr(codex_brain.Path, "home", lambda: tmp_path)
    FakeRPC.clients = []
    FakeRPC.scripts = [[delta("調査完了"), complete()]]
    monkeypatch.setattr(codex_brain, "RPC", FakeRPC)
    on_session = Mock()

    assert coding_agents.run_pc("codex", {}, "目的", tmp_path, Mock(), lambda: None, Mock(),
                                on_session=on_session) == "調査完了"
    params = next(params for method, params in FakeRPC.clients[0].requests if method == "thread/start")
    assert params["ephemeral"] is True and params["permissions"] == codex_brain.PERMISSIONS
    assert params["dynamicTools"]
    on_session.assert_not_called()


def test_structured_run_publishes_stream_activity_and_progress_details(monkeypatch):
    from backend import coding_stream
    turns = iter([
        ({"role": "assistant", "content": "Serverを確認します", "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "list_pc_dir", "arguments": '{"path": "C:\\\\#Project"}'}}
        ]}, {}),
        ({"role": "assistant", "content": "フォルダ一覧です", "tool_calls": []}, {}),
    ])
    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "completion", lambda *a, **kw: next(turns))
    recorded = []
    job_id = "stream-test-job"
    try:
        with coding_stream.bind(job_id):
            reply = coding_agents.run(
                "antigravity_cli", {"model": "gemini-test"}, "一覧教えて",
                lambda name, args: {"path": args["path"], "directories": ["Server"], "files": []},
                lambda: None, lambda kind, detail="": recorded.append((kind, detail)),
                catalog=coding_agents.PC_CATALOG, instructions=coding_agents.PC_INSTRUCTIONS,
            )
            snap = coding_stream.snapshot(job_id)
    finally:
        coding_stream.clear(job_id)
    assert reply == "フォルダ一覧です"
    assert ("model_response", "Serverを確認します") in recorded
    assert ("tool_result", "list_pc_dir: フォルダ 1件 / ファイル 0件") in recorded
    assert "Serverを確認します" in snap["draft"] and "フォルダ一覧です" in snap["draft"]
    assert any("list_pc_dir" in item for item in snap["activity"])


def test_native_cli_tool_steps_are_described_without_contents(tmp_path):
    describe = coding_agents._describe_cli_tool
    assert describe("Bash", {"command": "git status\n -sb"}) == "コマンド実行: git status -sb"
    assert describe("Read", {"file_path": str(tmp_path / "src" / "app.py")}, tmp_path) == "読み取り: " + str(Path("src") / "app.py")
    assert describe("Edit", {"file_path": "a.py", "old_string": "secret", "new_string": "x"}) == "編集: a.py"
    assert describe("Grep", {"pattern": "TODO", "path": "src"}) == "検索: TODO (src)"
    assert describe("commandExecution", {"command": ["npm", "test"], "path": ""}) == "コマンド実行: npm test"
    assert describe("TodoWrite", None) == "TodoWrite"
    assert len(describe("Bash", {"command": "x" * 500})) < 200


def test_trace_publishes_live_step_and_stored_event():
    from backend import coding_stream
    seen = []
    with coding_stream.bind("trace-job"):
        coding_agents._trace(lambda kind, detail="": seen.append((kind, detail)), "コマンド実行: git log")
    try:
        assert seen == [("cli_tool", "コマンド実行: git log")]
        assert coding_stream.snapshot("trace-job")["activity"] == ["コマンド実行: git log"]
    finally:
        coding_stream.clear("trace-job")


def test_native_request_reaches_the_cli_as_written_with_one_short_note(monkeypatch):
    seen = {}

    def capture(target, prompt, workspace, check, progress, resume, session):
        seen["prompt"] = prompt
        return "done"

    monkeypatch.setattr(coding_agents, "_run_claude_git", capture)
    request = "ログイン画面の文言を直して。\nテストも通して。"
    coding_agents.run_git("claude_code", {}, request, Path("."), lambda: None, lambda *a: None)
    assert seen["prompt"].startswith(request)
    note = seen["prompt"][len(request):]
    # Nothing about how to work: only what the CLI cannot know by itself.
    assert "push" in note and "日本語" in note and len(note) < 120
    for word in ("commit", "テスト", "検査", "build", "Follow", "inspect"):
        assert word not in note


def test_job_time_limit_is_configurable_and_longer_than_a_quick_fix():
    from backend import config
    assert config.CODING_JOB_TIMEOUT_SECONDS >= 3600 or "PETIT_CODING_JOB_TIMEOUT_MINUTES" in __import__("os").environ


def test_git_clis_receive_add_dir_flags_for_extra_dirs(monkeypatch, tmp_path):
    seen_commands = []

    def fake_invoke(command, workspace, prompt, check, **kwargs):
        seen_commands.append(list(command))
        if "claude" in str(command[0]):
            kwargs["on_line"]('{"type":"system","subtype":"init","session_id":"s1"}')
            kwargs["on_line"]('{"type":"result","subtype":"success","is_error":false,"result":"ok"}')
        else:
            cid = "83d75605-0804-4d10-8787-fef77fe44190"
            kwargs["on_line"](json.dumps({"event": "init", "conversation_id": cid, "init": {}}))
            kwargs["on_line"](json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok", "error": ""}}))
        return 0, "", ""

    monkeypatch.setattr(coding_agents.claude_code_brain, "executable", lambda: "claude")
    monkeypatch.setattr(coding_agents.antigravity_cli, "executable", lambda: "agy")
    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", fake_invoke)

    extra_a = str(tmp_path / "extra_a")
    extra_b = str(tmp_path / "extra_b")
    coding_agents.run_git("claude_code", {}, "goal", tmp_path, lambda: None, lambda *a: None, extra_dirs=[extra_a, extra_b])
    coding_agents.run_git("antigravity_cli", {}, "goal", tmp_path, lambda: None, lambda *a: None, extra_dirs=[extra_a])

    assert seen_commands[0].count("--add-dir") == 2
    assert extra_a in seen_commands[0] and extra_b in seen_commands[0]
    assert seen_commands[1].count("--add-dir") == 1
    assert extra_a in seen_commands[1]


def test_compact_tool_output_bounds_large_payloads():
    cmd_out = coding_agents._compact_tool_output(
        "run_pc_command",
        {"executed": True, "returncode": 0, "stdout": "A" * 5000 + "Z" * 6000, "stderr": "E" * 6000},
    )
    assert cmd_out["stdout_truncated"] is True
    assert "中略" in cmd_out["stdout"]
    assert cmd_out["stdout"].startswith("A" * 100)
    assert cmd_out["stdout"].endswith("Z" * 100)
    assert cmd_out["stderr_truncated"] is True

    dir_out = coding_agents._compact_tool_output(
        "list_pc_dir",
        {"path": "C:/test", "directories": [f"d{i}" for i in range(150)], "files": ["a.txt"]},
    )
    assert dir_out["truncated"] is True
    assert dir_out["directories_total"] == 150
    assert len(dir_out["directories"]) == 100

    read_out = coding_agents._compact_tool_output(
        "read_pc_file",
        {"content": "x" * 40000},
    )
    assert read_out["truncated"] is True
    assert read_out["original_chars"] == 40000
    assert len(read_out["content"]) == 32000


def test_prune_tool_messages_compacts_old_and_superseded_results():
    big_a = json.dumps({"content": "A" * 1000}, ensure_ascii=False)
    big_b = json.dumps({"content": "B" * 1000}, ensure_ascii=False)
    big_a2 = json.dumps({"content": "A2" * 600}, ensure_ascii=False)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "goal"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_pc_file", "arguments": '{"path":"C:/a.txt"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": big_a},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "read_pc_file", "arguments": '{"path":"C:/b.txt"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c2", "content": big_b},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c3", "type": "function", "function": {"name": "read_pc_file", "arguments": '{"path":"C:/a.txt"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c3", "content": big_a2},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c4", "type": "function", "function": {"name": "list_pc_dir", "arguments": '{"path":"C:/"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c4", "content": json.dumps({"directories": ["x"], "files": []})},
    ]
    pruned = coding_agents._prune_tool_messages(messages, keep_recent_rounds=2)
    # Round 1 (c1) is older than recent 2 rounds AND superseded by c3.
    c1_msg = next(m for m in pruned if m.get("tool_call_id") == "c1")
    assert json.loads(c1_msg["content"])["compacted"] is True
    # Round 2 (c2) is older than recent 2 rounds (rounds 3 and 4).
    c2_msg = next(m for m in pruned if m.get("tool_call_id") == "c2")
    assert json.loads(c2_msg["content"])["compacted"] is True
    # Round 3 (c3) is within recent 2 rounds and not superseded.
    c3_msg = next(m for m in pruned if m.get("tool_call_id") == "c3")
    assert c3_msg["content"] == big_a2
    # Round 4 (c4) is already small (< threshold) so kept as-is.
    c4_msg = next(m for m in pruned if m.get("tool_call_id") == "c4")
    assert "directories" in c4_msg["content"]


def test_run_prunes_messages_before_sending_to_cli(monkeypatch):
    seen_lengths = []
    step_num = {"n": 0}

    def fake_completion(target, messages, catalog, check, **kwargs):
        seen_lengths.append(len(json.dumps(messages, ensure_ascii=False)))
        step_num["n"] += 1
        n = step_num["n"]
        if n <= 3:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"call_{n}", "type": "function",
                                "function": {"name": "read_pc_file", "arguments": json.dumps({"path": f"C:/f{n}.txt"})}}],
            }, {}
        return {"role": "assistant", "content": "完了"}, {}

    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "completion", fake_completion)
    reply = coding_agents.run(
        "antigravity_cli", {"model": "gemini-test"}, "調査",
        lambda name, args: {"content": "X" * 5000},
        lambda: None, lambda *a: None,
        catalog=coding_agents.PC_CATALOG, instructions=coding_agents.PC_INSTRUCTIONS,
    )
    assert reply == "完了"
    # Step 4 has 3 prior tool calls; call_1 was pruned so payload stays well below 3 * 5000.
    assert seen_lengths[-1] < 13000


def test_codex_git_ignores_compaction_and_other_turn_completions(monkeypatch, tmp_path):
    monkeypatch.delenv("PETIT_CODEX_HOME", raising=False)
    class DevelopmentRPC(FakeRPC):
        def __init__(self, *, workspace, development):
            super().__init__(workspace=workspace)

    FakeRPC.clients = []
    FakeRPC.scripts = [[
        {"method": "item/started", "params": {"turnId": "synthetic-cli-turn", "item": {"id": "c1", "type": "contextCompaction"}}},
        {"method": "thread/compacted", "params": {"threadId": "synthetic-cli-thread", "turnId": "compaction-turn"}},
        {"method": "turn/completed", "params": {"turn": {"id": "compaction-turn", "status": "completed"}}},
        {"method": "item/agentMessage/delta", "params": {"turnId": "compaction-turn", "delta": "無視されるテキスト"}},
        {"method": "item/agentMessage/delta", "params": {"turnId": "synthetic-cli-turn", "delta": "圧縮後も完了"}},
        {"method": "turn/completed", "params": {"turn": {"id": "synthetic-cli-turn", "status": "completed"}}},
    ]]
    monkeypatch.setattr(codex_brain, "RPC", DevelopmentRPC)
    events = []
    result = coding_agents.run_git(
        "codex", {"model": "gpt-6.2-sol"}, "目的", tmp_path, lambda: None,
        lambda kind, detail="": events.append((kind, detail)),
    )
    assert result == "圧縮後も完了"
    assert ("cli_tool", "コンテキストを圧縮中...") in events


def test_claude_git_handles_compact_boundary_without_stopping(monkeypatch, tmp_path):
    monkeypatch.setattr(coding_agents.claude_code_brain, "executable", lambda: "claude")

    def invoke(command, workspace, prompt, check, *, timeout, raw_stdin, env, label, on_line):
        on_line(json.dumps({"type": "system", "subtype": "init", "session_id": "s-compact"}))
        on_line(json.dumps({"type": "system", "subtype": "status", "status": "compacting", "session_id": "s-compact"}))
        on_line(json.dumps({"type": "system", "subtype": "compact_boundary", "session_id": "s-compact"}))
        on_line(json.dumps({"type": "result", "subtype": "success", "result": "圧縮後に完了", "session_id": "s-compact"}))
        return 0, "", ""

    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", invoke)
    events = []
    result = coding_agents.run_git(
        "claude_code", {}, "開発", tmp_path, lambda: None,
        lambda kind, detail="": events.append((kind, detail)),
    )
    assert result == "圧縮後に完了"
    assert ("cli_tool", "コンテキストを圧縮中...") in events


def test_antigravity_git_handles_compaction_event_without_stopping(monkeypatch, tmp_path):
    conversation = "83d75605-0804-4d10-8787-fef77fe44190"
    monkeypatch.setattr(coding_agents.antigravity_cli, "executable", lambda: "agy")

    def invoke(command, workspace, prompt, check, *, timeout, on_line):
        on_line(json.dumps({"event": "init", "conversation_id": conversation, "init": {}}))
        on_line(json.dumps({"event": "compaction", "compaction": {"conversation_id": conversation}}))
        on_line(json.dumps({"event": "result", "result": {
            "conversation_id": conversation, "status": "SUCCESS", "response": "圧縮後に完了"}}))
        return 0, "", ""

    monkeypatch.setattr(coding_agents.antigravity_cli_brain, "invoke", invoke)
    events = []
    result = coding_agents.run_git(
        "antigravity_cli", {}, "開発", tmp_path, lambda: None,
        lambda kind, detail="": events.append((kind, detail)),
    )
    assert result == "圧縮後に完了"
    assert ("cli_tool", "コンテキストを圧縮中...") in events
