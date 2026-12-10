"""Claude Code usage cache reader (statusLine hook + once-daily OAuth fallback)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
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
OAUTH_MIN_INTERVAL_SECONDS = 24 * 3600
CACHE_MAX_AGE_SECONDS = 24 * 3600
FIVE_HOUR_FALLBACK_TTL_SECONDS = 5 * 3600
OAUTH_TIMEOUT_SECONDS = 5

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
    if num != num:  # NaN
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


def _window_remaining(window: object, now_ts: float, updated_ts: float, fallback_ttl: float | None) -> int | None:
    if not isinstance(window, dict):
        return None
    remaining = _clamp_percent(window.get("remaining_percent"))
    if remaining is None:
        remaining = _remaining_from_used(window.get("used_percentage"))
    if remaining is None:
        remaining = _remaining_from_used(window.get("utilization"))
    if remaining is None:
        return None
    resets_ts = _parse_timestamp(window.get("resets_at"))
    if resets_ts is not None:
        return remaining if now_ts < resets_ts else None
    if fallback_ttl is not None and now_ts - updated_ts >= fallback_ttl:
        return None
    return remaining


def read_cached_usage(now: float | None = None) -> dict | None:
    """Return valid measured usage from cache, or None when absent/expired."""
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    data = _load_json(cache_path())
    updated_ts = _parse_timestamp(data.get("updated_at"))
    if updated_ts is None or now_ts - updated_ts >= CACHE_MAX_AGE_SECONDS:
        return None
    five = _window_remaining(data.get("five_hour"), now_ts, updated_ts, FIVE_HOUR_FALLBACK_TTL_SECONDS)
    if five is None:
        return None
    weekly = _window_remaining(data.get("seven_day"), now_ts, updated_ts, CACHE_MAX_AGE_SECONDS)
    return {
        "source": str(data.get("source") or "cache"),
        "updated_at": updated_ts,
        "five_hour": five,
        "weekly": weekly,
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
    result = {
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
    return result


def _request_oauth_usage(token: str, *, raw: bool = False) -> dict | None:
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
            return body if raw and isinstance(body, dict) else _parse_oauth_payload(body)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def fresh_subscription_windows() -> dict | None:
    """Read current subscription windows without substituting estimated or cached values."""
    token = _read_oauth_token(datetime.now(timezone.utc).timestamp())
    return _request_oauth_usage(token, raw=True) if token else None


def _try_oauth_fallback(now_ts: float) -> dict | None:
    path = cache_path()
    with _file_lock:
        existing = _load_json(path)
        last_attempt = _parse_timestamp(existing.get("last_oauth_attempt_at"))
        if last_attempt is not None and now_ts - last_attempt < OAUTH_MIN_INTERVAL_SECONDS:
            return None
        token = _read_oauth_token(now_ts)
        if not token and _read_oauth_token(now_ts, allow_expired=True):
            if _refresh_oauth_token():
                token = _read_oauth_token(now_ts)
        if not token:
            return None
        attempt_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds")
        existing["last_oauth_attempt_at"] = attempt_iso
        _atomic_write_json(path, existing)

    parsed = _request_oauth_usage(token)
    if not parsed:
        return None

    updated_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds")
    payload = {
        "source": "oauth_api",
        "updated_at": updated_iso,
        "last_oauth_attempt_at": updated_iso,
        "five_hour": parsed["five_hour"],
        "seven_day": parsed["seven_day"],
    }
    with _file_lock:
        _atomic_write_json(path, payload)
    return {
        "source": "oauth_api",
        "updated_at": now_ts,
        "five_hour": parsed["five_hour"]["remaining_percent"],
        "weekly": parsed["seven_day"]["remaining_percent"] if parsed["seven_day"] else None,
    }


def get_measured_usage(now: float | None = None) -> dict | None:
    """Return measured Claude Code usage from statusLine cache or once-daily OAuth fallback."""
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    cached = read_cached_usage(now=now_ts)
    if cached is not None:
        return cached
    return _try_oauth_fallback(now_ts)
