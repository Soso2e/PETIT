"""Authenticated Web entrypoints for approved local coding jobs."""
import asyncio
import json
import time
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ConfigDict
import os
from pathlib import Path
import subprocess
from typing import Literal

from . import coding_jobs as jobs, setup_store as settings, setup_api, db, development_models, development_pc, development_threads
from . import usage_window_start

# Admin session, or an external agent token whose scope covers the request
# (#597: the plain _admin dependency also rejected scoped coding:read tokens
# that the middleware had already let through). Write endpoints keep their
# own _same_origin dependencies and stay unreachable for tokens, whose
# writes go through the Tool path instead.
router = APIRouter(prefix="/api/coding", tags=["coding"], dependencies=[Depends(setup_api._admin_or_agent_token)])


class Repositories(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(max_length=64)


class Repository(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1000)


class RepositoryExtra(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(min_length=1, max_length=1000)
    path: str = Field(min_length=1, max_length=1000)


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=200)
    repository: str = Field(min_length=1, max_length=1000)
    goal: str = Field(min_length=1, max_length=8000)
    provider: Literal["codex", "antigravity_cli", "claude_code"]
    base_commit: str | None = Field(default=None, pattern="^[0-9a-f]{40,64}$")
    task_id: int | None = None
    project_id: str | None = Field(default=None, max_length=200)


class DevelopmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=200)
    repository: str = Field(default="", max_length=1000)
    goal: str = Field(min_length=1, max_length=8000)
    model_key: Literal["auto", "claude_opus", "claude_sonnet", "codex_sol", "antigravity_helium", "antigravity_neon", "antigravity_hydrogen"] = "auto"
    effort: Literal["low", "medium", "high"] | None = None
    lightweight: bool = False
    thread_id: str | None = Field(default=None, min_length=1, max_length=200)


class DevelopThreadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: str | None = Field(default=None, min_length=1, max_length=200)
    repository: str = Field(default="", max_length=1000)
    title: str = Field(default="", max_length=160)


class DevelopThreadAttach(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(min_length=1, max_length=1000)


class DevelopThreadUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, max_length=160)
    triage_status: Literal["active", "completed", "review_later"] | None = None


class JobGoalUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: str = Field(min_length=1, max_length=8000)


class JobCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=1000)


def call(function, *args, **kwargs):
    try:return function(*args, **kwargs)
    except jobs.JobConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(400, str(exc) if isinstance(exc, ValueError) else "リポジトリまたは保存場所へアクセスできません。") from None


@router.get("/config")
def config():
    jobs.ensure_schema()
    return {"repositories": jobs.roots(), "providers": ["codex", "antigravity_cli", "claude_code"],
            "models": [{"key": key, "label": value[2]} for key, value in development_models.MODELS.items()]}


@router.put("/config", dependencies=[Depends(setup_api._same_origin)])
def configure(payload: Repositories):
    paths = [_folder(path) for path in payload.paths]
    if len(paths) != len({os.path.normcase(path) for path in paths}):
        raise HTTPException(400, "フォルダが重複しています。")
    with settings._guard():
        settings.update({"coding_roots": paths})
    return config()


def _folder(value):
    path = Path(value)
    if not path.is_absolute():
        raise HTTPException(400, "サーバーPC上の絶対パスを指定してください。")
    path = call(jobs.project_workspaces._safe_root, path)
    call(development_pc.host_path, str(path), directory=True)
    return str(path)


@router.post("/config/root", dependencies=[Depends(setup_api._same_origin)])
def add_folder(payload: Repository):
    path = _folder(payload.path)
    with settings._guard():
        paths = settings.load()["coding_roots"]
        if os.path.normcase(path) not in {os.path.normcase(item) for item in paths}:
            if len(paths) >= 64:
                raise HTTPException(400, "設定から登録できるフォルダは64件までです。")
            settings.update({"coding_roots": [*paths, path]})
    return config()


