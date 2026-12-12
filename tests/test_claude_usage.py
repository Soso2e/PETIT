from datetime import datetime, timedelta, timezone
import io
import json
from unittest.mock import Mock
import urllib.error

from backend import claude_usage, development_models as models
from scripts import claude_statusline_cache


def test_statusline_helper_writes_cache_and_preserves_oauth_timestamp(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    cache_file.write_text(
        json.dumps({"last_oauth_attempt_at": "2026-12-01T00:00:00+00:00", "oauth_failed": True}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))

    now = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
    five_reset = int((now + timedelta(hours=3)).timestamp())
    seven_reset = int((now + timedelta(days=5)).timestamp())
    payload = {
        "rate_limits": {
            "five_hour": {"used_percentage": 42.3, "resets_at": five_reset},
            "seven_day": {"used_percentage": 85.7, "resets_at": seven_reset},
            "seven_day_opus": {"used_percentage": 20.0, "resets_at": seven_reset},
        }
    }
    record = claude_statusline_cache.update_cache_from_payload(payload, cache_file=cache_file, now=now)
    assert record is not None
    assert record["five_hour"]["remaining_percent"] == 58
    assert record["seven_day"]["remaining_percent"] == 14
    assert record["model_limits"]["opus"]["remaining_percent"] == 80
    assert record["last_oauth_attempt_at"] == "2026-12-01T00:00:00+00:00"
    assert "oauth_failed" not in record

    measured = claude_usage.read_cached_usage(now=now.timestamp() + 60)
    assert measured == {
        "source": "statusline",
        "updated_at": now.timestamp(),
        "five_hour": 58,
        "weekly": 14,
        "stale": False,
        "five_hour_resets_at": float(five_reset),
        "weekly_resets_at": float(seven_reset),
        "model_limits": {
            "opus": {
                "remaining_percent": 80,
                "used_percent": 20,
                "resets_at": float(seven_reset),
            }
        },
    }


def test_cached_usage_expires_after_five_hour_reset_and_max_age(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    now = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
    reset_ts = (now + timedelta(minutes=10)).timestamp()
    cache_file.write_text(json.dumps({
        "source": "statusline",
        "updated_at": now.isoformat(),
        "five_hour": {"remaining_percent": 30, "resets_at": reset_ts},
        "seven_day": {"remaining_percent": 80, "resets_at": (now + timedelta(days=4)).timestamp()},
    }), encoding="utf-8")

    # Fresh before 5m, stale between 5m and 10m, expired after reset_ts.
    assert claude_usage.read_cached_usage(now=now.timestamp() + 60)["stale"] is False
    assert claude_usage.read_cached_usage(now=now.timestamp() + 360)["stale"] is True
    assert claude_usage.read_cached_usage(now=reset_ts + 1) is None

    diag = claude_usage.get_cache_diagnostics(now=reset_ts + 1)
    assert diag["state"] == "expired"
    assert diag["last_snapshot"]["five_hour"] == 30


def test_statusline_fresh_skips_oauth_and_stale_triggers_oauth(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    creds_file = tmp_path / ".credentials.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
    creds_file.write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "sk-ant-oat01-test", "expiresAt": (now + 7200) * 1000}
    }), encoding="utf-8")
    cache_file.write_text(json.dumps({
        "source": "statusline",
        "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "five_hour": {"remaining_percent": 70, "resets_at": now + 3600},
        "seven_day": {"remaining_percent": 85, "resets_at": now + 86400},
    }), encoding="utf-8")

    calls = []

    def fake_urlopen(req, timeout=5):
        calls.append(req.full_url)
        body = json.dumps({
            "five_hour": {"utilization": 35.0, "resets_at": "2026-12-01T14:00:00Z"},
            "seven_day": {"utilization": 20.0, "resets_at": "2026-12-06T00:00:00Z"},
        }).encode("utf-8")
        resp = Mock()
        resp.status = 200
        resp.read.return_value = body
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp

    monkeypatch.setattr(claude_usage.urllib.request, "urlopen", fake_urlopen)

    # Within 5m: statusLine cache is fresh, so OAuth API must not be called.
    fresh = claude_usage.get_measured_usage(now=now + 120)
    assert fresh["source"] == "statusline"
    assert fresh["five_hour"] == 70
    assert len(calls) == 0

    # After 5m (stale): OAuth API is queried and updates the snapshot.
    refreshed = claude_usage.get_measured_usage(now=now + claude_usage.CACHE_FRESH_SECONDS + 10)
    assert refreshed["source"] == "oauth_api"
    assert refreshed["five_hour"] == 65
    assert refreshed["weekly"] == 80
    assert len(calls) == 1


