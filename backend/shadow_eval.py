"""Shadow evaluation for autonomous task candidates (#624).

Read-only tracking layer: discovers candidates from existing coding job history,
evaluates provider fitness from historical data, and records decisions/outcomes
for metrics. No automatic writes, PR merges, or permission expansions.

Lifecycle:
  discover_from_failed_jobs() → upsert_candidate() → compute_fitness()
  → record_decision() → (job runs) → record_outcome() → get_metrics()
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from . import db

log = logging.getLogger(__name__)

PROVIDERS = ("claude_code", "codex", "antigravity_cli")
DECISIONS = ("adopted", "skipped", "deferred")


# ---------------------------------------------------------------------------
# Schema init
# ---------------------------------------------------------------------------

def ensure_schema() -> None:
    """Create shadow-eval tables if they do not exist (idempotent)."""
    with db.get_connection() as conn:
        conn.executescript("""
CREATE TABLE IF NOT EXISTS task_candidates (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type          TEXT NOT NULL,
    source_ref           TEXT NOT NULL,
    title                TEXT NOT NULL,
    description          TEXT,
    priority             INTEGER NOT NULL DEFAULT 50,
    estimated_minutes    INTEGER,
    dependencies_json    TEXT NOT NULL DEFAULT '[]',
    completion_criteria  TEXT,
    freshness_at         TEXT NOT NULL,
    dismissed            INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_candidates_source ON task_candidates(source_type, source_ref);
CREATE TABLE IF NOT EXISTS candidate_fitness (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id     INTEGER NOT NULL REFERENCES task_candidates(id),
    provider         TEXT NOT NULL,
    fitness_score    REAL,
    success_rate     REAL,
    quota_known      INTEGER NOT NULL DEFAULT 0,
    quota_remaining  REAL,
    notes            TEXT,
    evaluated_at     TEXT NOT NULL,
    UNIQUE(candidate_id, provider)
);
CREATE TABLE IF NOT EXISTS candidate_decisions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id   INTEGER NOT NULL REFERENCES task_candidates(id),
    decision       TEXT NOT NULL,
    reason         TEXT NOT NULL,
    budget_minutes INTEGER,
    decided_at     TEXT NOT NULL,
    job_id         TEXT,
    decided_by     TEXT NOT NULL DEFAULT 'shadow'
);
CREATE INDEX IF NOT EXISTS idx_candidate_decisions_candidate ON candidate_decisions(candidate_id, decided_at);
CREATE TABLE IF NOT EXISTS candidate_outcomes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id       INTEGER NOT NULL REFERENCES task_candidates(id),
    job_id             TEXT NOT NULL,
    provider           TEXT NOT NULL,
    actual_minutes     INTEGER,
    prompt_tokens      INTEGER,
    completion_tokens  INTEGER,
    test_passed        INTEGER,
    diff_lines         INTEGER,
    has_artifacts      INTEGER NOT NULL DEFAULT 0,
    purpose_achieved   INTEGER,
    rework_required    INTEGER NOT NULL DEFAULT 0,
    notes              TEXT,
    recorded_at        TEXT NOT NULL
);
""")
        conn.commit()


# ---------------------------------------------------------------------------
# Candidate management
# ---------------------------------------------------------------------------

def upsert_candidate(
    source_type: str,
    source_ref: str,
    title: str,
    *,
    description: str | None = None,
    priority: int = 50,
    estimated_minutes: int | None = None,
    dependencies: list[str] | None = None,
    completion_criteria: str | None = None,
    freshness_at: str | None = None,
) -> int:
    """Insert or refresh a candidate. Returns candidate id."""
    _validate_source_type(source_type)
    now = db.now_iso()
    fresh = freshness_at or now
    deps = json.dumps(dependencies or [])
    with db.get_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM task_candidates WHERE source_type=? AND source_ref=?",
            (source_type, source_ref),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE task_candidates SET title=?, description=?, priority=?, "
                "estimated_minutes=?, dependencies_json=?, completion_criteria=?, "
                "freshness_at=?, updated_at=? WHERE id=?",
                (title, description, priority, estimated_minutes, deps,
                 completion_criteria, fresh, now, existing["id"]),
            )
            conn.commit()
            return int(existing["id"])
        cur = conn.execute(
            "INSERT INTO task_candidates "
            "(source_type, source_ref, title, description, priority, "
            "estimated_minutes, dependencies_json, completion_criteria, "
            "freshness_at, dismissed, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,0,?,?)",
            (source_type, source_ref, title, description, priority,
             estimated_minutes, deps, completion_criteria, fresh, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)


def dismiss_candidate(candidate_id: int) -> None:
    now = db.now_iso()
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE task_candidates SET dismissed=1, updated_at=? WHERE id=?",
            (now, candidate_id),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Discovery from existing data
# ---------------------------------------------------------------------------

def discover_from_failed_jobs(limit: int = 20) -> list[int]:
    """Create candidates from recent failed coding jobs (retryable patterns).

    Returns list of candidate ids that were created or refreshed.
    """
    ensure_schema()
    with db.get_connection() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_jobs'"
        ).fetchone():
            return []
        rows = conn.execute(
            "SELECT id, provider, goal, repository, error, created_at "
            "FROM coding_jobs WHERE status='failed' AND cancel_requested=0 "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()

    ids: list[int] = []
    for row in rows:
        ref = f"failed_job:{row['id']}"
        title = f"[再試行候補] {row['goal'][:80]}"
        description = (
            f"プロバイダ: {row['provider']}\n"
            f"リポジトリ: {row['repository']}\n"
            f"エラー: {row['error'] or '不明'}"
        )
        try:
            cid = upsert_candidate(
                source_type="failed_job",
                source_ref=ref,
                title=title,
                description=description,
                priority=40,
                freshness_at=row["created_at"],
            )
            ids.append(cid)
        except Exception:
            log.exception("discover_from_failed_jobs: failed to upsert %s", ref)
    return ids


# ---------------------------------------------------------------------------
# Fitness evaluation
# ---------------------------------------------------------------------------

def compute_fitness(candidate_id: int) -> list[dict[str, Any]]:
    """Compute provider fitness from historical coding job outcomes.

    Uses success/failure counts per provider as a proxy.
    Returns list of fitness records (one per provider).
    """
    ensure_schema()
    now = db.now_iso()
    results: list[dict[str, Any]] = []
    with db.get_connection() as conn:
        has_jobs = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coding_jobs'"
        ).fetchone())

        for provider in PROVIDERS:
            fitness_score: float | None = None
            success_rate: float | None = None
            notes: str | None = None

            if has_jobs:
                rows = conn.execute(
                    "SELECT status FROM coding_jobs WHERE provider=? "
                    "AND status IN ('completed','failed') ORDER BY created_at DESC LIMIT 50",
                    (provider,),
                ).fetchall()
                total = len(rows)
                if total > 0:
                    successes = sum(1 for r in rows if r["status"] == "completed")
                    success_rate = round(successes / total, 3)
                    fitness_score = success_rate
                    notes = f"過去{total}件: 成功{successes}件"
                else:
                    notes = "実績なし"

            conn.execute(
                "INSERT INTO candidate_fitness "
                "(candidate_id, provider, fitness_score, success_rate, "
                "quota_known, quota_remaining, notes, evaluated_at) "
                "VALUES (?,?,?,?,0,NULL,?,?) "
                "ON CONFLICT(candidate_id, provider) DO UPDATE SET "
                "fitness_score=excluded.fitness_score, "
                "success_rate=excluded.success_rate, "
                "notes=excluded.notes, evaluated_at=excluded.evaluated_at",
                (candidate_id, provider, fitness_score, success_rate, notes, now),
            )
            results.append({
                "provider": provider,
                "fitness_score": fitness_score,
                "success_rate": success_rate,
                "quota_known": False,
                "notes": notes,
                "evaluated_at": now,
            })
        conn.commit()
    return results


# ---------------------------------------------------------------------------
# Decision recording
# ---------------------------------------------------------------------------

def record_decision(
    candidate_id: int,
    decision: str,
    reason: str,
    *,
    budget_minutes: int | None = None,
    job_id: str | None = None,
    decided_by: str = "shadow",
) -> int:
    """Record an adopt/skip/defer decision. Returns decision id."""
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}, got {decision!r}")
    now = db.now_iso()
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO candidate_decisions "
            "(candidate_id, decision, reason, budget_minutes, decided_at, job_id, decided_by) "
            "VALUES (?,?,?,?,?,?,?)",
            (candidate_id, decision, reason, budget_minutes, now, job_id, decided_by),
        )
        conn.commit()
        return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Outcome recording
# ---------------------------------------------------------------------------

def record_outcome(
    candidate_id: int,
    job_id: str,
    provider: str,
    *,
    actual_minutes: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    test_passed: bool | None = None,
    diff_lines: int | None = None,
    has_artifacts: bool = False,
    purpose_achieved: bool | None = None,
    rework_required: bool = False,
    notes: str | None = None,
) -> int:
    """Record post-execution verification. Returns outcome id."""
    now = db.now_iso()
    test_passed_int = None if test_passed is None else int(test_passed)
    purpose_int = None if purpose_achieved is None else int(purpose_achieved)
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO candidate_outcomes "
            "(candidate_id, job_id, provider, actual_minutes, prompt_tokens, "
            "completion_tokens, test_passed, diff_lines, has_artifacts, "
            "purpose_achieved, rework_required, notes, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (candidate_id, job_id, provider, actual_minutes, prompt_tokens,
             completion_tokens, test_passed_int, diff_lines, int(has_artifacts),
             purpose_int, int(rework_required), notes, now),
        )
        conn.commit()
        return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------

def get_candidate(candidate_id: int) -> dict[str, Any] | None:
    """Return candidate with latest fitness and latest decision."""
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM task_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if not row:
            return None
        result = _present_candidate(dict(row))
        fitness_rows = conn.execute(
            "SELECT * FROM candidate_fitness WHERE candidate_id=? ORDER BY evaluated_at DESC",
            (candidate_id,),
        ).fetchall()
        result["fitness"] = [dict(f) for f in fitness_rows]
        decision_row = conn.execute(
            "SELECT * FROM candidate_decisions WHERE candidate_id=? ORDER BY decided_at DESC LIMIT 1",
            (candidate_id,),
        ).fetchone()
        result["latest_decision"] = dict(decision_row) if decision_row else None
        return result


def get_candidates(
    *,
    limit: int = 50,
    source_type: str | None = None,
    include_dismissed: bool = False,
) -> list[dict[str, Any]]:
    """List candidates with latest decision summary."""
    limit = max(1, min(int(limit), 200))
    with db.get_connection() as conn:
        clauses = []
        params: list[Any] = []
        if not include_dismissed:
            clauses.append("dismissed=0")
        if source_type:
            clauses.append("source_type=?")
            params.append(source_type)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM task_candidates {where} ORDER BY priority DESC, updated_at DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        results = []
        for row in rows:
            item = _present_candidate(dict(row))
            decision_row = conn.execute(
                "SELECT decision, reason, decided_at, job_id FROM candidate_decisions "
                "WHERE candidate_id=? ORDER BY decided_at DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            item["latest_decision"] = dict(decision_row) if decision_row else None
            results.append(item)
    return results


def get_metrics() -> dict[str, Any]:
    """Compute tracked evaluation metrics.

    Metrics:
    - candidate_count: total active candidates
    - adoption_rate: adopted / total_decided
    - useful_rate: purpose_achieved=1 / outcomes with known purpose
    - rework_rate: outcomes with rework_required=1 / total outcomes
    - avg_actual_minutes: mean actual_minutes from outcomes
    - total_tokens: sum of prompt+completion tokens
    - decisions_by_type: breakdown of decision counts
    """
    with db.get_connection() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM task_candidates WHERE dismissed=0"
        ).fetchone()[0]

        dec_rows = conn.execute(
            "SELECT decision, COUNT(*) as cnt FROM candidate_decisions GROUP BY decision"
        ).fetchall()
        decisions_by_type = {r["decision"]: r["cnt"] for r in dec_rows}
        total_decided = sum(decisions_by_type.values())
        adopted = decisions_by_type.get("adopted", 0)
        adoption_rate = round(adopted / total_decided, 3) if total_decided > 0 else None

        outcome_rows = conn.execute(
            "SELECT purpose_achieved, rework_required, actual_minutes, "
            "prompt_tokens, completion_tokens FROM candidate_outcomes"
        ).fetchall()
        total_outcomes = len(outcome_rows)
        known_purpose = [r for r in outcome_rows if r["purpose_achieved"] is not None]
        useful = sum(1 for r in known_purpose if r["purpose_achieved"] == 1)
        useful_rate = round(useful / len(known_purpose), 3) if known_purpose else None
        rework = sum(1 for r in outcome_rows if r["rework_required"] == 1)
        rework_rate = round(rework / total_outcomes, 3) if total_outcomes > 0 else None
        minutes = [r["actual_minutes"] for r in outcome_rows if r["actual_minutes"] is not None]
        avg_minutes = round(sum(minutes) / len(minutes), 1) if minutes else None
        total_tokens = sum(
            (r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0)
            for r in outcome_rows
        )

    return {
        "candidate_count": total,
        "adoption_rate": adoption_rate,
        "useful_rate": useful_rate,
        "rework_rate": rework_rate,
        "avg_actual_minutes": avg_minutes,
        "total_tokens": total_tokens,
        "total_outcomes": total_outcomes,
        "decisions_by_type": decisions_by_type,
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _validate_source_type(source_type: str) -> None:
    valid = {"issue", "task", "deadline", "failed_job", "manual"}
    if source_type not in valid:
        raise ValueError(f"source_type must be one of {valid}, got {source_type!r}")


def _present_candidate(row: dict[str, Any]) -> dict[str, Any]:
    row["dependencies"] = json.loads(row.pop("dependencies_json", "[]") or "[]")
    row["dismissed"] = bool(row.get("dismissed"))
    return row
