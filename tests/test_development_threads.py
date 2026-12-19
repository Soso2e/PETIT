"""Develop workspace contract: synthetic repositories/CLI only."""
from backend import coding_jobs, db
from tests.test_coding_jobs import repository, client, development_quota
from tests.test_setup_integrations import isolated, admin


def test_repo_workspace_threads_and_direct_job_link(repository, client, development_quota, monkeypatch):
    assert client.get("/api/coding/threads").status_code == 401
    assert client.get("/api/coding/threads/dev-thread-1/revision").status_code == 401
    admin(client)
    root = str(repository)

    # Explicit thread IDs make retries safe, without orphaning duplicate threads.
    payload = {"thread_id": "dev-thread-1", "repository": root, "title": "AI統合を改善"}
    first = client.post("/api/coding/threads", json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["repository"] == root
    repeat = client.post("/api/coding/threads", json=payload)
    assert repeat.status_code == 200
    assert repeat.json()["thread_id"] == first.json()["thread_id"]

    created = client.post("/api/coding/jobs/start", json={
        "thread_id": "dev-thread-1", "request_id": "dev-request-1",
        "repository": root, "goal": "Repoのテストを修正", "model_key": "codex_sol"
    })
    assert created.status_code == 200, created.text
    job = created.json()
    assert job["status"] == "queued"

    thread = client.get("/api/coding/threads/dev-thread-1").json()
    assert thread["title"] == "AI統合を改善"
    assert [item["id"] for item in thread["jobs"]] == [job["id"]]
    assert thread["jobs"][0]["goal"] == "Repoのテストを修正"

    revision_route = "/api/coding/threads/dev-thread-1/revision"
    with monkeypatch.context() as patch:
        def unexpected_history(*args, **kwargs):
            raise AssertionError("revision must not load job history")

        patch.setattr(coding_jobs, "list_jobs", unexpected_history)
        assert client.get(revision_route).json() == {"revision": thread["revision"]}
        with db.get_connection() as connection:
            connection.execute("UPDATE coding_jobs SET status='running' WHERE id=?", (job["id"],))
        assert client.get(revision_route).json()["revision"] != thread["revision"]

    rows = client.get("/api/coding/threads", params={"repository": root}).json()["threads"]
    assert len(rows) == 1
    assert rows[0]["latest_job"]["provider"] == "codex"
    assert rows[0]["latest_job"]["latest_message"] == "Repoのテストを修正"

    workspace = client.get("/api/coding/workspaces").json()["repositories"]
    assert len(workspace) == 1
    assert workspace[0]["path"] == root
    assert workspace[0]["thread_count"] == 1
    assert workspace[0]["latest_job"]["id"] == job["id"]
    assert workspace[0]["mode"] == "git"


def test_repositoryless_thread_attach_and_cross_repo_guard(repository, client, development_quota, tmp_path):
    admin(client)
    root = str(repository)
    outside = tmp_path / "other"
    outside.mkdir()
    # Unregistered repo is never silently accepted as a workspace.
    assert client.post("/api/coding/threads", json={
        "thread_id": "illegal", "repository": str(outside), "title": "NG"
    }).status_code == 400

    thread = client.post("/api/coding/threads", json={
        "thread_id": "new-work", "repository": "", "title": "小さな試作"
    }).json()
    assert thread["repository"] == ""
    first = client.post("/api/coding/jobs/start", json={
        "thread_id": "new-work", "request_id": "work-1", "repository": "",
        "goal": "PCを調査", "model_key": "codex_sol"
    })
    assert first.status_code == 200, first.text
    assert client.get("/api/coding/threads", params={"repository": ""}).json()["threads"][0]["thread_id"] == "new-work"

    # A bound thread cannot be used to write a job for a different repository.
    assert client.post("/api/coding/jobs/start", json={
        "thread_id": "new-work", "request_id": "work-bad", "repository": root,
        "goal": "意図しない領域", "model_key": "codex_sol"
    }).status_code == 400

    bound = client.post("/api/coding/threads/new-work/repository", json={"repository": root})
    assert bound.status_code == 200, bound.text
    assert bound.json()["repository"] == root
    second = client.post("/api/coding/jobs/start", json={
        "thread_id": "new-work", "request_id": "work-2", "repository": root,
        "goal": "Gitの処理を直す", "model_key": "codex_sol"
    })
    assert second.status_code == 200, second.text
    jobs = client.get("/api/coding/threads/new-work").json()["jobs"]
    assert [item["repository"] for item in jobs] == ["", root]
    assert client.post("/api/coding/threads/new-work/repository", json={"repository": str(outside)}).status_code == 400


def test_legacy_jobs_remain_unassigned(repository, client, development_quota):
    admin(client)
    old = client.post("/api/coding/jobs/start", json={
        "request_id": "legacy", "repository": str(repository), "goal": "古い依頼",
        "model_key": "codex_sol"
    })
    assert old.status_code == 200
    assert client.get("/api/coding/threads", params={"repository": str(repository)}).json()["threads"] == []
    assert len(client.get("/api/coding/jobs").json()["jobs"]) == 1


def test_cli_receives_only_same_thread_handoff_and_no_unmerged_checkout_claim(repository, client, development_quota):
    admin(client)
    root = str(repository)
    for thread_id in ("handoff", "unrelated"):
        response = client.post("/api/coding/threads", json={
            "thread_id": thread_id, "repository": root, "title": thread_id
        })
        assert response.status_code == 200

    def submit(thread_id, request_id, goal):
        response = client.post("/api/coding/jobs/start", json={
            "thread_id": thread_id, "request_id": request_id,
            "repository": root, "goal": goal, "model_key": "codex_sol"
        })
        assert response.status_code == 200, response.text
        return response.json()

    prior = submit("handoff", "handoff-first", "1回目の依頼")
    other = submit("unrelated", "other-first", "OTHER_THREAD_SECRET_MARKER")
    with db.get_connection() as connection:
        connection.execute("UPDATE coding_jobs SET summary='変更案を作成した' WHERE id=?", (prior["id"],))
        connection.execute("UPDATE coding_jobs SET summary='UNRELATED_SUMMARY_SENTINEL' WHERE id=?", (other["id"],))

    next_job = submit("handoff", "handoff-second", "前回の続き")
    handoff = coding_jobs.development_context(coding_jobs.get(next_job["id"]))
    assert "1回目の依頼" in handoff and "変更案を作成した" in handoff
    assert "前回の続き" in handoff and "未統合変更" in handoff
    assert "OTHER_THREAD_SECRET_MARKER" not in handoff
    assert "UNRELATED_SUMMARY_SENTINEL" not in handoff


def test_chat_originated_job_surfaces_in_develop_threads(repository, client, development_quota):
    admin(client)
    from backend import conversation_store, development_threads
    root = str(repository)

    # Simulate normal chat thread (source: "desktop")
    conversation_store.create_thread("chat-thread-1", source="desktop", title="")

    # Create development job originating from chat
    job = coding_jobs.create_development(
        "chat-req-1", root, "Notion競合調査ジョブ", "codex_sol",
        thread_id="chat-thread-1", turn_id="turn-1"
    )
    assert job["id"]

    # Thread should be projected into develop threads
    threads = development_threads.list_threads(repository=root)
    assert any(t["thread_id"] == "chat-thread-1" for t in threads)
    target = next(t for t in threads if t["thread_id"] == "chat-thread-1")
    assert target["title"] == "Notion競合調査ジョブ"
    assert target["latest_job"]["id"] == job["id"]


def test_sync_chat_threads_backfills_unprojected_jobs(repository, client, development_quota):
    admin(client)
    from backend import conversation_store, development_threads
    root = str(repository)

    conversation_store.create_thread("legacy-chat-thread", source="web", title="")
    job = coding_jobs.create_development(
        "legacy-req-1", "", "PC全体のTurfLab調査ジョブ", "codex_sol",
        thread_id="legacy-chat-thread", turn_id="legacy-turn-1"
    )
    assert job["id"]

    # Deliberately remove develop projection to simulate pre-existing un-backfilled state
    with db.write_transaction() as connection:
        connection.execute("DELETE FROM coding_develop_threads WHERE thread_id='legacy-chat-thread'")

    # list_threads should automatically backfill via sync_chat_threads
    loose = development_threads.list_threads(repository="")
    assert any(t["thread_id"] == "legacy-chat-thread" for t in loose)
    target = next(t for t in loose if t["thread_id"] == "legacy-chat-thread")
    assert "TurfLab" in target["title"]


def test_register_conversation_thread_safe_with_unregistered_repo(client):
    admin(client)
    from backend import conversation_store, development_threads
    conversation_store.create_thread("unregistered-repo-thread", source="web", title="")

    # Passing invalid repository path should not raise, but fallback safely
    row = development_threads.register_conversation_thread(
        "unregistered-repo-thread",
        "C:\\NonExistent\\Arbitrary\\Path",
        title="安全な登録テスト"
    )
    assert row["thread_id"] == "unregistered-repo-thread"
    assert row["repository"] == ""


def test_jobs_create_with_thread_id_surfaces_in_develop(repository, client, monkeypatch):
    admin(client)
    from backend import conversation_store, development_threads, setup_store
    root = str(repository)

    # Allow codex
    cfg = setup_store.load()
    cfg.setdefault("brain", {})["permitted_models"] = ["codex"]
    setup_store.save(cfg)
    monkeypatch.setattr("backend.brain_priority.target", lambda p: {"configured": True, "model": "test-model"})

    conversation_store.create_thread("delegate-thread-1", source="web", title="")
    res = coding_jobs.create(
        "delegate-req-1", root, "直接委譲された開発ジョブ", "codex",
        approved=True, thread_id="delegate-thread-1", turn_id="turn-del-1"
    )
    assert res["job_id"]

    threads = development_threads.list_threads(repository=root)
    assert any(t["thread_id"] == "delegate-thread-1" for t in threads)
    target = next(t for t in threads if t["thread_id"] == "delegate-thread-1")
    assert target["title"] == "直接委譲された開発ジョブ"


def test_stale_threads_archived_after_30_days_keeping_jobs_and_chat(repository, client, development_quota):
    from datetime import datetime, timedelta, timezone
    from backend import conversation_store, development_threads

    admin(client)
    root = str(repository)
    now = datetime.now(timezone.utc)
    old_40d = (now - timedelta(days=40)).isoformat(timespec="seconds")
    old_31d = (now - timedelta(days=31)).isoformat(timespec="seconds")
    recent_5d = (now - timedelta(days=5)).isoformat(timespec="seconds")

    # 1. 古い完了ジョブのみを持つスレッド (31日前) -> 非表示対象
    conversation_store.create_thread("stale-chat-thread", source="web", title="")
    stale_job = coding_jobs.create_development(
        "stale-req-1", root, "古い完了ジョブ", "codex_sol",
        thread_id="stale-chat-thread", turn_id="stale-turn-1"
    )
    # 2. スレッド作成は40日前だが最新ジョブが5日前のスレッド -> 残る
    client.post("/api/coding/threads", json={"thread_id": "active-recent", "repository": root, "title": "継続中"})
    recent_job = coding_jobs.create_development(
        "recent-req-1", root, "最近のジョブ", "codex_sol",
        thread_id="active-recent", turn_id="recent-turn-1"
    )
    # 3. 40日前だが未完了(queued)ジョブを持つスレッド -> 残る
    client.post("/api/coding/threads", json={"thread_id": "active-queued", "repository": root, "title": "待機中"})
    queued_job = coding_jobs.create_development(
        "queued-req-1", root, "実行待ちジョブ", "codex_sol",
        thread_id="active-queued", turn_id="queued-turn-1"
    )
    # 4. ジョブなしで作成日時が31日前のスレッド -> 非表示対象
    client.post("/api/coding/threads", json={"thread_id": "stale-empty", "repository": root, "title": "空の古いスレッド"})

    with db.write_transaction() as connection:
        connection.execute(
            "UPDATE coding_develop_threads SET created_at=? WHERE thread_id=?",
            (old_40d, "stale-chat-thread"),
        )
        connection.execute(
            "UPDATE coding_jobs SET status='completed', created_at=?, updated_at=? WHERE id=?",
            (old_31d, old_31d, stale_job["id"]),
        )
        connection.execute(
            "UPDATE coding_develop_threads SET created_at=? WHERE thread_id=?",
            (old_40d, "active-recent"),
        )
        connection.execute(
            "UPDATE coding_jobs SET status='completed', created_at=?, updated_at=? WHERE id=?",
            (recent_5d, recent_5d, recent_job["id"]),
        )
        connection.execute(
            "UPDATE coding_develop_threads SET created_at=? WHERE thread_id=?",
            (old_40d, "active-queued"),
        )
        connection.execute(
            "UPDATE coding_jobs SET status='queued', created_at=?, updated_at=? WHERE id=?",
            (old_40d, old_40d, queued_job["id"]),
        )
        connection.execute(
            "UPDATE coding_develop_threads SET created_at=? WHERE thread_id=?",
            (old_31d, "stale-empty"),
        )

    # list_threads / workspaces の thread_count から古いスレッドのみ除外される
    visible_ids = {t["thread_id"] for t in client.get("/api/coding/threads", params={"repository": root}).json()["threads"]}
    assert visible_ids == {"active-recent", "active-queued"}
    workspace = client.get("/api/coding/workspaces").json()["repositories"][0]
    assert workspace["thread_count"] == 2

    # sync_chat_threads を再実行してもアーカイブ済みスレッドは復活しない
    development_threads.sync_chat_threads()
    visible_after_sync = {t["thread_id"] for t in development_threads.list_threads(repository=root)}
    assert visible_after_sync == {"active-recent", "active-queued"}

    # ジョブ記録と通常会話スレッド自体は DB に残っている
    all_job_ids = {j["id"] for j in client.get("/api/coding/jobs").json()["jobs"]}
    assert stale_job["id"] in all_job_ids
    with db.get_connection() as connection:
        assert connection.execute("SELECT 1 FROM threads WHERE id='stale-chat-thread'").fetchone() is not None

    # 同じスレッドで新規開発ジョブが登録された場合は再表示される
    coding_jobs.create_development(
        "reopen-req-1", root, "再活動ジョブ", "codex_sol",
        thread_id="stale-chat-thread", turn_id="reopen-turn-1"
    )
    visible_reopened = {t["thread_id"] for t in development_threads.list_threads(repository=root)}
    assert "stale-chat-thread" in visible_reopened


def test_thread_triage_rename_and_delete(repository, client, development_quota):
    from backend import development_threads
    admin(client)
    root = str(repository)
    for tid, title in [("t-active", "通常"), ("t-later", "確認予定"), ("t-done", "完了予定")]:
        res = client.post("/api/coding/threads", json={"thread_id": tid, "repository": root, "title": title})
        assert res.status_code == 200
        assert res.json()["triage_status"] == "active"

    # triage_status とタイトル変更
    later = client.patch("/api/coding/threads/t-later", json={"triage_status": "review_later", "title": "あとで確認する件"})
    assert later.status_code == 200, later.text
    assert later.json()["triage_status"] == "review_later"
    assert later.json()["title"] == "あとで確認する件"

    done = client.patch("/api/coding/threads/t-done", json={"triage_status": "completed"})
    assert done.status_code == 200, done.text
    assert done.json()["triage_status"] == "completed"

    # 不正な状態は拒否される
    assert client.patch("/api/coding/threads/t-active", json={"triage_status": "unknown"}).status_code == 422

    # review_later が先頭、active が中間、completed が末尾に並ぶ
    ordered = [t["thread_id"] for t in client.get("/api/coding/threads", params={"repository": root}).json()["threads"]]
    assert ordered == ["t-later", "t-active", "t-done"]

    # 削除すると一覧と thread_count から外れ、sync_chat_threads でも復活しない
    deleted = client.delete("/api/coding/threads/t-done")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"ok": True, "thread_id": "t-done"}

    after_delete = [t["thread_id"] for t in client.get("/api/coding/threads", params={"repository": root}).json()["threads"]]
    assert after_delete == ["t-later", "t-active"]
    assert client.get("/api/coding/threads/t-done").status_code == 400
    assert client.get("/api/coding/workspaces").json()["repositories"][0]["thread_count"] == 2

    development_threads.sync_chat_threads()
    after_sync = [t["thread_id"] for t in development_threads.list_threads(repository=root)]
    assert after_sync == ["t-later", "t-active"]


