"""Claude Code subscription quota reader (statusLine hook + OAuth API fallback)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request

from . import config

OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
OAUTH_BETA_HEADER = "oauth-2025-04-20"
OAUTH_USER_AGENT = "claude-code/2.1.0"
CACHE_FRESH_SECONDS = 5 * 60
CACHE_MAX_AGE_SECONDS = 15 * 60
FIVE_HOUR_FALLBACK_TTL_SECONDS = 5 * 3600
OAUTH_MIN_INTERVAL_SECONDS = 5 * 60
OAUTH_BACKOFF_SCHEDULE = (5 * 60, 15 * 60, 30 * 60, 60 * 60)
OAUTH_TIMEOUT_SECONDS = 5

MODEL_LIMIT_KEYS = {
    "seven_day_opus": "opus",
    "seven_day_sonnet": "sonnet",
    "seven_day_cowork": "cowork",
    "seven_day_oauth_apps": "oauth_apps",
}

_file_lock = threading.Lock()


def cache_path() -> Path:
    override = os.getenv("PETIT_CLAUDE_USAGE_CACHE_PATH", "").strip()
    return Path(override) if override else Path(config.STORAGE_DIR) / "claude_usage_cache.json"


def credentials_path() -> Path:
    config_dir = os.getenv("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(config_dir) if config_dir else Path.home() / ".claude"
    return base / ".credentials.json"


def _parse_timestamp(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if not math.isfinite(ts):
            return None
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return _parse_timestamp(float(text))
        except ValueError:
            pass
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _clamp_percent(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not 0 <= num <= 100:
        return None
    return max(0, min(100, round(num)))


def _remaining_from_used(used_value) -> int | None:
    used = _clamp_percent(used_value)
    return None if used is None else max(0, min(100, 100 - used))


def _load_json(path: Path) -> dict:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _window_remaining(
    window: object,
    now_ts: float,
    updated_ts: float | None = None,
    fallback_ttl: float | None = None,
    *,
    ignore_expiry: bool = False,
) -> int | None:
    if not isinstance(window, dict):
        return None
    remaining = _clamp_percent(window.get("remaining_percent"))
    if remaining is None:
        remaining = _remaining_from_used(window.get("used_percentage"))
    if remaining is None:
        remaining = _remaining_from_used(window.get("utilization"))
    if remaining is None:
        return None
    if ignore_expiry:
        return remaining
    resets_ts = _parse_timestamp(window.get("resets_at"))
    if resets_ts is not None:
        return remaining if now_ts < resets_ts else None
    if fallback_ttl is not None and updated_ts is not None and now_ts - updated_ts >= fallback_ttl:
        return None
    return remaining


def _extract_model_limits(data: dict, now_ts: float, *, ignore_expiry: bool = False) -> dict:
    raw_limits = data.get("model_limits")
    if not isinstance(raw_limits, dict):
        return {}
    limits = {}
    for model_name, window in raw_limits.items():
        if not isinstance(model_name, str) or not isinstance(window, dict):
            continue
        rem = _window_remaining(window, now_ts, ignore_expiry=ignore_expiry)
        if rem is None:
            continue
        limits[model_name] = {
            "remaining_percent": rem,
            "used_percent": max(0, min(100, 100 - rem)),
            "resets_at": _parse_timestamp(window.get("resets_at")),
        }
    return limits


def _build_snapshot(data: dict, now_ts: float, *, ignore_expiry: bool = False) -> dict | None:
    updated_ts = _parse_timestamp(data.get("updated_at"))
    if updated_ts is None:
        return None
    five_raw = data.get("five_hour")
    seven_raw = data.get("seven_day")
    five = _window_remaining(
        five_raw, now_ts, updated_ts, FIVE_HOUR_FALLBACK_TTL_SECONDS, ignore_expiry=ignore_expiry
    )
    if five is None:
        return None
    weekly = _window_remaining(
        seven_raw, now_ts, updated_ts, CACHE_MAX_AGE_SECONDS, ignore_expiry=ignore_expiry
    )
    snapshot = {
        "source": str(data.get("source") or "cache"),
        "updated_at": updated_ts,
        "five_hour": five,
        "weekly": weekly,
        "stale": now_ts - updated_ts >= CACHE_FRESH_SECONDS,
        "five_hour_resets_at": _parse_timestamp((five_raw or {}).get("resets_at")) if isinstance(five_raw, dict) else None,
        "weekly_resets_at": _parse_timestamp((seven_raw or {}).get("resets_at")) if (weekly is not None and isinstance(seven_raw, dict)) else None,
    }
    model_limits = _extract_model_limits(data, now_ts, ignore_expiry=ignore_expiry)
    if model_limits:
        snapshot["model_limits"] = model_limits
    return snapshot


def read_cached_usage(now: float | None = None) -> dict | None:
    """Return valid measured usage from cache, or None when absent/expired."""
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    data = _load_json(cache_path())
    updated_ts = _parse_timestamp(data.get("updated_at"))
    if updated_ts is None or not 0 <= now_ts - updated_ts < CACHE_MAX_AGE_SECONDS:
        return None
    return _build_snapshot(data, now_ts)


def get_cache_diagnostics(now: float | None = None) -> dict:
    """Inspect cache state without triggering network calls (fresh/stale/expired/error/unfetched)."""
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    data = _load_json(cache_path())
    valid = read_cached_usage(now=now_ts)
    last_snapshot = valid or _build_snapshot(data, now_ts, ignore_expiry=True)
    oauth_failed = bool(data.get("oauth_failed"))
    oauth_error = data.get("oauth_error") if oauth_failed else None
    last_attempt_at = _parse_timestamp(data.get("last_oauth_attempt_at"))
    backoff_until = _parse_timestamp(data.get("oauth_backoff_until"))

    if valid is not None:
        state = "stale" if valid.get("stale") else "fresh"
    elif oauth_failed:
        state = "error"
    elif last_snapshot is not None:
        state = "expired"
    else:
        state = "unfetched"

    return {
        "state": state,
        "last_snapshot": last_snapshot,
        "error": oauth_error,
        "last_attempt_at": last_attempt_at,
        "backoff_until": backoff_until,
    }


def _read_oauth_token(now_ts: float, *, allow_expired: bool = False) -> str | None:
    creds = _load_json(credentials_path())
    oauth = creds.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        return None
    expires_ts = _parse_timestamp(oauth.get("expiresAt"))
    if not allow_expired and expires_ts is not None and now_ts >= expires_ts:
        return None
    return token.strip()


def _refresh_oauth_token() -> bool:
    """Invoke `claude auth status` once so Claude Code refreshes an expired OAuth token."""
    from . import claude_code_brain

    if not claude_code_brain.executable():
        return False
    try:
        proc = subprocess.run(
            claude_code_brain._auth_command("auth", "status"),
            cwd=tempfile.gettempdir(),
            env=claude_code_brain.environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_oauth_payload(payload: dict) -> dict | None:
    if not isinstance(payload, dict):
        return None
    five_raw = payload.get("five_hour")
    seven_raw = payload.get("seven_day")
    five_rem = _remaining_from_used(five_raw.get("utilization")) if isinstance(five_raw, dict) else None
    if five_rem is None:
        return None
    seven_rem = _remaining_from_used(seven_raw.get("utilization")) if isinstance(seven_raw, dict) else None
    result: dict = {
        "five_hour": {
            "remaining_percent": five_rem,
            "resets_at": _parse_timestamp(five_raw.get("resets_at")) if isinstance(five_raw, dict) else None,
        },
        "seven_day": None,
    }
    if seven_rem is not None:
        result["seven_day"] = {
            "remaining_percent": seven_rem,
            "resets_at": _parse_timestamp(seven_raw.get("resets_at")) if isinstance(seven_raw, dict) else None,
        }
    model_limits = {}
    for raw_key, model_name in MODEL_LIMIT_KEYS.items():
        raw_win = payload.get(raw_key)
        if not isinstance(raw_win, dict):
            continue
        rem = _remaining_from_used(raw_win.get("utilization"))
        if rem is None:
            continue
        model_limits[model_name] = {
            "remaining_percent": rem,
            "resets_at": _parse_timestamp(raw_win.get("resets_at")),
        }
    if model_limits:
        result["model_limits"] = model_limits
    return result


def _fetch_oauth_usage(token: str) -> tuple[dict | None, str | None, float | None]:
    req = urllib.request.Request(
        OAUTH_USAGE_URL,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": OAUTH_BETA_HEADER,
            "User-Agent": OAUTH_USER_AGENT,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=OAUTH_TIMEOUT_SECONDS) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return None, f"http_{status}", None
            body = json.loads(resp.read().decode("utf-8"))
            parsed = _parse_oauth_payload(body)
            if not parsed:
                return None, "invalid_response", None
            return parsed, None, None
    except urllib.error.HTTPError as exc:
        retry_after = None
        if exc.headers:
            raw_ra = exc.headers.get("Retry-After")
            try:
                if raw_ra is not None:
                    retry_after = max(0.0, float(raw_ra))
            except (TypeError, ValueError):
                retry_after = None
        if exc.code == 401:
            return None, "auth_expired", None
        if exc.code == 429:
            return None, "rate_limited", retry_after
        if 500 <= exc.code < 600:
            return None, "server_error", retry_after
        return None, f"http_{exc.code}", retry_after
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, "network_error", None
    except ValueError:
        return None, "invalid_response", None


def _request_oauth_usage(token: str, *, raw: bool = False) -> dict | None:
    if raw:
        req = urllib.request.Request(
            OAUTH_USAGE_URL,
            method="GET",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": OAUTH_BETA_HEADER,
                "User-Agent": OAUTH_USER_AGENT,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=OAUTH_TIMEOUT_SECONDS) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                body = json.loads(resp.read().decode("utf-8"))
                return body if isinstance(body, dict) else None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
    parsed, _, _ = _fetch_oauth_usage(token)
    return parsed


def fresh_subscription_windows() -> dict | None:
    """Read current subscription windows without substituting estimated or cached values."""
    token = _read_oauth_token(datetime.now(timezone.utc).timestamp())
    return _request_oauth_usage(token, raw=True) if token else None


def _compute_backoff_seconds(failures: int, retry_after: float | None) -> float:
    idx = min(max(0, failures - 1), len(OAUTH_BACKOFF_SCHEDULE) - 1)
    delay = float(OAUTH_BACKOFF_SCHEDULE[idx])
    if retry_after is not None and math.isfinite(retry_after):
        delay = max(delay, min(float(retry_after), float(OAUTH_BACKOFF_SCHEDULE[-1])))
    return delay


def _try_oauth_fallback(now_ts: float) -> dict | None:
    path = cache_path()
    with _file_lock:
        existing = _load_json(path)
        last_attempt = _parse_timestamp(existing.get("last_oauth_attempt_at"))
        backoff_until = _parse_timestamp(existing.get("oauth_backoff_until"))
        waiting = (backoff_until is not None and now_ts < backoff_until) or (
            last_attempt is not None and now_ts - last_attempt < OAUTH_MIN_INTERVAL_SECONDS
        )
        if waiting and existing.get("oauth_error") != "no_token":
            return None
        token = _read_oauth_token(now_ts)
        if waiting and not token:
            return None
        if token and existing.get("oauth_error") == "no_token":
            # A local credential failure ends as soon as login is restored.
            # Reserve this attempt under the lock before making the network request.
            existing.pop("oauth_error", None)
            existing.pop("oauth_backoff_until", None)
            existing["oauth_failed"] = False
            existing["oauth_consecutive_failures"] = 0
        if not token and _read_oauth_token(now_ts, allow_expired=True):
            if _refresh_oauth_token():
                token = _read_oauth_token(now_ts)

        attempt_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds")
        existing["last_oauth_attempt_at"] = attempt_iso
        if not token:
            failures = int(existing.get("oauth_consecutive_failures") or 0) + 1
            delay = _compute_backoff_seconds(failures, None)
            existing["oauth_failed"] = True
            existing["oauth_error"] = "no_token"
            existing["oauth_consecutive_failures"] = failures
            existing["oauth_backoff_until"] = datetime.fromtimestamp(
                now_ts + delay, tz=timezone.utc
            ).isoformat(timespec="seconds")
            _atomic_write_json(path, existing)
            return None
        _atomic_write_json(path, existing)

    parsed, err_code, retry_after = _fetch_oauth_usage(token)
    if err_code == "auth_expired" and _refresh_oauth_token():
        refreshed_token = _read_oauth_token(now_ts)
        if refreshed_token:
            parsed, err_code, retry_after = _fetch_oauth_usage(refreshed_token)

    with _file_lock:
        current = _load_json(path)
        current["last_oauth_attempt_at"] = attempt_iso
        if not parsed:
            failures = int(current.get("oauth_consecutive_failures") or 0) + 1
            delay = _compute_backoff_seconds(failures, retry_after)
            current["oauth_failed"] = True
            current["oauth_error"] = err_code or "unknown_error"
            current["oauth_consecutive_failures"] = failures
            current["oauth_backoff_until"] = datetime.fromtimestamp(
                now_ts + delay, tz=timezone.utc
            ).isoformat(timespec="seconds")
            _atomic_write_json(path, current)
            return None

        updated_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds")
        record: dict = {
            "source": "oauth_api",
            "updated_at": updated_iso,
            "last_oauth_attempt_at": attempt_iso,
            "oauth_failed": False,
            "oauth_consecutive_failures": 0,
            "five_hour": parsed["five_hour"],
            "seven_day": parsed["seven_day"],
        }
        if parsed.get("model_limits"):
            record["model_limits"] = parsed["model_limits"]
        _atomic_write_json(path, record)
    return _build_snapshot(record, now_ts)


def get_measured_usage(now: float | None = None) -> dict | None:
    """Return valid measured usage from statusLine cache or OAuth API fallback."""
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    cached = read_cached_usage(now=now_ts)
    if cached is not None and not cached.get("stale"):
        return cached
    oauth_measured = _try_oauth_fallback(now_ts)
    if oauth_measured is not None:
        return oauth_measured
    return cached