@router.delete("/config/root", dependencies=[Depends(setup_api._same_origin)])
def remove_folder(payload: Repository):
    key = os.path.normcase(str(Path(payload.path).absolute()))
    with settings._guard():
        data = settings.load()
        paths = [p for p in data["coding_roots"] if os.path.normcase(str(Path(p).absolute())) != key]
        extras = {
            repo: items
            for repo, items in (data.get("coding_root_extras") or {}).items()
            if os.path.normcase(str(Path(repo).absolute())) != key
        }
        settings.update({"coding_roots": paths, "coding_root_extras": extras})
    return config()


@router.post("/config/root/extra", dependencies=[Depends(setup_api._same_origin)])
def add_extra_folder(payload: RepositoryExtra):
    repo_path = str(call(jobs.require_repository, payload.repository))
    extra_path = _folder(payload.path)
    if os.path.normcase(extra_path) == os.path.normcase(repo_path):
        raise HTTPException(400, "リポジトリ自身は追加フォルダに指定できません。")
    repo_key = os.path.normcase(repo_path)
    extra_key = os.path.normcase(extra_path)
    with settings._guard():
        raw_extras = dict(settings.load().get("coding_root_extras") or {})
        existing_key = next(
            (k for k in raw_extras if os.path.normcase(str(Path(k).expanduser().absolute())) == repo_key),
            repo_path,
        )
        items = list(raw_extras.get(existing_key) or [])
        if extra_key not in {os.path.normcase(str(Path(item).expanduser().absolute())) for item in items}:
            if len(items) >= 16:
                raise HTTPException(400, "1つのリポジトリに追加できるフォルダは16件までです。")
            items.append(extra_path)
        raw_extras[existing_key] = items
        settings.update({"coding_root_extras": raw_extras})
    return config()


@router.delete("/config/root/extra", dependencies=[Depends(setup_api._same_origin)])
def remove_extra_folder(payload: RepositoryExtra):
    repo_key = os.path.normcase(str(Path(payload.repository).expanduser().absolute()))
    extra_key = os.path.normcase(str(Path(payload.path).expanduser().absolute()))
    with settings._guard():
        raw_extras = dict(settings.load().get("coding_root_extras") or {})
        updated = {}
        for k, items in raw_extras.items():
            if os.path.normcase(str(Path(k).expanduser().absolute())) == repo_key:
                kept = [p for p in (items or []) if os.path.normcase(str(Path(p).expanduser().absolute())) != extra_key]
                if kept:
                    updated[k] = kept
            else:
                updated[k] = items
        settings.update({"coding_root_extras": updated})
    return config()


@router.get("/usage")
def usage():
    jobs.ensure_schema()
    quotas = development_models.usage()
    return {"models": quotas, "providers": development_models.provider_usage(quotas)}


@router.post("/usage/start-idle-windows", status_code=202,
             dependencies=[Depends(setup_api._admin), Depends(setup_api._same_origin)])
def start_idle_usage_windows(background_tasks: BackgroundTasks):
    background_tasks.add_task(usage_window_start.run)
    return {"accepted": True}


@router.get("/activity")
def activity(limit: int = 30):
    """Authenticated, read-only status list; never creates coding jobs."""
    return jobs.activity_summary(limit)


@router.get("/stats/day")
def day_stats(date: str | None = None):
    """Return daily submitted coding job count and execution time (JST)."""
    return call(development_threads.day_stats, date)


@router.get("/workspaces")
def workspaces():
    return {"repositories": call(development_threads.repositories)}


@router.get("/threads")
def threads(repository: str | None = None):
    return {"threads": call(development_threads.list_threads, repository)}


@router.post("/threads", dependencies=[Depends(setup_api._same_origin)])
def create_thread(payload: DevelopThreadCreate):
    return call(development_threads.create, **payload.model_dump())


@router.get("/threads/{thread_id}")
def thread_detail(thread_id: str):
    return call(development_threads.detail, thread_id)


@router.get("/threads/{thread_id}/revision")
def thread_revision(thread_id: str):
    return call(development_threads.revision, thread_id)


@router.patch("/threads/{thread_id}", dependencies=[Depends(setup_api._same_origin)])
def update_thread(thread_id: str, payload: DevelopThreadUpdate):
    return call(development_threads.update, thread_id, **payload.model_dump())


