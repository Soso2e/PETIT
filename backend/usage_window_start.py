"""Start eligible CLI subscription windows when an administrator opens PETIT."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time

from . import (
    antigravity_cli, antigravity_cli_brain, brain_priority, claude_code_brain,
    claude_usage, codex_brain, db, development_models, setup_store,
)

log = logging.getLogger(__name__)
PROMPT = "Say HI"
WINDOW_SECONDS = 5 * 3600
CHECK_INTERVAL = 60
_check_lock = threading.Lock()
_last_check = float("-inf")


def _amount(value, maximum):
    return type(value) in (int, float) and 0 <= value <= maximum


def _idle(reset, unused):
    if reset is None:
        return unused
    timestamp = claude_usage._parse_timestamp(reset)
    return timestamp is not None and 0 < timestamp <= time.time()


def _claim(window):
    now = time.time()
    with db.get_connection() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS usage_window_starts "
            "(window TEXT PRIMARY KEY, attempted_at REAL NOT NULL)"
        )
        cursor = connection.execute(
            "INSERT INTO usage_window_starts VALUES (?, ?) "
            "ON CONFLICT(window) DO UPDATE SET attempted_at=excluded.attempted_at "
            "WHERE usage_window_starts.attempted_at<=?",
            (window, now, now - WINDOW_SECONDS),
        )
        claimed = cursor.rowcount == 1
        connection.commit()
    return claimed


def _permitted(provider, data):
    return data.get("brain_enabled") and brain_priority.permitted(provider, data)


def _send(provider, window, send):
    if not _permitted(provider, setup_store.load()) or not _claim(window):
        return
    log.info("Starting CLI usage window %s", window)
    try:
        send()
    except Exception:
        # A timeout can happen after the provider accepted the turn. Keep the claim.
        log.warning("CLI usage window start could not be confirmed for %s", window)
        return
    finally:
        development_models.invalidate()
    log.info("CLI usage window prompt completed for %s", window)


def _cli_json(argv, cwd, env, *, prompt=None):
    result = subprocess.run(
        argv, cwd=cwd, env=env, input=prompt, stdin=subprocess.DEVNULL if prompt is None else None,
        capture_output=True, encoding="utf-8", errors="replace", timeout=45,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode:
        raise ValueError("CLI did not complete")
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError("Invalid CLI response")
    return data


def _antigravity_candidates(data):
    if data.get("status") != "SUCCESS" or data.get("command", {}).get("name") != "usage":
        return
    _, gemini_model, _ = development_models.default_for_provider("antigravity_cli", "low")
    models = {"gemini": gemini_model, "3p": "claude-sonnet-5-5-low"}
    for group in data["command"]["data"]["groups"]:
        buckets = {item["id"]: item for item in group["buckets"]}
        for key, model in models.items():
            five = buckets.get(key + "-5h", {})
            weekly = buckets.get(key + "-weekly", {}).get("remaining_fraction")
            remaining = five.get("remaining_fraction")
            if (_amount(weekly, 1) and weekly > 0 and _amount(remaining, 1)
                    and _idle(five.get("reset_time"), remaining == 1)):
                yield key, model


def _antigravity(workspace):
    binary = antigravity_cli.executable()
    env = antigravity_cli_brain.environment()
    snapshot = _cli_json([binary, "usage", "--json"], workspace, env)
    candidates = list(_antigravity_candidates(snapshot))
    if not candidates:
        return
    antigravity_cli_brain.prepare(Path(workspace))
    for key, model in candidates:
        def send():
            response = _cli_json(
                [binary, "-p", PROMPT, "--agent", antigravity_cli_brain.AGENT,
                 "--model", model, "--mode=plan", "--sandbox", "--disable-slash-commands",
                 "--settings", '{"useG1Credits":false,"permissions":{"deny":["command(*)"]}}',
                 "--output-format", "json", "--json-schema", json.dumps(antigravity_cli_brain.REPLY_SCHEMA)],
                workspace, env,
            )
            if response.get("status") != "SUCCESS":
                raise ValueError("Antigravity turn did not complete")

        _send("antigravity_cli", "antigravity:" + key, send)


def _codex_idle(account, result):
    if account.get("type") != "chatgpt" or account.get("planType") not in {"plus", "business"}:
        return False
    limits = result.get("rateLimits") or {}
    primary = limits.get("primary") or {}
    weekly = limits.get("secondary") or {}
    used = primary.get("usedPercent")
    weekly_used = weekly.get("usedPercent")
    credits = limits.get("credits") or {}
    return (limits.get("limitId") == "codex" and result.get("ordinaryUsageAllowed") is True
            and credits.get("hasCredits") is False and credits.get("unlimited") is False
            and primary.get("windowDurationMins") == 300 and "resetsAt" in primary
            and weekly.get("windowDurationMins") == 10080 and _amount(weekly_used, 100) and weekly_used < 100
            and _amount(used, 100) and _idle(primary["resetsAt"], used == 0))


def _codex_turn(client, workspace, model):
    thread = client.request(
        "thread/start",
        {"cwd": workspace, "model": model, "ephemeral": True, "approvalPolicy": "never",
         "permissions": codex_brain.PERMISSIONS, "dynamicTools": []},
    )["thread"]["id"]
    turn = client.request(
        "turn/start",
        {"threadId": thread, "input": [{"type": "text", "text": PROMPT}],
         "effort": "low", "permissions": codex_brain.PERMISSIONS},
    )["turn"]["id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            event = client.pending.pop(0) if client.pending else client.events.get(timeout=0.2)
        except queue.Empty:
            continue
        if event.get("_closed"):
            break
        if "id" in event and "method" in event:
            client.send({"id": event["id"], "error": {"code": -32601, "message": "No tools allowed"}})
        if event.get("method") == "turn/completed":
            completed = event.get("params", {}).get("turn", {})
            if completed.get("id") == turn and completed.get("status") == "completed":
                return
            if completed.get("id") == turn:
                break
    raise ValueError("Codex turn did not complete")


def _codex(workspace):
    client = codex_brain.RPC(workspace=workspace)
    try:
        account = client.request("account/read", {"refreshToken": False}, timeout=8).get("account") or {}
        result = client.request("account/rateLimits/read", timeout=8)
        if not _codex_idle(account, result):
            return
        catalog = client.request("model/list", {"limit": 100}, timeout=8).get("data", [])
        available = {item.get("model") or item.get("id") for item in catalog}
        for model in ("gpt-6-luna", *development_models.CODEX_SOL_MODELS):
            if model in available:
                _send("codex", "codex", lambda: _codex_turn(client, workspace, model))
                return
    finally:
        client.close()


def _claude_idle(windows):
    if not windows or not {"five_hour", "seven_day", "extra_usage"} <= windows.keys():
        return False
    extra = windows["extra_usage"]
    if extra is not None and extra.get("is_enabled") is not False:
        return False
    weekly = windows["seven_day"]
    if weekly is not None:
        used = weekly.get("utilization")
        if not _amount(used, 100) or used >= 100:
            return False
    five = windows["five_hour"]
    return five is None or (
        "resets_at" in five and _amount(five.get("utilization"), 100)
        and _idle(five["resets_at"], five["utilization"] == 0)
    )


def _claude(workspace):
    auth = claude_code_brain.auth_status()
    if (auth.get("authentication") != "logged_in" or not auth.get("subscription")
            or auth.get("subscription_type") not in {"pro", "max"}):
        return
    if not _claude_idle(claude_usage.fresh_subscription_windows()):
        return

    def send():
        result = _cli_json(
            [claude_code_brain.executable(), "-p", "--output-format", "json", "--tools", "",
             "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
             "--no-session-persistence", "--settings", '{"disableAllHooks":true}',
             "--model", "haiku"],
            workspace, claude_code_brain.environment(), prompt=PROMPT,
        )
        if result.get("subtype") != "success" or result.get("is_error") is not False:
            raise ValueError("Claude Code turn did not complete")

    _send("claude_code", "claude_code", send)


PROVIDERS = {"antigravity_cli": _antigravity, "codex": _codex, "claude_code": _claude}


def _check_provider(provider):
    try:
        with tempfile.TemporaryDirectory(prefix="petit-usage-start-", ignore_cleanup_errors=True) as workspace:
            PROVIDERS[provider](workspace)
    except Exception:
        log.warning("Could not read CLI usage window for %s", provider)


def run():
    global _last_check
    if not _check_lock.acquire(blocking=False):
        return
    try:
        now = time.monotonic()
        if now - _last_check < CHECK_INTERVAL:
            return
        _last_check = now
        data = setup_store.load()
        providers = [provider for provider in PROVIDERS if _permitted(provider, data)
                     and brain_priority.target(provider, data).get("configured")]
        if providers:
            with ThreadPoolExecutor(max_workers=len(providers)) as pool:
                list(pool.map(_check_provider, providers))
    finally:
        _check_lock.release()