def test_thread_continuation_inherits_latest_job_model_and_effort_and_falls_back_on_quota_exhaustion(
    repository, client, monkeypatch
):
    from backend import coding_jobs, db, development_models

    admin(client)
    root = str(repository)
    quotas = {
        "antigravity_helium": {"available": True, "five_hour": 95, "weekly": 95, "label": "Antigravity Helium"},
        "antigravity_neon": {"available": True, "five_hour": 95, "weekly": 95, "label": "Antigravity Neon"},
        "codex_sol": {"available": True, "five_hour": 70, "weekly": 70, "label": "Codex Sol 6.2"},
        "claude_opus": {"available": True, "five_hour": 80, "weekly": 80, "label": "Claude Opus 5.5"},
        "claude_sonnet": {"available": True, "five_hour": 80, "weekly": 80, "label": "Claude Sonnet 5.5"},
    }
    monkeypatch.setattr(development_models, "usage", lambda allow_stale=True: quotas)

    assert client.post("/api/coding/threads", json={
        "thread_id": "inherit-cli", "repository": root, "title": "CLI引き継ぎテスト"
    }).status_code == 200

    # 1st job explicitly chooses codex_sol + high.
    first = client.post("/api/coding/jobs/start", json={
        "thread_id": "inherit-cli", "request_id": "inh-1",
        "repository": root, "goal": "最初の作業", "model_key": "codex_sol", "effort": "high",
    })
    assert first.status_code == 200, first.text
    assert first.json()["provider"] == "codex"
    assert first.json()["selection"]["model_key"] == "codex_sol"
    assert first.json()["selection"]["effort"] == "high"

    # 2nd job uses model_key="auto" and omits effort -> inherits codex_sol + high even though Helium is available.
    second = client.post("/api/coding/jobs/start", json={
        "thread_id": "inherit-cli", "request_id": "inh-2",
        "repository": root, "goal": "続きの作業", "model_key": "auto",
    })
    assert second.status_code == 200, second.text
    assert second.json()["provider"] == "codex"
    assert second.json()["selection"]["model_key"] == "codex_sol"
    assert second.json()["selection"]["effort"] == "high"

    # 3rd job explicitly switches to claude_sonnet + low.
    third = client.post("/api/coding/jobs/start", json={
        "thread_id": "inherit-cli", "request_id": "inh-3",
        "repository": root, "goal": "別CLIでレビュー", "model_key": "claude_sonnet", "effort": "low",
    })
    assert third.status_code == 200, third.text
    assert third.json()["provider"] == "claude_code"
    assert third.json()["selection"]["model_key"] == "claude_sonnet"
    assert third.json()["selection"]["effort"] == "low"

    # 4th job with auto inherits the latest job (claude_sonnet + low).
    fourth = client.post("/api/coding/jobs/start", json={
        "thread_id": "inherit-cli", "request_id": "inh-4",
        "repository": root, "goal": "レビュー指摘の修正", "model_key": "auto",
    })
    assert fourth.status_code == 200, fourth.text
    assert fourth.json()["provider"] == "claude_code"
    assert fourth.json()["selection"]["model_key"] == "claude_sonnet"
    assert fourth.json()["selection"]["effort"] == "low"

    # When claude_sonnet runs out of quota, auto falls back to available default (antigravity_helium).
    quotas["claude_sonnet"]["available"] = False
    quotas["claude_sonnet"]["five_hour"] = 0
    fifth = client.post("/api/coding/jobs/start", json={
        "thread_id": "inherit-cli", "request_id": "inh-5",
        "repository": root, "goal": "枠切れ後の継続", "model_key": "auto",
    })
    assert fifth.status_code == 200, fifth.text
    assert fifth.json()["provider"] == "antigravity_cli"
    assert fifth.json()["selection"]["model_key"] == "antigravity_helium"
    assert fifth.json()["selection"]["effort"] == "low"

    # Simulate a stored Hydrogen job and make Codex win for a fresh thread.
    legacy_id = fifth.json()["id"]
    with db.write_transaction() as connection:
        connection.execute("UPDATE coding_jobs SET model=? WHERE id=?", ("gemini-4-hydrogen-low", legacy_id))
        connection.execute("UPDATE coding_job_routes SET selection_json=? WHERE job_id=?",
                           ('{"model_key":"antigravity_hydrogen","effort":"low"}', legacy_id))
    quotas["antigravity_helium"]["weekly"] = 20
    quotas["antigravity_neon"]["weekly"] = 20
    continued = client.post("/api/coding/jobs/start", json={
        "thread_id": "inherit-cli", "request_id": "inh-6",
        "repository": root, "goal": "旧モデルの作業を継続", "model_key": "auto",
    })
    assert continued.status_code == 200, continued.text
    assert continued.json()["model"] == "gemini-helium-low"
    assert continued.json()["selection"]["model_key"] == "antigravity_helium"
    assert coding_jobs.get(legacy_id)["model"] == "gemini-4-hydrogen-low"



