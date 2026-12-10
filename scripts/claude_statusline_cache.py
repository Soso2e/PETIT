"""Claude Code statusLine hook helper that caches rate_limits for PETIT."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
import tempfile

BASE_DIR = Path(__file__).resolve().parent.parent


def _storage_dir() -> Path:
    raw = os.getenv("PETIT_STORAGE_DIR", "").strip()
    return Path(raw) if raw else BASE_DIR / "storage"


def _cache_path() -> Path:
    override = os.getenv("PETIT_CLAUDE_USAGE_CACHE_PATH", "").strip()
    return Path(override) if override else _storage_dir() / "claude_usage_cache.json"


def _claude_settings_path() -> Path:
    config_dir = os.getenv("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(config_dir) if config_dir else Path.home() / ".claude"
    return base / "settings.json"


def _clamp_remaining(used_value) -> int | None:
    if used_value is None or isinstance(used_value, bool):
        return None
    try:
        num = float(used_value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not 0 <= num <= 100:
        return None
    return max(0, min(100, 100 - round(num)))


def _normalize_window(raw_window) -> dict | None:
    if not isinstance(raw_window, dict):
        return None
    remaining = _clamp_remaining(raw_window.get("used_percentage"))
    if remaining is None:
        return None
    return {
        "remaining_percent": remaining,
        "resets_at": raw_window.get("resets_at"),
    }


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


def update_cache_from_payload(payload: dict, cache_file: Path | None = None, now: datetime | None = None) -> dict | None:
    if not isinstance(payload, dict):
        return None
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict):
        return None
    five = _normalize_window(limits.get("five_hour"))
    if five is None:
        return None
    seven = _normalize_window(limits.get("seven_day"))
    model_limits = {}
    for raw_key, model_name in (
        ("seven_day_opus", "opus"),
        ("seven_day_sonnet", "sonnet"),
        ("opus", "opus"),
        ("sonnet", "sonnet"),
    ):
        norm = _normalize_window(limits.get(raw_key))
        if norm is not None:
            model_limits[model_name] = norm

    target = cache_file or _cache_path()
    existing = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    ts = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    record = {
        "source": "statusline",
        "updated_at": ts,
        "five_hour": five,
        "seven_day": seven,
    }
    if model_limits:
        record["model_limits"] = model_limits
    if existing.get("last_oauth_attempt_at"):
        record["last_oauth_attempt_at"] = existing["last_oauth_attempt_at"]
    _atomic_write_json(target, record)
    return record


def install_statusline(settings_file: Path | None = None) -> int:
    target = settings_file or _claude_settings_path()
    data = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                print(f"Error: {target} is not a JSON object.", file=sys.stderr)
                return 1
            data = loaded
        except (OSError, ValueError) as exc:
            print(f"Error reading {target}: {exc}", file=sys.stderr)
            return 1

    if "statusLine" in data:
        print(f"statusLine is already configured in {target}; leaving it unchanged.")
        return 0

    script_path = Path(__file__).resolve()
    python_exe = sys.executable or "python"
    data["statusLine"] = {
        "type": "command",
        "command": f'"{python_exe}" "{script_path}"',
        "padding": 0,
    }
    _atomic_write_json(target, data)
    print(f"Configured statusLine in {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cache Claude Code statusLine rate_limits for PETIT.")
    parser.add_argument("--quiet", action="store_true", help="Do not print status text to stdout.")
    parser.add_argument("--install", action="store_true", help="Add statusLine config to ~/.claude/settings.json if unset.")
    args = parser.parse_args(argv)

    if args.install:
        return install_statusline()

    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0

    record = update_cache_from_payload(payload)
    if record and not args.quiet:
        parts = [f"5h:{record['five_hour']['remaining_percent']}%"]
        if record.get("seven_day"):
            parts.append(f"7d:{record['seven_day']['remaining_percent']}%")
        print(" ".join(parts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
