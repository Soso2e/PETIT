"""One native Tool loop. Language decisions belong to the model."""
from __future__ import annotations

import json
import hashlib
import re
import time
from typing import Any

from . import config, conversation_store as store, db, dialogue_state, lmstudio_client, petit_home, request_context, time_context, tools, turn_stream
from .petit_prompt import voice_turn_instructions

# A reviewed public catalog, never the registry's internal approval executors.
# Optional integrations simply disappear when their Tools are not registered.
PUBLIC_TOOLS = {
    "list_coding_repositories", "add_coding_repository", "propose_development_job", "get_coding_task_status", "list_development_threads", "cancel_coding_task",
    "get_current_time", "get_tasks", "get_schedule", "save_memory", "search_memory", "manage_memory",
    "get_work_status", "get_work_report", "start_work_session", "update_work_session", "record_past_work", "delete_work_session",
    "create_task", "update_task", "complete_task", "set_task_parent", "get_task_sync_status",
    "retry_task_sync", "add_schedule", "get_project_status", "register_project", "record_project_checkpoint",
    "get_local_development_status", "search_conversations", "list_project_workspaces",
    "link_project_workspace", "unlink_project_workspace", "find_projects",
    "delegate_background_research", "get_background_research_status",
    "get_reminders", "create_reminder", "manage_reminder", "search_brain_notes", "search_petit_docs",
    "create_discord_reminder", "list_discord_reminders", "cancel_discord_reminder", "send_discord_file",
    "search_notion", "gmail_search", "gmail_get_message", "get_weather", "search_news",
    "get_persona", "update_persona_file",
    "open_worktree", "list_worktrees", "get_worktree_status", "run_worktree_check", "commit_worktree",
    "push_worktree", "create_worktree_pull_request", "close_worktree",
    "list_home_files", "read_home_file", "search_home_files", "write_home_file", "edit_home_file",
    "delegate_to_agent", "get_delegation_status", "cancel_delegation",
}
LOCAL_WRITES = {
    "delegate_coding_task", "add_coding_repository", "propose_development_job", "cancel_coding_task", "delegate_background_research", "delegate_to_agent",
    "start_work_session", "update_work_session", "record_past_work", "delete_work_session", "save_memory", "create_task",
    "update_task", "complete_task", "set_task_parent", "retry_task_sync",
    "create_internal_project", "add_internal_project_alias", "activate_internal_project",
    "save_project_completion", "link_project_workspace", "unlink_project_workspace",
    "register_project", "send_discord_file",
}
MAX_CALLS = 12
# PETIT Home (L0) and worktrees (L1) are reachable from every Brain through Core Tools.
HOME_HINT = ("\nPETIT Home（プティの作業ディレクトリ）のファイルは *_home_file Tool で読み書きでき、memory/ や skills/ に覚えたことを残してよい。"
             "人格ファイルは update_persona_file（差分承認）。リポジトリの開発・調査は propose_development_job で開始確認を取る。")
MAX_ROUNDS = 8


class TurnCancelled(RuntimeError):
    pass
INSTRUCTIONS = """
意図・対象・情報源・Toolの順序はあなたが判断する。Tool不要ならそのまま答える。Toolの細かい使い方は各Toolの説明に従う。
Toolのない作業を、後でやる・自動で進めると約束しない。
タスク・予定・記憶・作業記録の作成・更新・完了・削除や状態確認を求められたら、必ず対応するToolを実行し、その返り値だけを根拠に答える。
このターンでToolを実行していないのに「追加しました」「更新しました」「完了にしました」「登録済み」などと断定せず、Toolの返り値にないIDや結果を推測・補完しない。
記憶の訂正は、search_memoryで既存の記憶を見つけて置き換える。追記だけで済ませない。
会話で言及した対象と保存済みの作業状態を区別し、開始済みかは現在の作業状態で確かめる。
プロジェクトとフォルダは確認済みの紐付けだけ使い、似た名前から推測しない。
文書の記述・更新日時、観測時点のGit状態、テスト実行の証拠はそれぞれ別の情報として扱う。
ローカルbranch同士の差をリモートとの差と表現しない。upstream未設定・unknown・欠損を0や成功に補完しない。
PETIT自身の使い方・機能・仕様・設定について聞かれたら、推測せず search_petit_docs で調べてから答える。目標・未実装と実装済みを区別する。
TimeTreeのラベル work / my plan は別枠（にこの予定）であり、聞かれるまで取得・回答しない。にこの予定を聞かれた場合のみ get_schedule(scope='nico') で確認する。
"""

