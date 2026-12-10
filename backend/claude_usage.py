"""Read Claude Code subscription quota snapshots delivered by statusLine."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path

from . import config

CACHE_FRESH_SECONDS = 5 * 60
CACHE_MAX_AGE_SECONDS = 15 * 60



def cache_path() -> Path:
    override = os.getenv("PETIT_CLAUDE_USAGE_CACHE_PATH", "").strip()
    return Path(override) if override else Path(config.STORAGE_DIR) / "claude_usage_cache.json"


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


def _window_remaining(window: object, now_ts: float) -> int | None:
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
    return remaining


def get_measured_usage(now: float | None = None) -> dict | None:
    """Return valid measured usage from cache, or None when absent/expired."""
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    data = _load_json(cache_path())
    if data.get("source") != "statusline":
        return None
    updated_ts = _parse_timestamp(data.get("updated_at"))
    if updated_ts is None or not 0 <= now_ts - updated_ts < CACHE_MAX_AGE_SECONDS:
        return None
    five = _window_remaining(data.get("five_hour"), now_ts)
    if five is None:
        return None
    weekly = _window_remaining(data.get("seven_day"), now_ts)
    return {
        "source": "statusline",
        "updated_at": updated_ts,
        "five_hour": five,
        "weekly": weekly,
        "stale": now_ts - updated_ts >= CACHE_FRESH_SECONDS,
        "five_hour_resets_at": _parse_timestamp((data.get("five_hour") or {}).get("resets_at")),
        "weekly_resets_at": _parse_timestamp((data.get("seven_day") or {}).get("resets_at")) if weekly is not None else None,
    }
