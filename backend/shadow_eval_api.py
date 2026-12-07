"""Read-only shadow evaluation API (#624).

Endpoints:
  GET  /api/shadow-eval/candidates        — list active candidates
  GET  /api/shadow-eval/candidates/{id}   — candidate detail with fitness
  GET  /api/shadow-eval/metrics           — evaluation metrics
  POST /api/shadow-eval/discover          — discover from failed jobs (admin)
  POST /api/shadow-eval/candidates        — add manual candidate (admin)
  POST /api/shadow-eval/candidates/{id}/decision  — record decision (admin)
  POST /api/shadow-eval/candidates/{id}/outcome   — record outcome (admin)
  POST /api/shadow-eval/candidates/{id}/dismiss   — dismiss candidate (admin)
  POST /api/shadow-eval/candidates/{id}/fitness   — recompute fitness (admin)
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ConfigDict

from . import setup_api, shadow_eval

router = APIRouter(
    prefix="/api/shadow-eval",
    tags=["shadow-eval"],
    dependencies=[Depends(setup_api._admin_or_agent_token)],
)

_write_dep = Depends(setup_api._admin)


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------

class CandidateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_type: Literal["issue", "task", "deadline", "failed_job", "manual"] = "manual"
    source_ref: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=400)
    description: str | None = Field(default=None, max_length=4000)
    priority: int = Field(default=50, ge=0, le=100)
    estimated_minutes: int | None = Field(default=None, ge=1, le=100000)
    dependencies: list[str] = Field(default_factory=list, max_length=20)
    completion_criteria: str | None = Field(default=None, max_length=2000)
    freshness_at: str | None = None


class DecisionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["adopted", "skipped", "deferred"]
    reason: str = Field(min_length=1, max_length=2000)
    budget_minutes: int | None = Field(default=None, ge=1, le=100000)
    job_id: str | None = Field(default=None, max_length=200)
    decided_by: Literal["shadow", "user"] = "user"


class OutcomeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=100)
    actual_minutes: int | None = Field(default=None, ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    test_passed: bool | None = None
    diff_lines: int | None = Field(default=None, ge=0)
    has_artifacts: bool = False
    purpose_achieved: bool | None = None
    rework_required: bool = False
    notes: str | None = Field(default=None, max_length=2000)


# ---------------------------------------------------------------------------
# GET endpoints (admin or agent token with coding:read)
# ---------------------------------------------------------------------------

@router.get("/metrics")
def get_metrics() -> Any:
    shadow_eval.ensure_schema()
    return shadow_eval.get_metrics()


@router.get("/candidates")
def list_candidates(
    source_type: str | None = None,
    include_dismissed: bool = False,
    limit: int = 50,
) -> Any:
    shadow_eval.ensure_schema()
    return shadow_eval.get_candidates(
        source_type=source_type,
        include_dismissed=include_dismissed,
        limit=limit,
    )


@router.get("/candidates/{candidate_id}")
def get_candidate(candidate_id: int) -> Any:
    shadow_eval.ensure_schema()
    result = shadow_eval.get_candidate(candidate_id)
    if result is None:
        raise HTTPException(status_code=404, detail="候補が見つかりません")
    return result


# ---------------------------------------------------------------------------
# POST endpoints (admin only)
# ---------------------------------------------------------------------------

@router.post("/discover", dependencies=[_write_dep])
def discover_candidates() -> Any:
    shadow_eval.ensure_schema()
    ids = shadow_eval.discover_from_failed_jobs(limit=20)
    return {"discovered": len(ids), "candidate_ids": ids}


@router.post("/candidates", dependencies=[_write_dep])
def create_candidate(body: CandidateCreate) -> Any:
    shadow_eval.ensure_schema()
    cid = shadow_eval.upsert_candidate(
        source_type=body.source_type,
        source_ref=body.source_ref,
        title=body.title,
        description=body.description,
        priority=body.priority,
        estimated_minutes=body.estimated_minutes,
        dependencies=body.dependencies,
        completion_criteria=body.completion_criteria,
        freshness_at=body.freshness_at,
    )
    return shadow_eval.get_candidate(cid)


@router.post("/candidates/{candidate_id}/fitness", dependencies=[_write_dep])
def recompute_fitness(candidate_id: int) -> Any:
    shadow_eval.ensure_schema()
    _require_candidate(candidate_id)
    return shadow_eval.compute_fitness(candidate_id)


@router.post("/candidates/{candidate_id}/decision", dependencies=[_write_dep])
def record_decision(candidate_id: int, body: DecisionCreate) -> Any:
    shadow_eval.ensure_schema()
    _require_candidate(candidate_id)
    did = shadow_eval.record_decision(
        candidate_id,
        decision=body.decision,
        reason=body.reason,
        budget_minutes=body.budget_minutes,
        job_id=body.job_id,
        decided_by=body.decided_by,
    )
    return {"decision_id": did, "candidate_id": candidate_id, "decision": body.decision}


@router.post("/candidates/{candidate_id}/outcome", dependencies=[_write_dep])
def record_outcome(candidate_id: int, body: OutcomeCreate) -> Any:
    shadow_eval.ensure_schema()
    _require_candidate(candidate_id)
    oid = shadow_eval.record_outcome(
        candidate_id,
        job_id=body.job_id,
        provider=body.provider,
        actual_minutes=body.actual_minutes,
        prompt_tokens=body.prompt_tokens,
        completion_tokens=body.completion_tokens,
        test_passed=body.test_passed,
        diff_lines=body.diff_lines,
        has_artifacts=body.has_artifacts,
        purpose_achieved=body.purpose_achieved,
        rework_required=body.rework_required,
        notes=body.notes,
    )
    return {"outcome_id": oid, "candidate_id": candidate_id}


@router.post("/candidates/{candidate_id}/dismiss", dependencies=[_write_dep])
def dismiss_candidate(candidate_id: int) -> Any:
    shadow_eval.ensure_schema()
    _require_candidate(candidate_id)
    shadow_eval.dismiss_candidate(candidate_id)
    return {"candidate_id": candidate_id, "dismissed": True}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_candidate(candidate_id: int) -> None:
    result = shadow_eval.get_candidate(candidate_id)
    if result is None:
        raise HTTPException(status_code=404, detail="候補が見つかりません")