@router.delete("/threads/{thread_id}", dependencies=[Depends(setup_api._same_origin)])
def delete_thread(thread_id: str):
    return call(development_threads.delete, thread_id)


@router.post("/threads/{thread_id}/repository", dependencies=[Depends(setup_api._same_origin)])
def attach_thread(thread_id: str, payload: DevelopThreadAttach):
    return call(development_threads.attach_repository, thread_id, payload.repository)


@router.get("/jobs")
def listing(thread_id: str | None = None):return {"jobs": jobs.list_jobs(thread_id)}


@router.post("/jobs", dependencies=[Depends(setup_api._same_origin)])
def propose(payload: Proposal):
    return call(jobs.create, **payload.model_dump())


@router.post("/jobs/start", dependencies=[Depends(setup_api._same_origin)])
def start(payload: DevelopmentRequest):
    if payload.thread_id:
        call(development_threads.verify, payload.thread_id, payload.repository)
    return call(jobs.create_development, **payload.model_dump(), direct=True)


@router.get("/jobs/{job_id}")
def detail(job_id: str):return call(jobs.get, job_id)


@router.get("/jobs/{job_id}/stream")
async def stream(job_id: str, request: Request):
    from . import coding_stream
    initial = await asyncio.to_thread(jobs.progress_snapshot, job_id)
    if initial is None:
        raise HTTPException(404, "開発ジョブが見つかりません。")

    async def events():
        snapshot = initial
        previous_status = None
        last_phase = None
        cursor = 0
        draft_cursor = 0
        last_sent = time.monotonic()
        yield "retry: 3000\n\n"
        while not await request.is_disconnected():
            if snapshot is None:
                return
            status, changes = snapshot
            for seq, phase in changes or ([(cursor, None)] if status != previous_status else []):
                cursor = seq
                if phase:
                    last_phase = phase
                data = json.dumps({"status": status, "phase": phase}, ensure_ascii=False)
                yield f"event: progress\ndata: {data}\n\n"
                last_sent = time.monotonic()
            draft_snap = coding_stream.snapshot(job_id)
            if draft_snap["seq"] != draft_cursor:
                draft_cursor = draft_snap["seq"]
                payload = json.dumps({
                    "status": status,
                    "phase": last_phase,
                    "tool": draft_snap["tool"],
                    "draft": draft_snap["draft"],
                    "thought": draft_snap["thought"],
                    "activity": draft_snap["activity"],
                }, ensure_ascii=False)
                yield f"event: draft\ndata: {payload}\n\n"
                last_sent = time.monotonic()
            if status not in {"queued", "running", "merging"}:
                return
            previous_status = status
            if time.monotonic() - last_sent > 15:
                yield ": keepalive\n\n"
                last_sent = time.monotonic()
            await asyncio.sleep(0.15)
            snapshot = await asyncio.to_thread(jobs.progress_snapshot, job_id, cursor)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/jobs/{job_id}/approve", dependencies=[Depends(setup_api._same_origin)])
def approve(job_id: str):return call(jobs.approve, job_id)


@router.post("/jobs/{job_id}/cancel", dependencies=[Depends(setup_api._same_origin)])
def cancel(job_id: str):return call(jobs.cancel, job_id)


@router.patch("/jobs/{job_id}", dependencies=[Depends(setup_api._same_origin)])
def update_job(job_id: str, body: JobGoalUpdate):
    return call(jobs.update_goal, job_id, body.goal)


@router.post("/jobs/{job_id}/actions/{action_id}/{decision}", dependencies=[Depends(setup_api._same_origin)])
def resolve_action(job_id: str, action_id: str, decision: Literal["approve", "approve_always", "reject"]):
    return call(
        development_pc.resolve,
        call(jobs.get, job_id),
        action_id,
        decision in {"approve", "approve_always"},
        remember=decision == "approve_always",
    )


@router.get("/config/pc-whitelist")
def get_pc_whitelist():
    return development_pc.list_whitelist()