def test_oauth_fallback_cooldown_and_exponential_backoff(monkeypatch, tmp_path):
    cache_file = tmp_path / "claude_usage_cache.json"
    creds_file = tmp_path / ".credentials.json"
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
    creds_file.write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "sk-ant-oat01-test-token", "expiresAt": (now + 72000) * 1000}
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
    assert first["source"] == "oauth_api"
    assert first["five_hour"] == 75
    assert first["weekly"] == 40
    assert len(calls) == 1

    # Within OAUTH_MIN_INTERVAL_SECONDS (5m), OAuth is not re-queried.
    assert claude_usage.get_measured_usage(now=now + 60)["five_hour"] == 75
    assert len(calls) == 1

    # After 5h reset + cooldown, 429 error triggers exponential backoff and preserves last_snapshot.
    err_429 = urllib.error.HTTPError(claude_usage.OAUTH_USAGE_URL, 429, "Too Many Requests", {}, None)
    monkeypatch.setattr(claude_usage.urllib.request, "urlopen", Mock(side_effect=err_429))
    later = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc).timestamp()
    assert claude_usage.get_measured_usage(now=later) is None
    assert len(calls) == 1  # side_effect Mock did not append to calls

    diag = claude_usage.get_cache_diagnostics(now=later + 60)
    assert diag["state"] == "error"
    assert diag["error"] == "rate_limited"
    assert diag["last_snapshot"]["five_hour"] == 75
    assert diag["backoff_until"] == later + claude_usage.OAUTH_BACKOFF_SCHEDULE[0]

    # Within backoff window, urlopen must not be invoked again.
    fail_mock = Mock(side_effect=AssertionError("should not call during backoff"))
    monkeypatch.setattr(claude_usage.urllib.request, "urlopen", fail_mock)
    assert claude_usage.get_measured_usage(now=later + 120) is None
    assert fail_mock.call_count == 0


def test_oauth_retries_after_login_without_waiting_for_missing_token_backoff(monkeypatch, tmp_path):
    monkeypatch.setenv("PETIT_CLAUDE_USAGE_CACHE_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
    fetch = Mock(return_value=(None, "rate_limited", None))
    monkeypatch.setattr(claude_usage, "_fetch_oauth_usage", fetch)

    assert claude_usage.get_measured_usage(now=now) is None
    assert claude_usage.get_measured_usage(now=now + 301) is None
    assert claude_usage.get_cache_diagnostics(now=now + 301)["error"] == "no_token"
    assert claude_usage.get_measured_usage(now=now + 302) is None
    fetch.assert_not_called()

    (tmp_path / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "test-token", "expiresAt": (now + 3600) * 1000},
    }), encoding="utf-8")
    assert claude_usage.get_measured_usage(now=now + 303) is None
    fetch.assert_called_once_with("test-token")
    diag = claude_usage.get_cache_diagnostics(now=now + 303)
    assert diag["error"] == "rate_limited"
    assert diag["backoff_until"] == now + 303 + claude_usage.OAUTH_BACKOFF_SCHEDULE[0]
    assert claude_usage.get_measured_usage(now=now + 304) is None
    fetch.assert_called_once()


def test_claude_probe_uses_measured_usage_model_limits_and_falls_back_to_estimate(monkeypatch):
    monkeypatch.setattr(models.claude_code_brain, "auth_status", lambda: {"authentication": "logged_in", "subscription": True})
    monkeypatch.setattr(models.claude_usage, "get_measured_usage", lambda: {
        "source": "oauth_api",
        "updated_at": 1700000000.0,
        "five_hour": 64,
        "weekly": 82,
        "stale": False,
        "model_limits": {"opus": {"remaining_percent": 30, "used_percent": 70, "resets_at": 1700500000.0}},
    })
    monkeypatch.setattr(models, "_claude_usage_limit_since", lambda _ts: False)
    monkeypatch.setattr(models, "PROBES", {"claude_code": models._claude})

    quotas = models._collect(("claude_code",))
    assert quotas["claude_sonnet"]["five_hour"] == 64
    assert quotas["claude_sonnet"]["weekly"] == 82
    assert quotas["claude_opus"]["weekly"] == 30
    assert quotas["claude_sonnet"]["estimated"] is False
    assert quotas["claude_sonnet"]["available"] is True

    # If PETIT hit a usage_limit after the cached snapshot, five_hour drops to 0.
    monkeypatch.setattr(models, "_claude_usage_limit_since", lambda _ts: True)
    quotas_limited = models._collect(("claude_code",))
    assert quotas_limited["claude_sonnet"]["five_hour"] == 0
    assert quotas_limited["claude_sonnet"]["available"] is False

    # Without measured usage, it falls back to DB-counted estimate with diagnostics (never 0% unless used up).
    monkeypatch.setattr(models.claude_usage, "get_measured_usage", lambda: None)
    monkeypatch.setattr(models.claude_usage, "get_cache_diagnostics", lambda: {
        "state": "error",
        "error": "rate_limited",
        "last_attempt_at": 1700000100.0,
        "backoff_until": 1700000400.0,
        "last_snapshot": {"updated_at": 1699999000.0, "five_hour": 55, "weekly": 70},
    })
    monkeypatch.setattr(models, "PROBES", {"claude_code": models._claude})
    monkeypatch.setattr(models.db, "get_connection", lambda: Mock(
        __enter__=lambda s: Mock(execute=lambda *a: Mock(fetchall=lambda: [("model_request", 4)])),
        __exit__=lambda s, *a: False,
    ))
    quotas_est = models._collect(("claude_code",))
    assert quotas_est["claude_sonnet"]["estimated"] is True
    assert quotas_est["claude_sonnet"]["five_hour"] == 90
    assert quotas_est["claude_sonnet"]["quota_snapshot"]["state"] == "error"
    assert quotas_est["claude_sonnet"]["quota_snapshot"]["error"] == "rate_limited"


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


def test_oauth_fallback_refreshes_expired_token_and_parses_model_limits(monkeypatch, tmp_path):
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
            "seven_day_sonnet": {"utilization": 25.0, "resets_at": "2026-12-14T00:00:00Z"},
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
    assert measured["source"] == "oauth_api"
    assert measured["five_hour"] == 90
    assert measured["weekly"] == 59
    assert measured["model_limits"]["sonnet"]["remaining_percent"] == 75