UNVERIFIED_MUTATION_CORRECTION = (
    "【システム検知】このターンでは書き込み・確認Toolがまだ実行されていません。"
    "タスクや予定の作成・更新・完了・確認が必要なら今すぐ対応するToolを呼び出してください。"
    "Toolを呼ばない場合は、未実行であることを正直に伝え、存在しないIDや完了報告を書かないでください。"
)
UNVERIFIED_MUTATION_NOTICE = (
    "\n\n（※システム注記: このターンでは書き込みToolが実行されていないため、"
    "データベースへの作成・更新・完了は反映されていません。）"
)
_MUTATION_CLAIM_RE = re.compile(
    r"(?:追加|作成|更新|登録|保存|削除|変更|設定)しました"
    r"|新規作成済み"
    r"|完了に(?:しました|いたしました|変更|更新|マーク)"
    r"|期限を.{0,24}にしました"
    r"|期限.{0,20}に更新"
)
_UNCHECKED_STORAGE_CLAIM_RE = re.compile(
    r"(?:データベース|SQLite|タスク一覧|Notion).{0,24}(?:追加済み|登録済み|保存済み|作成済み|追加しています|登録しています|保存しています)"
    r"|(?:もう|すでに|先ほど)(?:追加|作成|登録)済み"
)
_NEGATION_RE = re.compile(
    r"していません|しませんでした|できていません|できません|されていません|行っていません|実行していません|未実行|まだ"
)


def _claims_unverified_mutation(reply: str, used: list[dict[str, Any]]) -> bool:
    """Detect when a model claims a write/DB mutation succeeded without running a write Tool."""
    from .brain_catalog import DISCOVER

    if any(x.get("name") != DISCOVER and tools.risk_for(str(x.get("name") or "")) != "safe_read" for x in used):
        return False
    has_any_tool = any(x.get("name") != DISCOVER for x in used)
    for segment in re.split(r"[\n。！？!?]+", reply):
        text = segment.strip()
        if not text or _NEGATION_RE.search(text):
            continue
        if _MUTATION_CLAIM_RE.search(text):
            return True
        if not has_any_tool and _UNCHECKED_STORAGE_CLAIM_RE.search(text):
            return True
    return False


def check_provider(thread: dict) -> dict:
    target = lmstudio_client.endpoint("chat")
    if target.get("provider") == "antigravity_cli":
        from .antigravity_cli import require_production_permission
        try:
            require_production_permission()
        except ValueError as exc:
            raise lmstudio_client.LMStudioError(str(exc)) from None
    if target.get("provider") == "claude_code":
        from .claude_code_brain import require_production_permission
        try:
            require_production_permission()
        except ValueError as exc:
            raise lmstudio_client.LMStudioError(str(exc)) from None
    if target.get("provider") == "antigravity_sdk":
        from .provider_runtime import RETIRED_SDK_MESSAGE
        raise lmstudio_client.LMStudioError(RETIRED_SDK_MESSAGE)
    if thread["privacy"] == "local_only" and (
        target.get("provider") != "lm_studio" or lmstudio_client.image_egress_is_external(target)
    ):
        raise lmstudio_client.LMStudioError("ローカル専用の会話です。ローカルProviderを選択してください。")
    return target


def schemas() -> list[dict]:
    from .brain_catalog import available
    from . import setup_store
    local_only, setup = request_context.local_only(), setup_store.load()
    return [item for item in tools.openai_tools_schema()
            if item["function"]["name"] in PUBLIC_TOOLS and available(item, local_only=local_only, setup=setup)]


def failed(raw: str) -> bool:
    if raw.startswith("[error]"):
        return True
    try:
        value = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(value, dict):
        return False
    if value.get("error") or value.get("ok") is False:
        return True
    if any(value.get(k) is True for k in ("saved", "updated", "completed", "added", "already_exists", "already_active", "reused")):
        return False
    return any(value.get(k) is False for k in ("created", "saved", "updated", "completed", "added", "started"))


def compact(raw: str, tool_name: str) -> str:
    try:
        value = json.loads(raw)
    except ValueError:
        return raw[:6000]
    if tool_name == "search_memory" and isinstance(value, dict):
        # Preserve balance across memories, episodes, and vault notes so one source doesn't starve the others.
        limits = {"memories": 6, "episodes": 3, "vault_notes": 3}
        value["context_limit"] = 12
        for key, cap in limits.items():
            rows = value.get(key) or []
            value[key] = rows[:cap]
        value["additional_search_available"] = True
    def trim(item):
        if isinstance(item, str):
            return item[:2200]
        if isinstance(item, list):
            return [trim(x) for x in item[:25]]
        if isinstance(item, dict):
            return {k: trim(v) for k, v in item.items() if k not in {"embedding", "raw", "metadata_json"}}
        return item
    rendered = store.encode(trim(value))
    return rendered if len(rendered) <= 12000 else store.encode({
        "truncated": True, "excerpt": rendered[:11000], "request_narrower_results": True})


