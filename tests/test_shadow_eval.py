"""#624: shadow evaluation — candidate tracking, fitness, decisions, outcomes, metrics.

Tests cover:
- DB schema creation (ensure_schema idempotent)
- upsert_candidate: create and update
- discover_from_failed_jobs: creates candidates from coding_jobs history
- compute_fitness: returns per-provider fitness from job history
- record_decision / record_outcome: persisted correctly
- get_candidate / get_candidates: read-back with related data
- get_metrics: computed from stored decisions and outcomes
- API: GET /metrics, GET /candidates, POST /discover, POST /candidates,
       POST /{id}/decision, POST /{id}/outcome, POST /{id}/dismiss,
       POST /{id}/fitness
"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import config, db, setup_api, shadow_eval, shadow_eval_api
from backend import setup_store as settings


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PETIT_SETTINGS_DIR", str(tmp_path / "settings"))
    monkeypatch.delenv("PETIT_BOOTSTRAP_TOKEN", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path / "storage")
    monkeypatch.setattr("backend.chroma_client.add", Mock())
    monkeypatch.setattr("backend.chroma_client.sync_structured_data", Mock())
    setup_api._attempts.clear()
    settings._sessions.clear()
    db.init_db()
    shadow_eval.ensure_schema()
    settings.set_password("test-password-1234")
    settings.update({"completed": True})


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(setup_api.router)
    app.include_router(shadow_eval_api.router)
    setup_api.install(app)
    tc = TestClient(app, headers={"Origin": "http://testserver"})
    r = tc.post("/api/setup/login", json={"password": "test-password-1234"})
    assert r.status_code == 200
    return tc


# ---------------------------------------------------------------------------
# Unit tests: shadow_eval module
# ---------------------------------------------------------------------------

class TestEnsureSchema:
    def test_idempotent(self):
        shadow_eval.ensure_schema()
        shadow_eval.ensure_schema()  # second call must not raise


class TestUpsertCandidate:
    def test_create(self):
        cid = shadow_eval.upsert_candidate(
            "manual", "test-ref-1", "テスト候補",
            description="詳細", priority=70,
        )
        assert isinstance(cid, int)

    def test_update(self):
        cid1 = shadow_eval.upsert_candidate("manual", "ref-dup", "旧タイトル")
        cid2 = shadow_eval.upsert_candidate("manual", "ref-dup", "新タイトル", priority=90)
        assert cid1 == cid2
        result = shadow_eval.get_candidate(cid1)
        assert result["title"] == "新タイトル"
        assert result["priority"] == 90

    def test_invalid_source_type(self):
        with pytest.raises(ValueError, match="source_type"):
            shadow_eval.upsert_candidate("unknown", "ref", "title")

    def test_dependencies_roundtrip(self):
        cid = shadow_eval.upsert_candidate(
            "issue", "#10", "タスク依存",
            dependencies=["#8", "#9"],
        )
        result = shadow_eval.get_candidate(cid)
        assert result["dependencies"] == ["#8", "#9"]


class TestDiscoverFromFailedJobs:
    def test_no_coding_jobs_table(self):
        # coding_jobs table does not exist in this isolated DB → returns []
        ids = shadow_eval.discover_from_failed_jobs()
        assert ids == []

    def test_discovers_failed_jobs(self):
        with db.get_connection() as conn:
            conn.executescript("""
CREATE TABLE IF NOT EXISTS coding_jobs (
    id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
    input_hash TEXT NOT NULL, task_id INTEGER, project_id TEXT,
    repository TEXT NOT NULL, base_commit TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, goal TEXT NOT NULL,
    status TEXT NOT NULL, workspace TEXT, branch TEXT,
    summary TEXT NOT NULL DEFAULT '',
    checks_json TEXT NOT NULL DEFAULT '{}', error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);""")
            conn.executemany(
                "INSERT INTO coding_jobs (id,request_id,input_hash,repository,base_commit,"
                "provider,model,goal,status,cancel_requested,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,0,'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')",
                [
                    ("j1", "r1", "h1", "/repo", "abc", "claude_code", "opus", "バグ修正A", "failed"),
                    ("j2", "r2", "h2", "/repo", "abc", "codex", "sol", "機能追加B", "completed"),
                    ("j3", "r3", "h3", "/repo", "abc", "antigravity_cli", "ar", "調査C", "failed"),
                ],
            )
            conn.commit()

        ids = shadow_eval.discover_from_failed_jobs()
        assert len(ids) == 2  # only the two failed ones

        candidates = shadow_eval.get_candidates(source_type="failed_job")
        assert len(candidates) == 2
        titles = {c["title"] for c in candidates}
        assert any("バグ修正A" in t for t in titles)


class TestComputeFitness:
    def _make_jobs_table(self):
        with db.get_connection() as conn:
            conn.executescript("""
