from datetime import datetime, timedelta, timezone
import io
import json
from unittest.mock import Mock

from backend import claude_usage, development_models as models
from scripts import claude_statusline_cache


def test_statusline_helper_writes_cache_and_preserves_oauth_timestamp(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    cache_file.write_text(json.dumps({"last_oauth_attempt_at": "2026-12-01T00:00:00+00:00"}), encoding="utf-8")
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))

    now = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
    payload = {
        "rate_limits": {
            "five_hour": {"used_percentage": 42.3, "resets_at": int((now + timedelta(hours=3)).timestamp())},
            "seven_day": {"used_percentage": 85.7, "resets_at": int((now + timedelta(days=5)).timestamp())},
        }
    }
    record = claude_statusline_cache.update_cache_from_payload(payload, cache_file=cache_file, now=now)
    assert record is not None
    assert record["five_hour"]["remaining_percent"] == 58
    assert record["seven_day"]["remaining_percent"] == 14
    assert record["last_oauth_attempt_at"] == "2026-12-01T00:00:00+00:00"

    measured = claude_usage.read_cached_usage(now=now.timestamp() + 60)
    assert measured == {
        "source": "statusline",
        "updated_at": now.timestamp(),
        "five_hour": 58,
        "weekly": 14,
    }


def test_cached_usage_expires_after_five_hour_reset(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    now = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
    reset_ts = (now + timedelta(hours=2)).timestamp()
    cache_file.write_text(json.dumps({
        "source": "statusline",
        "updated_at": now.isoformat(),
        "five_hour": {"remaining_percent": 30, "resets_at": reset_ts},
        "seven_day": {"remaining_percent": 80, "resets_at": (now + timedelta(days=4)).timestamp()},
    }), encoding="utf-8")

    assert claude_usage.read_cached_usage(now=reset_ts - 1) is not None
    assert claude_usage.read_cached_usage(now=reset_ts + 1) is None


def test_oauth_fallback_runs_at_most_once_per_day_even_on_error(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    creds_file = tmp_path / ".credentials.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
    creds_file.write_text(json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-ant-oat01-test-token",
            "expiresAt": (now + 7200) * 1000,
        }
    }), encoding="utf-8")

    calls = []

    def fake_urlopen(req, timeout=5):
        calls.append(req.full_url)
        body = json.dumps({
            "five_hour": {"utilization": 25.0, "resets_at": "2026-12-01T14:00:00Z"},
            "seven_day": {"utilization": 60.0, "resets_at": "2026-12-06T00:00:00Z"},
        }).encode("utf-8")
        resp = Mock()
        resp.status = 200
        resp.read.return_value = body
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp

    monkeypatch.setattr(claude_usage.urllib.request, "urlopen", fake_urlopen)
    first = claude_usage.get_measured_usage(now=now)
    assert first == {"source": "oauth_api", "updated_at": now, "five_hour": 75, "weekly": 40}
    assert len(calls) == 1

    # Even if cache expires (e.g. 5h window reset), OAuth API must not be called again within 24h.
    later = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc).timestamp()
    assert claude_usage.get_measured_usage(now=later) is None
    assert len(calls) == 1

    # After 24h, an error still records attempt time and suppresses immediate retries.
    monkeypatch.setattr(claude_usage.urllib.request, "urlopen", Mock(side_effect=OSError("429")))
    next_day = now + claude_usage.OAUTH_MIN_INTERVAL_SECONDS + 10
    assert claude_usage.get_measured_usage(now=next_day) is None
    assert claude_usage.get_measured_usage(now=next_day + 60) is None


def test_claude_probe_uses_measured_usage_and_falls_back_to_estimate(monkeypatch):
    monkeypatch.setattr(models.claude_code_brain, "auth_status", lambda: {"authentication": "logged_in", "subscription": True})
    monkeypatch.setattr(models.claude_usage, "get_measured_usage", lambda: {
        "source": "statusline",
        "updated_at": 1700000000.0,
        "five_hour": 64,
        "weekly": 82,
    })
    monkeypatch.setattr(models, "_claude_usage_limit_since", lambda _ts: False)
    monkeypatch.setattr(models, "PROBES", {"claude_code": models._claude})

    quotas = models._collect(("claude_code",))
    assert quotas["claude_sonnet"]["five_hour"] == 64
    assert quotas["claude_sonnet"]["weekly"] == 82
    assert quotas["claude_sonnet"]["estimated"] is False
    assert quotas["claude_sonnet"]["available"] is True

    # If PETIT hit a usage_limit after the cached snapshot, five_hour drops to 0.
    monkeypatch.setattr(models, "_claude_usage_limit_since", lambda _ts: True)
    quotas_limited = models._collect(("claude_code",))
    assert quotas_limited["claude_sonnet"]["five_hour"] == 0
    assert quotas_limited["claude_sonnet"]["available"] is False

    # Without measured usage, it falls back to DB-counted estimate.
    monkeypatch.setattr(models.claude_usage, "get_measured_usage", lambda: None)
    monkeypatch.setattr(models, "PROBES", {"claude_code": models._claude})
    monkeypatch.setattr(models.db, "get_connection", lambda: Mock(
        __enter__=lambda s: Mock(execute=lambda *a: Mock(fetchall=lambda: [("model_request", 4)])),
        __exit__=lambda s, *a: False,
    ))
    quotas_est = models._collect(("claude_code",))
    assert quotas_est["claude_sonnet"]["estimated"] is True
    assert quotas_est["claude_sonnet"]["five_hour"] == 90


def test_statusline_main_quiet_handles_stdin(monkeypatch, tmp_path, capsys):
    cache_file = tmp_path / "claude_usage_cache.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "rate_limits": {"five_hour": {"used_percentage": 10}, "seven_day": {"used_percentage": 20}}
    })))
    rc = claude_statusline_cache.main(["--quiet"])
    assert rc == 0
    assert capsys.readouterr().out == ""
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["five_hour"]["remaining_percent"] == 90
    assert data["seven_day"]["remaining_percent"] == 80


def test_oauth_fallback_refreshes_expired_token(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    creds_file = tmp_path / ".credentials.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    now = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc).timestamp()
    creds_file.write_text(json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-ant-oat01-expired",
            "expiresAt": (now - 60) * 1000,
        }
    }), encoding="utf-8")

    refreshed = []

    def fake_refresh():
        refreshed.append(True)
        creds_file.write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-ant-oat01-fresh",
                "expiresAt": (now + 3600) * 1000,
            }
        }), encoding="utf-8")
        return True

    def fake_urlopen(req, timeout=5):
        assert req.headers["Authorization"] == "Bearer sk-ant-oat01-fresh"
        body = json.dumps({
            "five_hour": {"utilization": 10.0, "resets_at": "2026-12-09T14:00:00Z"},
            "seven_day": {"utilization": 41.0, "resets_at": "2026-12-14T00:00:00Z"},
        }).encode("utf-8")
        resp = Mock()
        resp.status = 200
        resp.read.return_value = body
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp

    monkeypatch.setattr(claude_usage, "_refresh_oauth_token", fake_refresh)
    monkeypatch.setattr(claude_usage.urllib.request, "urlopen", fake_urlopen)
    measured = claude_usage.get_measured_usage(now=now)
    assert refreshed == [True]
    assert measured == {"source": "oauth_api", "updated_at": now, "five_hour": 90, "weekly": 59}