def execute(request_id: str, call: dict, arguments: dict) -> str:
    if store.load_turn(request_id)["cancel_requested"]:
        raise TurnCancelled("取消要求を受け付けました。すでに実行された操作は取り消していません。")
    name = call["function"]["name"]
    writing = tools.risk_for(name) != "safe_read"
    if name == "save_memory" and request_context.local_only():
        with db.get_connection() as connection:
            columns = {r["name"] for r in connection.execute("PRAGMA table_info(memory)")}
        if "visibility" not in columns:
            return store.encode({"error": "private_memory_storage_unavailable", "saved": False})
    previous = store.receipt(request_id, call["id"]) if writing else None
    if previous:
        if previous["tool"] != name or previous["arguments_json"] != store.encode(arguments):
            return store.encode({"error": "tool_call_id_reused"})
        return previous["result"] or store.encode({"error": "effect_result_unknown", "retry_allowed": False})
    if not writing:
        return tools.dispatch(name, arguments)
    with db.get_connection() as connection:
        same = connection.execute(
            "SELECT result,status FROM effect_receipts WHERE request_id=? AND tool=? AND arguments_json=?",
            (request_id, name, store.encode(arguments))).fetchone()
    if same:
        return same["result"] or store.encode({"error": "effect_result_unknown", "retry_allowed": False})
    if name in LOCAL_WRITES:
        # The existing service, its outbox entries and the receipt commit together.
        with db.write_transaction() as connection:
            store.begin_effect(request_id, call, arguments)
            connection.execute("SAVEPOINT tool_effect")
            raw = tools.dispatch(name, arguments)
            if failed(raw):
                connection.execute("ROLLBACK TO tool_effect")
            connection.execute("RELEASE tool_effect")
            store.end_effect(request_id, call["id"], raw, "failed" if failed(raw) else "applied")
            return raw
    store.begin_effect(request_id, call, arguments)
    try:
        raw = tools.dispatch(name, arguments)
    except BaseException:
        store.end_effect(request_id, call["id"], "", "unknown")
        raise
    # A non-local failure can have occurred after delivery; never retry it.
    store.end_effect(request_id, call["id"], raw, "unknown" if failed(raw) else "applied")
    return raw


def _model_route(target: dict, used: list, llm_call_count: int) -> dict:
    return {
        "kind": "brain",
        "actual_route": "chat",
        "llm_call_count": llm_call_count,
        "provider": target.get("provider"),
        "model": target.get("model"),
        "transport": "cli" if target.get("provider") in {"antigravity_cli", "claude_code"} else "api",
        "fallback": bool(target.get("fallback_reason")),
        "fallback_reason": target.get("fallback_reason"),
        "tools": [x["name"] for x in used],
    }


def _format_direct_job_reply(job: dict) -> str:
    status = job.get("status")
    summary = str(job.get("summary") or "").strip()
    error = str(job.get("error") or "").strip()
    if status == "waiting_approval":
        note = "承認が必要な操作があります。PETITの開発タブで確認してください。"
        return (summary + "\n\n" + note) if summary else note
    if status in {"failed", "cancelled", "interrupted"}:
        return error or summary or "CLIの実行に失敗しました。"
    if status in {"proposed", "queued", "running"}:
        return f"CLIで実行中です（job_id: {job['id']}）。完了したらPETITの開発タブで結果を確認できます。"
    return summary or "CLIの実行が完了しました。"