CREATE TABLE IF NOT EXISTS coding_jobs (
    id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
    input_hash TEXT NOT NULL, task_id INTEGER, project_id TEXT,
    repository TEXT NOT NULL, base_commit TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, goal TEXT NOT NULL,
    status TEXT NOT NULL, workspace TEXT, branch TEXT,
    summary TEXT NOT NULL DEFAULT '',
    checks_json TEXT NOT NULL DEFAULT '{}', error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);""")
            conn.executemany(
                "INSERT INTO coding_jobs (id,request_id,input_hash,repository,base_commit,"
                "provider,model,goal,status,cancel_requested,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,0,'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')",
                [
                    ("j1", "r1", "h1", "/r", "a", "claude_code", "o", "g", "completed"),
                    ("j2", "r2", "h2", "/r", "a", "claude_code", "o", "g", "completed"),
                    ("j3", "r3", "h3", "/r", "a", "claude_code", "o", "g", "failed"),
                    ("j4", "r4", "h4", "/r", "a", "codex", "s", "g", "failed"),
                ],
            )
            conn.commit()

    def test_fitness_from_history(self):
        self._make_jobs_table()
        cid = shadow_eval.upsert_candidate("manual", "ref-fit", "適性評価テスト")
        fitness = shadow_eval.compute_fitness(cid)
        assert len(fitness) == 3
        cc = next(f for f in fitness if f["provider"] == "claude_code")
        cx = next(f for f in fitness if f["provider"] == "codex")
        ag = next(f for f in fitness if f["provider"] == "antigravity_cli")
        assert cc["success_rate"] == pytest.approx(2 / 3, rel=0.01)
        assert cx["success_rate"] == 0.0
        assert ag["success_rate"] is None  # no history

    def test_idempotent_recompute(self):
        self._make_jobs_table()
        cid = shadow_eval.upsert_candidate("manual", "ref-refit", "再評価テスト")
        shadow_eval.compute_fitness(cid)
        shadow_eval.compute_fitness(cid)  # second call must not raise
        result = shadow_eval.get_candidate(cid)
        assert len(result["fitness"]) == 3  # still 3, not 6


class TestRecordDecision:
    def test_adopted(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-dec", "決定テスト")
        did = shadow_eval.record_decision(cid, "adopted", "優先度高", budget_minutes=60, job_id="jx")
        assert isinstance(did, int)
        result = shadow_eval.get_candidate(cid)
        assert result["latest_decision"]["decision"] == "adopted"
        assert result["latest_decision"]["job_id"] == "jx"

    def test_invalid_decision(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-inv", "無効決定")
        with pytest.raises(ValueError, match="decision"):
            shadow_eval.record_decision(cid, "invalid", "reason")

    def test_multiple_decisions_latest_wins(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-multi", "複数決定")
        shadow_eval.record_decision(cid, "deferred", "後回し")
        shadow_eval.record_decision(cid, "adopted", "やはり実施")
        result = shadow_eval.get_candidate(cid)
        assert result["latest_decision"]["decision"] == "adopted"


class TestRecordOutcome:
    def test_basic(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-out", "成果テスト")
        oid = shadow_eval.record_outcome(
            cid, "job-abc", "claude_code",
            actual_minutes=30, prompt_tokens=1000, completion_tokens=500,
            test_passed=True, diff_lines=42, has_artifacts=True,
            purpose_achieved=True, rework_required=False,
            notes="良好",
        )
        assert isinstance(oid, int)

    def test_unknown_purpose(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-unk", "目的未確認")
        oid = shadow_eval.record_outcome(cid, "job-unk", "codex")
        assert isinstance(oid, int)


class TestGetCandidates:
    def test_dismissed_excluded_by_default(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-dis", "却下候補")
        shadow_eval.dismiss_candidate(cid)
        candidates = shadow_eval.get_candidates()
        assert not any(c["id"] == cid for c in candidates)

    def test_dismissed_included_when_requested(self):
        cid = shadow_eval.upsert_candidate("manual", "ref-dis2", "却下候補2")
        shadow_eval.dismiss_candidate(cid)
        candidates = shadow_eval.get_candidates(include_dismissed=True)
        assert any(c["id"] == cid for c in candidates)

    def test_source_type_filter(self):
        shadow_eval.upsert_candidate("issue", "#100", "Issue候補")
        shadow_eval.upsert_candidate("manual", "m-1", "手動候補")
        issue_candidates = shadow_eval.get_candidates(source_type="issue")
        assert all(c["source_type"] == "issue" for c in issue_candidates)


class TestGetMetrics:
    def test_empty(self):
        m = shadow_eval.get_metrics()
        assert m["candidate_count"] == 0
        assert m["adoption_rate"] is None
        assert m["useful_rate"] is None

    def test_with_data(self):
        cid1 = shadow_eval.upsert_candidate("manual", "m1", "候補1")
        cid2 = shadow_eval.upsert_candidate("manual", "m2", "候補2")
        shadow_eval.record_decision(cid1, "adopted", "採用")
        shadow_eval.record_decision(cid2, "skipped", "見送り")
        shadow_eval.record_outcome(
            cid1, "job-1", "claude_code",
            actual_minutes=45, prompt_tokens=800, completion_tokens=200,
            purpose_achieved=True,
        )
        m = shadow_eval.get_metrics()
        assert m["candidate_count"] == 2
        assert m["adoption_rate"] == pytest.approx(0.5)
        assert m["useful_rate"] == pytest.approx(1.0)
        assert m["total_tokens"] == 1000
        assert m["decisions_by_type"]["adopted"] == 1
        assert m["decisions_by_type"]["skipped"] == 1


# ---------------------------------------------------------------------------
# API tests
# ---------------------------------------------------------------------------

class TestShadowEvalAPI:
    def test_get_metrics_empty(self, client):
        r = client.get("/api/shadow-eval/metrics")
        assert r.status_code == 200
        data = r.json()
        assert "candidate_count" in data

    def test_list_candidates_empty(self, client):
        r = client.get("/api/shadow-eval/candidates")
        assert r.status_code == 200
        assert r.json() == []

    def test_create_candidate(self, client):
        r = client.post("/api/shadow-eval/candidates", json={
            "source_type": "manual",
            "source_ref": "api-test-1",
            "title": "API経由の候補",
            "priority": 60,
        })
        assert r.status_code == 200
        data = r.json()
        assert data["title"] == "API経由の候補"
        assert data["priority"] == 60

    def test_get_candidate(self, client):
        r = client.post("/api/shadow-eval/candidates", json={
            "source_ref": "api-get-1", "title": "詳細取得テスト",
        })
        cid = r.json()["id"]
        r2 = client.get(f"/api/shadow-eval/candidates/{cid}")
        assert r2.status_code == 200
        assert r2.json()["id"] == cid

    def test_get_candidate_not_found(self, client):
        r = client.get("/api/shadow-eval/candidates/99999")
        assert r.status_code == 404

    def test_record_decision(self, client):
        r = client.post("/api/shadow-eval/candidates", json={
            "source_ref": "dec-api-1", "title": "決定APIテスト",
        })
        cid = r.json()["id"]
        r2 = client.post(f"/api/shadow-eval/candidates/{cid}/decision", json={
            "decision": "adopted",
            "reason": "重要タスク",
            "budget_minutes": 90,
        })
        assert r2.status_code == 200
        assert r2.json()["decision"] == "adopted"

    def test_record_outcome(self, client):
        r = client.post("/api/shadow-eval/candidates", json={
            "source_ref": "out-api-1", "title": "成果APIテスト",
        })
        cid = r.json()["id"]
        r2 = client.post(f"/api/shadow-eval/candidates/{cid}/outcome", json={
            "job_id": "job-xyz",
            "provider": "claude_code",
            "actual_minutes": 25,
            "purpose_achieved": True,
        })
        assert r2.status_code == 200
        assert "outcome_id" in r2.json()

    def test_dismiss_candidate(self, client):
        r = client.post("/api/shadow-eval/candidates", json={
            "source_ref": "dis-api-1", "title": "却下APIテスト",
        })
        cid = r.json()["id"]
        r2 = client.post(f"/api/shadow-eval/candidates/{cid}/dismiss")
        assert r2.status_code == 200
        assert r2.json()["dismissed"] is True
        r3 = client.get("/api/shadow-eval/candidates")
        assert not any(c["id"] == cid for c in r3.json())

    def test_discover_no_coding_jobs(self, client):
        r = client.post("/api/shadow-eval/discover")
        assert r.status_code == 200
        assert r.json()["discovered"] == 0

    def test_recompute_fitness(self, client):
        r = client.post("/api/shadow-eval/candidates", json={
            "source_ref": "fit-api-1", "title": "適性再計算テスト",
        })
        cid = r.json()["id"]
        r2 = client.post(f"/api/shadow-eval/candidates/{cid}/fitness")
        assert r2.status_code == 200
        assert isinstance(r2.json(), list)

    def test_unauthenticated_blocked(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PETIT_SETTINGS_DIR", str(tmp_path / "settings2"))
        monkeypatch.setattr(config, "DB_PATH", tmp_path / "app2.db")
        db.init_db()
        shadow_eval.ensure_schema()
        settings.set_password("test-password-anon-5678")
        settings.update({"completed": True})
        app = FastAPI()
        app.include_router(setup_api.router)
        app.include_router(shadow_eval_api.router)
        setup_api.install(app)
        anon = TestClient(app, headers={"Origin": "http://testserver"})
        r = anon.get("/api/shadow-eval/metrics")
        assert r.status_code in (401, 403)