@router.delete("/config/pc-whitelist", dependencies=[Depends(setup_api._same_origin)])
def delete_pc_whitelist(signature: str):
    return {"user_whitelist": development_pc.remove_from_whitelist(signature)}


@router.get("/jobs/{job_id}/actions/{action_id}/preview")
def preview_action(job_id: str, action_id: str):
    return call(development_pc.preview, call(jobs.get, job_id), action_id)


def _diff_entry(name, text, untracked=False):
    """Per-file summary for the review list: status and line counts, diff body on demand in the UI."""
    lines = text.splitlines()
    if untracked:
        body = lines[1:-1] if lines[-1:] == [""] else lines[1:]
        status, additions, deletions = "added", len(body), 0
    else:
        status = ("added" if any(line.startswith("new file mode") for line in lines[:6])
                  else "deleted" if any(line.startswith("deleted file mode") for line in lines[:6]) else "modified")
        additions = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
        deletions = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    binary = any(line.startswith("Binary files ") for line in lines[:8])
    return {"path": name, "status": status, "additions": additions, "deletions": deletions,
            "binary": binary, "diff": text, "truncated": False}


def _diff_base(job):
    return job["base_commit"] if job.get("mode") == "git" else "HEAD"


def _visible_change_path(workspace, name):
    try:
        return jobs.path_for(workspace, name)
    except (ValueError, OSError):
        return None


def _git_changes(workspace, base):
    args = ("--no-renames", "--no-ext-diff", "--no-textconv", "-z", base)
    status_parts = iter(jobs.git(workspace, "diff", "--name-status", *args).removesuffix("\0").split("\0"))
    statuses = {name: status for status, name in zip(status_parts, status_parts)}
    stats = {}
    for row in jobs.git(workspace, "diff", "--numstat", *args).split("\0"):
        if row:
            added, deleted, name = row.split("\t", 2)
            stats[name] = (added, deleted)
    untracked = jobs.git(workspace, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    entries = []
    for name in sorted(set(statuses) | (set(untracked) - {""})):
        if _visible_change_path(workspace, name) is None:
            continue
        added, deleted = stats.get(name, ("", ""))
        entries.append({
            "path": name,
            "status": {"A": "added", "D": "deleted"}.get(statuses.get(name, "A"), "modified"),
            "additions": int(added) if added.isdecimal() else None,
            "deletions": int(deleted) if deleted.isdecimal() else None,
            "binary": added == "-",
            "has_diff": True,
        })
    return entries


def _scratch_files(workspace):
    from itertools import islice

    root = Path(workspace)
    for path in islice(root.rglob("*"), 1000):
        relative = path.relative_to(root)
        if relative.parts[0] != ".petit-proposals" and path.is_file():
            yield str(relative)


@router.get("/jobs/{job_id}/changes")
def changes(job_id: str):
    job = call(jobs.get, job_id)
    workspace = job["workspace"]
    if not workspace:
        return {"entries": []}
    if job.get("mode") == "pc":
        return {"entries": [
            {"path": name, "status": "file", "additions": None, "deletions": None,
             "binary": False, "has_diff": False}
            for name in _scratch_files(workspace) if _visible_change_path(workspace, name) is not None
        ]}
    return {"entries": call(_git_changes, workspace, _diff_base(job))}


def _read_git_diff(workspace, base, name, path):
    tracked = jobs.git(workspace, "--literal-pathspecs", "ls-files", "--", name).strip()
    untracked = not (tracked or not path.exists())
    if not untracked:
        return jobs.git(workspace, "--literal-pathspecs", "diff", "--no-renames",
                        "--no-ext-diff", "--no-textconv", base, "--", name), False, False
    with path.open("rb") as source:
        content = source.read(50001)
    text = content[:50000].decode("utf-8", "replace")
    return "New file: " + name + "\n" + text + "\n", True, len(content) > 50000


@router.get("/jobs/{job_id}/changes/file")
def file_diff(job_id: str, path: str):
    job = call(jobs.get, job_id)
    workspace = job["workspace"]
    if not workspace or job.get("mode") == "pc":
        raise HTTPException(404, "表示できる差分がありません。")
    base = _diff_base(job)
    target = _visible_change_path(workspace, path)
    if target is None:
        raise HTTPException(404, "変更ファイルが見つかりません。")
    changed = call(jobs.git, workspace, "--literal-pathspecs", "diff",
                   "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z", base, "--", path)
    if path not in changed.split("\0"):
        untracked = call(jobs.git, workspace, "--literal-pathspecs", "ls-files",
                         "--others", "--exclude-standard", "-z", "--", path)
        if path not in untracked.split("\0"):
            raise HTTPException(404, "変更ファイルが見つかりません。")
    piece, untracked, clipped = call(_read_git_diff, workspace, base, path, target)
    entry = _diff_entry(path, piece, untracked)
    entry.update(diff=piece[:100000], truncated=clipped or len(piece) > 100000)
    return entry


@router.get("/jobs/{job_id}/diff")
def diff(job_id: str):
    job = call(jobs.get, job_id)
    if not job["workspace"]:return {"files": [], "diff": "", "truncated": False, "entries": []}
    if job.get("mode") == "pc":
        files = list(_scratch_files(job["workspace"]))
        entries = [{"path": name, "status": "file", "additions": None, "deletions": None,
                    "binary": False, "diff": "", "truncated": False} for name in files]
        return {"files": files, "diff": "", "truncated": False, "entries": entries}
    base = _diff_base(job)
    changed = call(jobs.changed, job["workspace"], base)
    pieces = []
    visible_files = []
    entries = []
    budget = 100000
    for name in changed:
        try:
            path = jobs.path_for(job["workspace"], name)
        except (ValueError, OSError):
            continue
        visible_files.append(name)
        piece, untracked, _ = call(_read_git_diff, job["workspace"], base, name, path)
        pieces.append(piece)
        entry = _diff_entry(name, piece, untracked)
        # Counts cover the whole file; only the body shown in the list shares the response budget.
        if len(piece) > budget:
            entry.update(diff=piece[:budget], truncated=True)
        budget -= len(entry["diff"])
        entries.append(entry)
    text = "\n".join(pieces)
    return {"files": visible_files, "diff": text[:100000], "truncated": len(text) > 100000, "entries": entries}


class JobPreReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=4000)
    action: Literal["close_ok", "needs_decision"]