def _run(request_id: str, *, messages: list[dict] | None = None, used_tools: list | None = None) -> dict:
    row = store.load_turn(request_id)
    thread = store.thread(row["thread_id"])
    target = check_provider(thread)
    identity_keys = ("provider", "profile", "model", "base_url")
    provider_key = hashlib.sha256(store.encode({k: target.get(k) for k in
        identity_keys}).encode()).hexdigest()
    with db.get_connection() as connection:
        pinned = connection.execute("SELECT provider_key FROM turns WHERE request_id=?", (request_id,)).fetchone()[0]
        if pinned and pinned != provider_key:
            raise lmstudio_client.LMStudioError("依頼中にProviderが変更されました。保存した文脈を別Providerへ自動再送しません。")
        connection.execute("UPDATE turns SET provider_key=? WHERE request_id=?", (provider_key, request_id))
    if target.get("provider") == "codex":
        from . import codex_brain
        return codex_brain.run(request_id, target, messages=messages, used_tools=used_tools)
    from . import delegations, setup_store
    settings = setup_store.load()
    if target.get("provider") == "claude_code":
        from . import claude_agent
        if claude_agent.enabled(settings) or delegations.is_work_thread(row["thread_id"]):
            # Agent mode: the CLI works in PETIT Home and calls PETIT Tools over MCP.
            return claude_agent.run(request_id, target, messages=messages, used_tools=used_tools)
    from .brain_catalog import Catalog, DISCOVER
    from .provider_runtime import validate_arguments
    catalog = Catalog()
    front_turn = delegations.is_front_turn(settings, target.get("provider"))
    if front_turn:
        catalog.selected |= delegations.FRONT_DIRECT
    # Restore requested detail schemas after Approval without a second router.
    for prior in messages or []:
        for call in prior.get("tool_calls", []):
            if call.get("function", {}).get("name") == DISCOVER:
                try:
                    catalog.discover(call["function"].get("arguments", "{}"))
                except ValueError:
                    pass
    used = list(used_tools or [])
    if messages is None:
        payload = json.loads(row["input_json"])
        focus = dialogue_state.load(row["thread_id"]).get("focus_stack", [])[-3:]
        persona = petit_home.persona()
        messages = [{"role": "system", "content": persona + voice_turn_instructions() + INSTRUCTIONS +
                    "\n詳細schemaはdiscover_toolsで取得する。" +
                    # The Front Brain hands Home and repository work to a CLI; only other Brains get the Home hint.
                    (delegations.FRONT_HINT if front_turn else HOME_HINT) +
                    "\nCapability一覧: " + catalog.index()},
                    {"role": "user", "content": "Coreの現在時刻（参考メタデータ）: " +
                     time_context.current_datetime().isoformat(timespec="seconds")}]
        messages.extend(store.history(row["thread_id"]))
        if focus:
            messages.append({"role": "user", "content": "同じ会話で確認済みの対象ID（参考データ）: " + store.encode(focus)})
        from . import service_sync
        alert = service_sync.warning()
        if alert:
            messages.append({"role": "system", "content": "運用アラートはCoreが末尾に表示する。本文には重ねて書かない。未解決の事実: " + alert})
        # After the history, so the stable prefix (persona + past turns) stays cacheable.
        from . import ambient
        known = ambient.build(row["thread_id"], user_message=payload.get("message"))
        if known["text"]:
            messages.append({"role": "user", "content": known["text"]})
            with db.get_connection() as c:
                ambient.record(c, row["thread_id"], request_id, known)
        if payload.get("channel_context"):
            messages.append({"role": "user", "content": str(payload["channel_context"])})
        messages.append({"role": "user", "content": payload["message"]})
    from . import service_sync
    with db.get_connection() as c:
        store.event(c, row["thread_id"], request_id, "brain_context_metrics", {
            "prompt_chars":len(petit_home.persona() + voice_turn_instructions() + INSTRUCTIONS),
            "history_chars":sum(len(str(x.get("content") or "")) for x in store.history(row["thread_id"])),
            "state_chars":len(store.encode(dialogue_state.load(row["thread_id"]).get("focus_stack", [])[-3:])),
            "index_chars":len(catalog.index()), "alerts_chars":len(service_sync.warning()), "tokens":None})
    # A Brain fallback starts over; never keep the failed Brain's draft on screen.
    turn_stream.reset_text(request_id)
    unverified_mutation_retries = 0
    for _round in range(MAX_ROUNDS):
        if store.load_turn(request_id)["cancel_requested"]:
            raise TurnCancelled("取消要求を受け付けました。すでに実行された操作は取り消していません。")
        check_provider(thread)
        turn_stream.phase(request_id, "thinking", round=_round + 1)
        if target.get("provider") == "antigravity_cli":
            from .antigravity_cli_brain import step
            response = step(request_id, target, messages, catalog)
        elif target.get("provider") == "claude_code":
            from .claude_code_brain import step as claude_step
            response = claude_step(request_id, target, messages, catalog)
        else:
            selected_schemas = catalog.schemas()
            call_started = time.monotonic()
            # Display-only draft. The ledger keeps the validated final reply.
            stream_kwargs = {"on_delta": lambda text: turn_stream.delta(request_id, text)} \
                if config.STREAM_REPLIES and turn_stream.snapshot(request_id) else {}
            response = lmstudio_client.chat_completion(messages, tools=selected_schemas or None, route="chat",
                                                       max_tokens=1600, target_override=target, **stream_kwargs)
            with db.get_connection() as c:
                metrics = lmstudio_client._turn_metrics.get() or {}
                usage = (metrics.get("usage") or [None])[-1]
                store.event(c, row["thread_id"], request_id, "brain_call_metrics", {"round":_round + 1,
                    "tool_schema_count":len(selected_schemas), "tool_schema_chars":len(store.encode(selected_schemas)),
                    "message_chars":sum(len(str(x.get("content") or "")) for x in messages),
                    "call_seconds":round(time.monotonic()-call_started, 4), "usage":usage})
        calls = response.get("tool_calls") or []
        if calls:
            turn_stream.reset_text(request_id)
        if not calls:
            from . import coding_jobs
            reply = str(response.get("content") or "").strip()
            if not reply:
                raise lmstudio_client.LMStudioError("モデルから返答を取得できませんでした。")
            if _claims_unverified_mutation(reply, used):
                with db.get_connection() as c:
                    store.event(c, row["thread_id"], request_id, "unverified_mutation_guard", {
                        "round": _round + 1,
                        "retry": unverified_mutation_retries,
                        "used_tools": [x["name"] for x in used],
                    })
                if unverified_mutation_retries == 0 and _round + 1 < MAX_ROUNDS:
                    unverified_mutation_retries += 1
                    turn_stream.reset_text(request_id)
                    messages.append({"role": "assistant", "content": reply})
                    messages.append({"role": "user", "content": UNVERIFIED_MUTATION_CORRECTION})
                    continue
                reply += UNVERIFIED_MUTATION_NOTICE
            reply += delegations.turn_notice(request_id)
            reply += coding_jobs.turn_development_notice(request_id, reply)
            return store.finish(request_id, {"reply": reply, "used_tools": used,
                "model_route": _model_route(target, used, _round + 1)})
        if len(used) + len(calls) > MAX_CALLS:
            raise lmstudio_client.LMStudioError("Tool呼出しの上限に達しました。依頼を絞ってください。")
        # Preserve the provider's native assistant call and reasoning_content.
        assistant = {k: response[k] for k in ("role", "content", "tool_calls", "reasoning_content") if k in response}
        assistant["role"] = "assistant"
        messages.append(assistant)
        waiting = False
        for index, call in enumerate(calls):
            name = call.get("function", {}).get("name", "")
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise lmstudio_client.LMStudioError("Tool call IDを取得できませんでした。")
            raw = None
            tool_started = time.monotonic()
            turn_stream.phase(request_id, "tool", tool=name if name in PUBLIC_TOOLS or name == DISCOVER else None)
            try:
                if name == DISCOVER:
                    if len(used) >= MAX_CALLS:
                        raise ValueError("tool_limit")
                    raw = catalog.discover(call["function"].get("arguments", "{}"))
                    used.append({"name": name, "arguments": call["function"].get("arguments", "{}")})
                    messages.append({"role":"tool", "tool_call_id":call_id, "content":raw})
                    continue
                live = {x["function"]["name"]:x["function"] for x in catalog.full()}
                if name not in live:
                    raise ValueError("tool_not_public_or_unavailable")
                arguments = tools.parse_arguments(name, validate_arguments(live[name]["parameters"], call["function"].get("arguments", "{}")))
                if tools.requires_confirmation(name):
                    store.propose(request_id, call, arguments)
                    waiting = True
                    # All calls in this assistant batch get a matching result.
                    raw = store.encode({"status": "awaiting_user_approval"})
                else:
                    raw = execute(request_id, call, arguments)
                used.append({"name": name, "arguments": store.encode(arguments)})
            except (ValueError, TypeError) as exc:
                raw = store.encode({"error": str(exc)})
            with db.get_connection() as c:
                store.event(c, row["thread_id"], request_id, "brain_tool_metrics", {"tool":name if name in PUBLIC_TOOLS else "unknown",
                    "seconds":round(time.monotonic()-tool_started,4), "failed":failed(raw)})
            messages.append({"role": "tool", "tool_call_id": call_id, "content": compact(raw, name)})
        store.save_messages(request_id, messages)
        if waiting:
            # Approval is a structured state; no action-specific reply template.
            return store.finish(request_id, {"reply": str(response.get("content") or ""),
                                            "used_tools": used}, status="waiting_approval")
    raise lmstudio_client.LMStudioError("会話処理の上限に達しました。実行結果は保存されています。")


def run(request_id: str, *, messages=None, used_tools=None):
    from . import brain_priority
    if brain_priority.enabled():
        return brain_priority.run(request_id, _run, messages=messages, used_tools=used_tools)
    return _run(request_id, messages=messages, used_tools=used_tools)