def test_day_stats_and_workspace_today_counts(repository, client, development_quota):
    from datetime import datetime, timedelta, timezone
    from backend import coding_jobs, db, development_threads

    admin(client)
    root = str(repository)
    jst = timezone(timedelta(hours=9))
    now_jst = datetime.now(jst)
    today_str = now_jst.date().isoformat()
    yesterday_str = (now_jst.date() - timedelta(days=1)).isoformat()

    # 1. Completed job today (120 seconds execution)
    j1 = coding_jobs.create_development("stats-req-1", root, "完了ジョブ", "codex_sol", direct=True)
    # 2. Queued job today (0 seconds execution so far, but counted as submitted)
    j2 = coding_jobs.create_development("stats-req-2", root, "待機ジョブ", "codex_sol", direct=True)
    # 3. Cancelled job today (excluded)
    j3 = coding_jobs.create_development("stats-req-3", root, "キャンセルジョブ", "codex_sol", direct=True)
    # 4. Proposed job today (excluded)
    j4 = coding_jobs.create_development("stats-req-4", root, "提案ジョブ", "codex_sol", direct=False)

    start_dt = datetime(now_jst.year, now_jst.month, now_jst.day, 10, 0, 0, tzinfo=jst)
    end_dt = start_dt + timedelta(seconds=120)
    today_iso = start_dt.astimezone(timezone.utc).isoformat()
    end_iso = end_dt.astimezone(timezone.utc).isoformat()

    with db.write_transaction() as connection:
        connection.execute(
            "UPDATE coding_jobs SET status='completed', created_at=?, updated_at=? WHERE id=?",
            (today_iso, end_iso, j1["id"]),
        )
        connection.execute(
            "INSERT INTO coding_job_events(job_id, kind, detail, created_at) VALUES(?, 'running', '', ?)",
            (j1["id"], today_iso),
        )
        connection.execute(
            "INSERT INTO coding_job_events(job_id, kind, detail, created_at) VALUES(?, 'completed', '', ?)",
            (j1["id"], end_iso),
        )
        connection.execute(
            "UPDATE coding_jobs SET created_at=?, updated_at=? WHERE id=?",
            (today_iso, today_iso, j2["id"]),
        )
        connection.execute(
            "UPDATE coding_jobs SET status='cancelled', created_at=?, updated_at=? WHERE id=?",
            (today_iso, today_iso, j3["id"]),
        )
        connection.execute(
            "UPDATE coding_jobs SET created_at=?, updated_at=? WHERE id=?",
            (today_iso, today_iso, j4["id"]),
        )

    ws_res = client.get("/api/coding/workspaces")
    assert ws_res.status_code == 200
    repo_info = ws_res.json()["repositories"][0]
    assert repo_info["today_job_count"] == 2
    assert repo_info["today_duration_seconds"] == 120

    stats_res = client.get("/api/coding/stats/day")
    assert stats_res.status_code == 200
    stats = stats_res.json()
    assert stats["date"] == today_str
    assert stats["job_count"] == 2
    assert stats["completed_count"] == 1
    assert stats["running_count"] == 1
    assert stats["failed_count"] == 0
    assert stats["total_seconds"] == 120
    assert len(stats["repositories"]) == 1
    assert stats["repositories"][0]["repository"] == root
    assert stats["repositories"][0]["job_count"] == 2
    assert stats["repositories"][0]["total_seconds"] == 120

    # Yesterday should have 0 jobs and 0 seconds
    y_res = client.get(f"/api/coding/stats/day?date={yesterday_str}")
    assert y_res.status_code == 200
    assert y_res.json()["job_count"] == 0
    assert y_res.json()["total_seconds"] == 0

    # Invalid date format returns 400
    bad_res = client.get("/api/coding/stats/day?date=not-a-date")
    assert bad_res.status_code == 400

    # Midnight clipping check: 23:59:00 -> 00:02:00 JST (60s on day1, 120s on day2)
    j_cross = coding_jobs.create_development("stats-req-cross", root, "日またぎジョブ", "codex_sol")
    d1_start = datetime(2026, 11, 1, 23, 59, 0, tzinfo=jst)
    d2_end = datetime(2026, 11, 2, 0, 2, 0, tzinfo=jst)
    with db.write_transaction() as connection:
        connection.execute(
            "UPDATE coding_jobs SET status='completed', created_at=?, updated_at=? WHERE id=?",
            (d1_start.astimezone(timezone.utc).isoformat(), d2_end.astimezone(timezone.utc).isoformat(), j_cross["id"]),
        )
        connection.execute(
            "INSERT INTO coding_job_events(job_id, kind, detail, created_at) VALUES(?, 'running', '', ?)",
            (j_cross["id"], d1_start.astimezone(timezone.utc).isoformat()),
        )
        connection.execute(
            "INSERT INTO coding_job_events(job_id, kind, detail, created_at) VALUES(?, 'completed', '', ?)",
            (j_cross["id"], d2_end.astimezone(timezone.utc).isoformat()),
        )
    s1 = development_threads.day_stats("2026-11-01", now=d2_end)
    s2 = development_threads.day_stats("2026-11-02", now=d2_end)
    assert s1["job_count"] == 1
    assert s1["total_seconds"] == 60
    assert s2["job_count"] == 0
    assert s2["total_seconds"] == 120


