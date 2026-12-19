"""Development model selection, using account probes without sending prompts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import re
import subprocess
import tempfile
import threading
import time

from . import antigravity_cli, antigravity_cli_brain, brain_priority, claude_code_brain, claude_usage, codex_brain, db, deepseek_usage, setup_store

MODELS = {
    "claude_sonnet": ("claude_code", "sonnet", "Claude Sonnet 5.5"),
    "claude_opus": ("claude_code", "opus", "Claude Opus 5.5"),
    "codex_sol": ("codex", "gpt-6.2-sol", "Codex Sol 6.2"),
    "antigravity_helium": ("antigravity_cli", "gemini-helium", "Antigravity Helium"),
    "antigravity_neon": ("antigravity_cli", "gemini-4-neon", "Antigravity Neon"),
}
CODEX_SOL_MODELS = {"gpt-6.2-sol": "Codex Sol 6.2", "gpt-6.1-sol": "Codex Sol 6.1"}
EFFORTS = ("low", "medium", "high")
AUTO_MIN_FIVE_HOUR = 10
ANTIGRAVITY_WEEKLY_BONUS = 20
_AUTO_TIEBREAK_ORDER = ("antigravity_helium", "codex_sol", "claude_sonnet", "antigravity_neon", "claude_opus")
# Probing three CLIs takes seconds. A recent result is served as is; an older one is still served
# at once while a single background probe replaces it, so creating a job does not wait for the CLIs.
FRESH_SECONDS = 60
STALE_SECONDS = 3600
_lock = threading.Lock()
_probing = threading.Lock()
_cache = None  # (eligible providers, time.monotonic() of the probe, result)
_generation = 0
_refreshing = False


def invalidate():
    global _cache, _generation
    with _lock:
        _cache = None
        _generation += 1


def parse_agy(raw):
    windows = {}
    for line in raw.splitlines():
        fields = line.strip().split("\t")
        if len(fields) != 4 or not re.fullmatch(r"\d{1,3}%", fields[2]):
            continue
        remaining = int(fields[2][:-1])
        if remaining <= 100:
            windows[fields[0], fields[1]] = remaining
    five = windows.get(("Gemini Models", "Five Hour Limit Remaining"))
    weekly = windows.get(("Gemini Models", "Weekly Limit Remaining"))
    return {
        "antigravity_helium": (five, weekly),
        "antigravity_neon": (five, weekly),
    }


def _agy():
    with tempfile.TemporaryDirectory(prefix="petit-agy-usage-") as cwd:
        proc = subprocess.run([antigravity_cli.executable(), "-p", "/usage"], cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                              env=antigravity_cli_brain.environment(),
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    return {} if proc.returncode else {key: (any(x is not None for x in limits), *limits)
                                       for key, limits in parse_agy(proc.stdout).items()}


def _codex():
    with tempfile.TemporaryDirectory(prefix="petit-codex-usage-") as cwd:
        client = codex_brain.RPC(workspace=cwd)
        try:
            account = client.request("account/read", {"refreshToken": False}, timeout=8).get("account") or {}
            if account.get("type") != "chatgpt":
                return {}
            result = client.request("account/rateLimits/read", timeout=8)
            catalog = client.request("model/list", {"limit": 100}, timeout=8)
            available = {item.get("model") or item.get("id") for item in catalog.get("data", [])}
            model = next((model for model in CODEX_SOL_MODELS if model in available), None)
        finally:
            client.close()
    limits = result.get("rateLimits") or {}

    def remaining(key):
        used = (limits.get(key) or {}).get("usedPercent")
        return 100 - used if type(used) in (float, int) and 0 <= used <= 100 else None

    return {"codex_sol": (True, 0 if result.get("ordinaryUsageAllowed") is False else remaining("primary"),
                          remaining("secondary"), model)}


def _claude_usage_limit_since(since_ts: float) -> bool:
    since = datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat(timespec="seconds")
    with db.get_connection() as connection:
        row = connection.execute(
            "SELECT 1 FROM coding_job_events e JOIN coding_jobs j ON j.id=e.job_id "
            "WHERE j.provider='claude_code' AND e.created_at>=? AND e.kind='usage_limit' LIMIT 1",
            (since,),
        ).fetchone()
    return row is not None


def _claude_model_entry(measured: dict, limited: bool, model_key: str) -> dict:
    base_weekly = measured.get("weekly")
    model_limits = measured.get("model_limits") or {}
    model_limit = model_limits.get(model_key) if isinstance(model_limits, dict) else None
    weekly = base_weekly
    if isinstance(model_limit, dict) and model_limit.get("remaining_percent") is not None:
        model_rem = model_limit["remaining_percent"]
        weekly = model_rem if base_weekly is None else min(base_weekly, model_rem)
    snapshot = {
        **measured,
        "state": "stale" if measured.get("stale") else "fresh",
        "limited": limited,
    }
    return {
        "authenticated": True,
        "five_hour": 0 if limited else measured["five_hour"],
        "weekly": weekly,
        "estimated": False,
        "quota_snapshot": snapshot,
    }


def _claude():
    auth = claude_code_brain.auth_status()
    if auth["authentication"] != "logged_in" or not auth.get("subscription"):
        return {}
    measured = claude_usage.get_measured_usage()
    if measured is not None:
        limited = _claude_usage_limit_since(measured["updated_at"])
        return {
            "claude_opus": _claude_model_entry(measured, limited, "opus"),
            "claude_sonnet": _claude_model_entry(measured, limited, "sonnet"),
        }

    # Fallback when neither statusLine cache nor OAuth usage is available:
    # PETIT can count its own requests only. The budgets below are routing weights,
    # independent of the Anthropic plan and of usage outside this installation.
    diag = claude_usage.get_cache_diagnostics()

    def remaining(hours, budget):
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with db.get_connection() as connection:
            counts = dict(connection.execute(
                "SELECT e.kind, COUNT(*) FROM coding_job_events e JOIN coding_jobs j ON j.id=e.job_id "
                "WHERE j.provider='claude_code' AND e.created_at>=? AND e.kind IN ('model_request','usage_limit') GROUP BY e.kind",
                (since,)).fetchall())
        return max(0, 100 - counts.get("model_request", 0) * 100 // budget), bool(counts.get("usage_limit"))

    five, limited = remaining(5, 40)
    weekly, _ = remaining(168, 200)
    entry = {
        "authenticated": True,
        "five_hour": 0 if limited else five,
        "weekly": weekly,
        "estimated": True,
        "quota_snapshot": {
            "state": diag.get("state") or "unfetched",
            "error": diag.get("error"),
            "last_attempt_at": diag.get("last_attempt_at"),
            "backoff_until": diag.get("backoff_until"),
            "last_snapshot": diag.get("last_snapshot"),
            "limited": limited,
        },
    }
    return {"claude_opus": entry, "claude_sonnet": dict(entry)}


PROBES = {"antigravity_cli": _agy, "codex": _codex, "claude_code": _claude}


def _probe(provider):
    try:
        return PROBES[provider]()
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, codex_brain.lmstudio_client.LMStudioError):
        return {}


def _collect(eligible):
    accounts = {}
    if eligible:
        with ThreadPoolExecutor(max_workers=len(eligible)) as pool:
            for result in pool.map(_probe, eligible):
                accounts.update(result)
    result = {}
    for key, (provider, _, label) in MODELS.items():
        entry = accounts.get(key, (None, None, None))
        if isinstance(entry, dict):
            authenticated = entry.get("authenticated")
            five = entry.get("five_hour")
            weekly = entry.get("weekly")
            estimated = bool(entry.get("estimated", False))
            resolved = [entry["model"]] if "model" in entry else []
        else:
            authenticated, five, weekly, *resolved = entry
            estimated = provider == "claude_code"
        result[key] = {"provider": provider, "label": label, "authenticated": authenticated,
                       "five_hour": five, "weekly": weekly, "estimated": estimated,
                       "available": provider in eligible and authenticated is True and five != 0 and weekly != 0}
        if isinstance(entry, dict) and "quota_snapshot" in entry:
            result[key]["quota_snapshot"] = entry["quota_snapshot"]
        if resolved:
            model = resolved[0]
            result[key].update(model=model, label=CODEX_SOL_MODELS.get(model, "Codex Sol"))
            result[key]["available"] &= model is not None
    return result


def _cached(eligible, limit):
    """The cached result for these providers if it is younger than ``limit`` seconds. Call with _lock held."""
    if _cache and _cache[0] == eligible and time.monotonic() - _cache[1] < limit:
        snapshot = (_cache[2].get("claude_sonnet") or {}).get("quota_snapshot")
        if snapshot and snapshot.get("updated_at"):
            now = time.time()
            expires = snapshot["updated_at"] + claude_usage.CACHE_MAX_AGE_SECONDS
            if any(now >= deadline for deadline in (
                expires, snapshot.get("five_hour_resets_at") or expires, snapshot.get("weekly_resets_at") or expires,
            )):
                return None
        return _cache[2]
    return None


def _probe_and_store(eligible, generation):
    global _cache
    result = _collect(eligible)
    with _lock:
        # An invalidation during the probe (settings change, usage limit) wins over this result.
        if generation == _generation:
            _cache = (eligible, time.monotonic(), result)
    return result


def _refresh(eligible, generation):
    global _refreshing
    try:
        with _probing:
            _probe_and_store(eligible, generation)
    except Exception:  # noqa: BLE001 - the stale value stays until the next request probes again
        pass
    finally:
        with _lock:
            _refreshing = False


def usage(*, allow_stale=True):
    global _refreshing
    data = setup_store.load()
    eligible = tuple(p for p in PROBES if brain_priority.permitted(p, data) and brain_priority.target(p, data)["configured"])
    with _lock:
        fresh = _cached(eligible, FRESH_SECONDS)
        if fresh is not None:
            return fresh
        stale = _cached(eligible, STALE_SECONDS) if allow_stale else None
        if stale is not None:
            if not _refreshing:
                _refreshing = True
                threading.Thread(target=_refresh, args=(eligible, _generation), daemon=True,
                                 name="petit-development-usage").start()
            return stale
        generation = _generation
    with _probing:
        with _lock:
            # Another caller may have finished the same probe while this one waited.
            fresh = _cached(eligible, FRESH_SECONDS)
            if fresh is not None:
                return fresh
        return _probe_and_store(eligible, generation)


def infer_model_key(provider, model="", *, strict=False):
    """Infer a MODELS key from stored provider/model when selection_json lacks model_key."""
    model = str(model or "")
    for key, (item_provider, base_model, _) in MODELS.items():
        if item_provider != provider:
            continue
        if model == base_model or model.startswith(base_model + "-"):
            return key
    # Recognize old job records without rewriting their stored model.
    if provider == "antigravity_cli" and (model == "gemini-4-hydrogen" or model.startswith("gemini-4-hydrogen-")):
        return "antigravity_helium"
    if strict:
        return None
    for key, (item_provider, _, _) in MODELS.items():
        if item_provider == provider:
            return key
    return None


def default_for_provider(provider: str, effort: str = "medium"):
    """Return (model_key, model, selection) for a provider without probing CLI quotas."""
    if effort not in EFFORTS:
        raise ValueError("開発モデル・Effortを選択してください。")
    key = DEFAULT_PROVIDER_MODEL_KEYS.get(provider)
    if not key or key not in MODELS:
        raise ValueError("開発用CLIを選択してください。")
    resolved_provider, model, label = MODELS[key]
    resolved_model = f"{model}-{effort}" if resolved_provider == "antigravity_cli" else model
    return key, resolved_model, {"model_key": key, "label": label, "effort": effort}


def select(key, effort, lightweight=False, *, preferred_model_key=None):
    # Older clients can still submit the previous model key.
    if key == "antigravity_hydrogen":
        key = "antigravity_helium"
    if effort not in EFFORTS or key not in {"auto", *MODELS}:
        raise ValueError("開発モデル・Effortを選択してください。")
    quotas = usage()
    try:
        return _choose(key, effort, lightweight, quotas, preferred_model_key=preferred_model_key)
    except ValueError:
        with _lock:
            served_stale = bool(_cache and _cache[2] is quotas and time.monotonic() - _cache[1] >= FRESH_SECONDS)
        if not served_stale:
            raise
        # An older result must not turn a request down: a quota window may have reset since. Ask the CLIs now.
        return _choose(key, effort, lightweight, usage(allow_stale=False), preferred_model_key=preferred_model_key)


def _auto_score(model_key, item):
    weekly = item.get("weekly")
    five = item.get("five_hour")
    provider = MODELS[model_key][0]
    effective_weekly = -1 if weekly is None else weekly + (ANTIGRAVITY_WEEKLY_BONUS if provider == "antigravity_cli" else 0)
    effective_five = -1 if five is None else five
    rank = _AUTO_TIEBREAK_ORDER.index(model_key) if model_key in _AUTO_TIEBREAK_ORDER else len(_AUTO_TIEBREAK_ORDER)
    return (effective_weekly, effective_five, -rank)


def _choose(key, effort, lightweight, quotas, preferred_model_key=None):
    if key == "auto":
        if preferred_model_key in MODELS and (quotas.get(preferred_model_key) or {}).get("available"):
            key = preferred_model_key
        else:
            candidates = [k for k in MODELS if (quotas.get(k) or {}).get("available")]
            if not candidates:
                raise ValueError("利用可能な開発CLIがありません。設定の認証と利用枠を確認してください。")
            healthy = [
                k for k in candidates
                if isinstance(quotas[k].get("five_hour"), (int, float)) and quotas[k]["five_hour"] >= AUTO_MIN_FIVE_HOUR
            ]
            pool = healthy or candidates
            key = max(pool, key=lambda k: _auto_score(k, quotas[k]))
    if not quotas[key]["available"]:
        raise ValueError("選択したCLIの接続・認証または利用枠を確認してください。")
    provider, model, label = MODELS[key]
    model = quotas[key].get("model", model)
    label = quotas[key].get("label", label)
    return provider, model + "-" + effort if provider == "antigravity_cli" else model, {
        "model_key": key, "label": label, "effort": effort, "quota": quotas[key]}


_PROVIDER_SUMMARY_ORDER = (
    ("antigravity_cli", "Antigravity CLI", "antigravity_helium"),
    ("codex", "Codex CLI", "codex_sol"),
    ("claude_code", "Claude Code", "claude_sonnet"),
)
DEFAULT_PROVIDER_MODEL_KEYS = {provider: model_key for provider, _, model_key in _PROVIDER_SUMMARY_ORDER}


def provider_usage(quotas=None):
    """Return compact per-provider quota/cost summaries for the 4 Develop providers."""
    data = setup_store.load()
    resolved = usage() if quotas is None else quotas
    providers = []
    for key, label, model_key in _PROVIDER_SUMMARY_ORDER:
        item = resolved.get(model_key) or {}
        configured = bool(brain_priority.target(key, data).get("configured"))
        permitted = bool(brain_priority.permitted(key, data))
        providers.append({
            "key": key,
            "label": label,
            "configured": configured,
            "permitted": permitted,
            "authenticated": item.get("authenticated"),
            "available": bool(item.get("available")),
            "five_hour": item.get("five_hour"),
            "weekly": item.get("weekly"),
            "estimated": bool(item.get("estimated")),
        })
        if item.get("quota_snapshot"):
            providers[-1]["quota_snapshot"] = item["quota_snapshot"]

    ds_configured = bool(brain_priority.target("deepseek", data).get("configured"))
    ds_permitted = bool(brain_priority.permitted("deepseek", data))
    ds_summary = deepseek_usage.today_summary()
    providers.append({
        "key": "deepseek",
        "label": "DeepSeek",
        "configured": ds_configured,
        "permitted": ds_permitted,
        "available": ds_configured and ds_permitted,
        "today_cost_usd": ds_summary["cost_usd"],
        "today_requests": ds_summary["requests"],
    })
    return providers