@router.post("/jobs/{job_id}/pre-review", dependencies=[Depends(setup_api._same_origin_or_agent_token)])
def pre_review(job_id: str, request: Request, payload: JobPreReviewRequest):
    record = setup_api._agent_token_record(request)
    reviewer = f"agent:{record['agent_name']}" if record else "admin"
    if record is not None:
        request.state.agent_audit_detail = f"pre_review_job={job_id}"
    return call(jobs.save_pre_review, job_id, summary=payload.summary, action=payload.action, reviewer=reviewer)


@router.post("/jobs/{job_id}/complete", dependencies=[Depends(setup_api._same_origin_or_agent_token)])
def complete(job_id: str, request: Request, payload: JobCompleteRequest | None = None):
    record = setup_api._agent_token_record(request)
    reviewed_by = f"agent:{record['agent_name']}" if record else "admin"
    reason = payload.reason if payload else ""
    if record is not None:
        request.state.agent_audit_detail = f"complete_job={job_id}"
    return call(jobs.complete_job, job_id, reason=reason, reviewed_by=reviewed_by)


@router.post("/jobs/{job_id}/sync-pr", dependencies=[Depends(setup_api._same_origin_or_agent_token)])
def sync_pr(job_id: str):
    return call(jobs.sync_job_pr, job_id)


@router.post("/jobs/sync-prs", dependencies=[Depends(setup_api._same_origin_or_agent_token)])
def sync_prs():
    return {"transitioned": jobs.sync_merged_prs()}


@router.post("/jobs/{job_id}/merge", dependencies=[Depends(setup_api._same_origin)])
def merge(job_id: str):
    return call(jobs.start_merge_after_ci, job_id)