def test_threads_and_workspaces_include_latest_job_pr_state(repository, client, development_quota):
    import json
    admin(client)
    root = str(repository)
    client.post("/api/coding/threads", json={
        "thread_id": "dev-merged-1", "repository": root, "title": "マージ済みスレッド",
    })
    created = client.post("/api/coding/jobs/start", json={
        "thread_id": "dev-merged-1", "request_id": "dev-merged-req-1",
        "repository": root, "goal": "PRをマージする", "model_key": "codex_sol",
    })
    assert created.status_code == 200
    job_id = created.json()["id"]
    checks = json.dumps({
        "pr": {"number": 777, "url": "https://github.com/Soso2e/PETIT/pull/777", "state": "MERGED", "merge_ready": False},
    })
    with db.write_transaction() as connection:
        connection.execute(
            "UPDATE coding_jobs SET status='completed', checks_json=? WHERE id=?",
            (checks, job_id),
        )

    rows = client.get("/api/coding/threads", params={"repository": root}).json()["threads"]
    assert len(rows) == 1
    assert rows[0]["latest_job"]["status"] == "completed"
    assert rows[0]["latest_job"]["pr"]["state"] == "MERGED"
    assert rows[0]["latest_job"]["pr"]["number"] == 777
    assert "checks_json" not in rows[0]["latest_job"]

    workspaces = client.get("/api/coding/workspaces").json()["repositories"]
    assert len(workspaces) == 1
    assert workspaces[0]["latest_job"]["pr"]["state"] == "MERGED"
    assert "checks_json" not in workspaces[0]["latest_job"]
