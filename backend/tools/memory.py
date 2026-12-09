"""Memory tools: save, search, list, and manage PETIT's long-term memory.

search_memory combines ChromaDB semantic search (when LM Studio embeddings are
available) with SQLite keyword / bigram matching and ranks results using
similarity, source trust, importance, pinned status, recency, and access count.
save_memory writes to SQLite (source of truth) and also indexes into Chroma.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
import unicodedata

from .. import chroma_client, conversation_search, db, memory_consolidator, request_context, vault_indexer
from .registry import tool

_SOURCE_WEIGHT = {
    "explicit": 0.12,
    "auto_knowledge": 0.06,
    "auto_episode": -0.18,
}


def _normalize_tags(tags: list[str] | str | None) -> str | None:
    if tags is None:
        return None
    if isinstance(tags, list):
        cleaned = [str(t).strip() for t in tags if str(t).strip()]
        return ",".join(dict.fromkeys(cleaned)) or None
    cleaned = [part.strip() for part in str(tags).split(",") if part.strip()]
    return ",".join(dict.fromkeys(cleaned)) or None


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _score_memory(row: dict[str, Any], base_relevance: float, now_dt: datetime) -> float:
    score = float(base_relevance)
    score += _SOURCE_WEIGHT.get(str(row.get("source") or ""), 0.0)
    if row.get("pinned"):
        score += 0.22
    importance = int(row.get("importance") or 5)
    score += (importance - 5) * 0.025
    access_count = int(row.get("access_count") or 0)
    score += min(0.10, access_count * 0.015)

    ref_dt = (
        _parse_iso(row.get("last_accessed_at"))
        or _parse_iso(row.get("updated_at"))
        or _parse_iso(row.get("created_at"))
    )
    if ref_dt is not None and not row.get("pinned"):
        age_days = max(0.0, (now_dt - ref_dt).total_seconds() / 86400.0)
        score += 0.06 * (0.5 ** (age_days / 90.0))
    return round(score, 4)


def _extract_query_terms(query: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", query).strip()
    raw_words = [w for w in re.split(r"[\s,、。・/]+", normalized) if w]
    terms: list[str] = []
    for w in raw_words:
        if w not in terms:
            terms.append(w)
    return terms[:8]


@tool(
    name="save_memory",
    description=(
        "ユーザーが覚えておいてほしい情報（好み・事実・進行中の作業など）を長期記憶に保存する。"
        "既存知識の訂正・更新は、先にsearch_memoryで正本IDを取得してreplaces_idを指定する。"
        "訂正を追記だけで済ませて矛盾した旧記憶を有効なまま残さない。対象が複数なら確認する。"
        "「これ覚えておいて」のような発話で使う。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "保存する内容"},
            "replaces_id": {"type": "integer", "description": "明示的に訂正・更新する既存記憶ID。旧行は削除せず置き換え先を記録する。"},
            "valid_until": {"type": "string", "description": "明示された有効期限のISO日時。期限を推測しない。省略時は無期限。"},
            "type": {
                "type": "string",
                "description": "記憶の種類（例: note, preference, profile, decision, fact, project）",
                "default": "note",
            },
            "importance": {
                "type": "integer",
                "description": "重要度（1〜10）。省略時は種類に応じた既定値。",
            },
            "pinned": {
                "type": "boolean",
                "description": "常に優先的に思い出すべきコア記憶ならtrue",
                "default": False,
            },
            "tags": {
                "type": "string",
                "description": "カンマ区切りのタグ（任意）",
            },
        },
        "required": ["content"],
    },
    requires_confirmation=True,
)
def save_memory(
    content: str,
    type: str = "note",
    replaces_id: int | None = None,
    valid_until: str | None = None,
    importance: int | None = None,
    pinned: bool = False,
    tags: list[str] | str | None = None,
) -> dict[str, Any]:
    if valid_until:
        parsed = datetime.fromisoformat(valid_until)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        valid_until = parsed.astimezone(timezone.utc).isoformat()
    visibility = "local_only" if conversation_search.local_only_context() else "standard"
    _, session_id = request_context.current_ids()
    clean_tags = _normalize_tags(tags)
    memory_id, created = db.save_memory_item(
        content,
        type,
        "explicit",
        visibility=visibility,
        source_session_id=session_id,
        valid_until=valid_until,
        replaces_id=replaces_id,
        importance=importance,
        pinned=pinned,
        tags=clean_tags,
    )
    with db.get_connection() as connection:
        saved = dict(connection.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone())
    if visibility == "standard":
        chroma_client.add(
            "petit_memory",
            f"mem_{memory_id}",
            saved["content"],
            {
                "created_at": saved.get("created_at") or db.now_iso(),
                "type": saved.get("type") or type,
                "source": saved.get("source") or "explicit",
                "importance": int(saved.get("importance") or 5),
                "pinned": int(saved.get("pinned") or 0),
            },
        )
    if replaces_id is not None and replaces_id != memory_id:
        chroma_client.delete_ids("petit_memory", [f"mem_{replaces_id}"])

    similar_existing: list[dict[str, Any]] = []
    if created and replaces_id is None:
        similar_existing = [
            {"id": m["id"], "content": m["content"], "similarity": m["similarity"]}
            for m in memory_consolidator.find_similar_memories(
                content, visibility=visibility, exclude_id=memory_id, min_similarity=0.72, limit=3
            )
        ]

    result = {**saved, "saved": True, "created": created, "replaces_id": replaces_id}
    if similar_existing:
        result["similar_existing"] = similar_existing
    return result


def _keyword_candidates(
    query: str,
    *,
    private: bool,
    include_inactive: bool,
    mem_type: str | None,
    source: str | None,
    candidate_limit: int,
) -> tuple[list[tuple[dict[str, Any], float, str]], bool]:
    scope_parts = []
    scope_values: list[Any] = []
    if not private:
        scope_parts.append("visibility='standard'")
    if not include_inactive:
        scope_parts.append("superseded_by IS NULL AND (valid_until IS NULL OR valid_until>?)")
        scope_values.append(db.now_iso())
    if mem_type:
        scope_parts.append("LOWER(type)=LOWER(?)")
        scope_values.append(mem_type.strip())
    if source:
        scope_parts.append("LOWER(source)=LOWER(?)")
        scope_values.append(source.strip())
    scope = (" AND " + " AND ".join(scope_parts)) if scope_parts else ""

    terms = _extract_query_terms(query) or [query]
    term_values = [conversation_search.literal_like(t) for t in terms]

    with db.get_connection() as conn:
        # 1) All-terms AND match
        and_where = " AND ".join("(content LIKE ? ESCAPE '\\' OR COALESCE(tags,'') LIKE ? ESCAPE '\\')" for _ in terms)
        and_params = [v for tv in term_values for v in (tv, tv)]
        rows = conn.execute(
            "SELECT * FROM memory WHERE " + and_where + scope + " ORDER BY pinned DESC, importance DESC, id DESC LIMIT ?",
            [*and_params, *scope_values, candidate_limit],
        ).fetchall()
        if rows:
            return [(dict(r), 0.85, "literal_keywords") for r in rows], False

        # 2) Partial-terms OR match (when multiple terms exist)
        if len(terms) > 1:
            or_score = " + ".join(
                "CASE WHEN content LIKE ? ESCAPE '\\' OR COALESCE(tags,'') LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END"
                for _ in terms
            )
            rows = conn.execute(
                "SELECT * FROM (SELECT memory.*, (" + or_score + ") AS term_matches FROM memory WHERE 1=1"
                + scope
                + ") WHERE term_matches > 0 ORDER BY term_matches DESC, pinned DESC, importance DESC, id DESC LIMIT ?",
                [*and_params, *scope_values, candidate_limit],
            ).fetchall()
            if rows:
                denom = float(len(terms))
                return [
                    (dict(r), round(0.45 + 0.35 * (int(r["term_matches"]) / denom), 3), "partial_keywords")
                    for r in rows
                ], True

        # 3) Character bigram match for Japanese prose / particle variations
        compact_query = "".join(unicodedata.normalize("NFKC", query).casefold().split())
        grams = list(dict.fromkeys(compact_query[i : i + 2] for i in range(len(compact_query) - 1)))[:24]
        if grams:
            score_expr = " + ".join("CASE WHEN content LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END" for _ in grams)
            rows = conn.execute(
                "SELECT * FROM (SELECT memory.*, (" + score_expr + ") AS term_matches FROM memory WHERE 1=1"
                + scope
                + ") WHERE term_matches > 0 ORDER BY term_matches DESC, pinned DESC, importance DESC, id DESC LIMIT ?",
                [*[conversation_search.literal_like(g) for g in grams], *scope_values, candidate_limit],
            ).fetchall()
            if rows:
                denom = float(max(1, len(grams)))
                return [
                    (dict(r), round(0.30 + 0.35 * min(1.0, int(r["term_matches"]) / denom), 3), "related_candidate")
                    for r in rows
                ], True
    return [], False


@tool(
    name="search_memory",
    description=(
        "過去に保存した記憶・会話ログ・要約・Obsidian vaultを意味的・キーワード複合で検索する。"
        "queryを空文字または'*'にすると有効な長期記憶を重要度・新しさ順に一覧取得（offsetでページング）できる。"
        "「昨日何してたっけ？」「前に話した○○」「○○について覚えてる？」「覚えていること一覧」などで使う。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "検索したい内容・質問。一覧取得時は空文字または'*'"},
            "limit": {"type": "integer", "description": "取得する最大件数（1〜50）", "default": 5},
            "offset": {"type": "integer", "description": "追加検索の開始位置", "default": 0},
            "type": {"type": "string", "description": "記憶の種類で絞り込む（例: preference, profile, decision, fact, project, note）"},
            "source": {"type": "string", "description": "記憶の出所で絞り込む（explicit, auto_knowledge, auto_episode）"},
            "include_inactive": {"type": "boolean", "description": "訂正履歴を調べる時だけ、置換済み・期限切れを含める", "default": False},
            "include_vault": {
                "type": "boolean",
                "description": "既存Obsidian vaultも検索対象に含めるか",
                "default": True,
            },
        },
        "required": ["query"],
    },
)
def search_memory(
    query: str,
    limit: int = 5,
    include_vault: bool = True,
    offset: int = 0,
    include_inactive: bool = False,
    type: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    limit, offset = max(1, min(int(limit), 50)), max(0, min(int(offset), 100000))
    private = conversation_search.local_only_context()
    clean_query = (query or "").strip()

    # --- Browse / List mode when query is empty or "*" ---
    if clean_query in ("", "*"):
        scope_parts = []
        scope_values: list[Any] = []
        if not private:
            scope_parts.append("visibility='standard'")
        if not include_inactive:
            scope_parts.append("superseded_by IS NULL AND (valid_until IS NULL OR valid_until>?)")
            scope_values.append(db.now_iso())
        if type:
            scope_parts.append("LOWER(type)=LOWER(?)")
            scope_values.append(type.strip())
        if source:
            scope_parts.append("LOWER(source)=LOWER(?)")
            scope_values.append(source.strip())
        where_sql = (" WHERE " + " AND ".join(scope_parts)) if scope_parts else ""
        with db.get_connection() as conn:
            total_count = int(conn.execute("SELECT COUNT(*) FROM memory" + where_sql, scope_values).fetchone()[0])
            rows = conn.execute(
                "SELECT * FROM memory" + where_sql
                + " ORDER BY COALESCE(pinned,0) DESC, COALESCE(importance,5) DESC, "
                + "COALESCE(last_accessed_at, updated_at, created_at) DESC, id DESC LIMIT ? OFFSET ?",
                [*scope_values, limit, offset],
            ).fetchall()
        memories = [dict(r) for r in rows]
        return {
            "query": clean_query,
            "search_type": "list",
            "memories": memories,
            "episodes": [],
            "vault_notes": [],
            "total_count": total_count,
            "has_more": (offset + len(memories)) < total_count,
            "found": len(memories),
            "stats": db.get_memory_stats("local_only" if private else "standard"),
        }

    # --- Hybrid retrieval: Semantic (Chroma) + Keyword (SQLite) ---
    candidate_pool = min(50, max(15, (limit + offset) * 3))
    mem_results = None if private else chroma_client.query("petit_memory", clean_query, n_results=candidate_pool)
    episode_results = None if private else chroma_client.query("petit_episodes", clean_query, n_results=limit)
    vault_results = (
        chroma_client.query(vault_indexer.COLLECTION_NAME, clean_query, n_results=limit)
        if include_vault and not private
        else []
    )

    now_dt = datetime.now(timezone.utc)
    merged: dict[int, tuple[dict[str, Any], float, str]] = {}

    if mem_results:
        ids = [
            int(r["id"].removeprefix("mem_"))
            for r in mem_results
            if str(r.get("id", "")).startswith("mem_") and str(r["id"])[4:].isdigit()
        ]
        if ids:
            filter_parts = ["id IN (" + ",".join("?" for _ in ids) + ")", "visibility='standard'"]
            filter_vals: list[Any] = list(ids)
            if not include_inactive:
                filter_parts.append("superseded_by IS NULL AND (valid_until IS NULL OR valid_until>?)")
                filter_vals.append(db.now_iso())
            if type:
                filter_parts.append("LOWER(type)=LOWER(?)")
                filter_vals.append(type.strip())
            if source:
                filter_parts.append("LOWER(source)=LOWER(?)")
                filter_vals.append(source.strip())
            with db.get_connection() as connection:
                canonical = {
                    int(r["id"]): dict(r)
                    for r in connection.execute(
                        "SELECT * FROM memory WHERE " + " AND ".join(filter_parts),
                        filter_vals,
                    )
                }
            for r in mem_results:
                raw_id = str(r.get("id", ""))
                if not raw_id.startswith("mem_") or not raw_id[4:].isdigit():
                    continue
                mid = int(raw_id[4:])
                if mid in canonical:
                    rel = max(0.0, 1.0 - float(r.get("distance") or 0.0))
                    merged[mid] = (canonical[mid], rel, "semantic")

    kw_candidates, related = _keyword_candidates(
        clean_query,
        private=private,
        include_inactive=include_inactive,
        mem_type=type,
        source=source,
        candidate_limit=candidate_pool,
    )
    for row, kw_rel, match_kind in kw_candidates:
        mid = int(row["id"])
        if mid in merged:
            prev_row, prev_rel, _ = merged[mid]
            # Hybrid boost when both semantic and lexical signals match
            merged[mid] = (prev_row, min(1.0, max(prev_rel, kw_rel) + 0.08), "hybrid")
        else:
            merged[mid] = (row, kw_rel, match_kind)

    ranked: list[tuple[float, dict[str, Any]]] = []
    for mid, (row, base_rel, match_kind) in merged.items():
        score = _score_memory(row, base_rel, now_dt)
        enriched = {**row, "relevance": round(base_rel, 3), "score": score, "match_kind": match_kind}
        ranked.append((score, enriched))
    ranked.sort(key=lambda item: (item[0], int(item[1]["id"])), reverse=True)

    total_memories = len(ranked)
    memories = [item for _, item in ranked[offset : offset + limit]]

    if not include_inactive and memories:
        db.touch_memory_items([int(m["id"]) for m in memories])

    has_semantic = bool(mem_results) or bool(episode_results) or bool(vault_results)
    if has_semantic:
        episodes = [
            {
                "text": r["document"],
                "historical_summary": True,
                "type": "episode",
                "title": r["metadata"].get("title", ""),
                "started_at": r["metadata"].get("started_at", ""),
                "relevance": round(1 - r["distance"], 3),
            }
            for r in (episode_results or [])
        ]
        vault_notes = [
            {
                "text": r["document"],
                "source_path": r["metadata"].get("source_path", ""),
                "relative_path": r["metadata"].get("relative_path", ""),
                "heading": r["metadata"].get("heading", ""),
                "modified_at": r["metadata"].get("modified_at", ""),
                "relevance": round(1 - r["distance"], 3),
            }
            for r in (vault_results or [])
        ]
        if memories or episodes or vault_notes:
            return {
                "query": clean_query,
                "search_type": "semantic" if mem_results is not None else "hybrid_keyword",
                "memories": memories,
                "episodes": episodes,
                "vault_notes": vault_notes,
                "total_memories": total_memories,
                "has_more": (offset + len(memories)) < total_memories,
                "found": len(memories) + len(episodes) + len(vault_notes),
            }

    # --- Fallback episodes + Markdown keyword search ---
    like = conversation_search.literal_like(clean_query)
    with db.get_connection() as conn:
        episode_rows = conn.execute(
            "SELECT episode_id, started_at, title, summary FROM conversation_episodes "
            "WHERE title LIKE ? OR summary LIKE ? OR facts LIKE ? ORDER BY episode_id DESC LIMIT ?",
            (like, like, like, limit),
        ).fetchall()

    episodes = [
        {
            "historical_summary": True,
            "type": "episode",
            "title": r["title"],
            "summary": r["summary"],
            "started_at": r["started_at"],
        }
        for r in episode_rows
    ]
    vault_notes = vault_indexer.keyword_search(clean_query, limit=limit) if include_vault else []
    return {
        "query": clean_query,
        "search_type": "related_candidates" if related and not mem_results else "keyword",
        "note": "意味検索で利用できる正本がないためSQLite/Markdownを検索しました。",
        "memories": memories,
        "episodes": episodes,
        "vault_notes": vault_notes,
        "total_memories": total_memories,
        "has_more": (offset + len(memories)) < total_memories,
        "found": len(memories) + len(episodes) + len(vault_notes),
        "candidate_warning": (
            "部分一致候補は内容を確認し、同じ事実か判断する。検索不一致だけで保存されていないと断定しない。"
            if related
            else None
        ),
    }


@tool(
    name="manage_memory",
    description=(
        "長期記憶の優先度や状態を改善・整理する（ピン留め、重要度変更、不要記憶の無効化、重複統合）。"
        "記憶の整理や「この記憶は大事だから常に覚えておいて」「古い重複をまとめて」などで使う。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["pin", "unpin", "set_importance", "archive", "consolidate"],
                "description": "実行する操作",
            },
            "memory_id": {"type": "integer", "description": "対象の記憶ID（consolidate以外で必須）"},
            "importance": {"type": "integer", "description": "set_importance時の重要度（1〜10）"},
            "tags": {"type": "string", "description": "更新するタグ（任意）"},
        },
        "required": ["action"],
    },
    requires_confirmation=True,
)
def manage_memory(
    action: str,
    memory_id: int | None = None,
    importance: int | None = None,
    tags: str | None = None,
) -> dict[str, Any]:
    visibility = "local_only" if conversation_search.local_only_context() else "standard"
    if action == "consolidate":
        result = memory_consolidator.consolidate_memories(visibility=visibility)
        cleaned = memory_consolidator.cleanup_inactive_index() if visibility == "standard" else 0
        return {"action": action, "updated": True, **result, "cleaned_index": cleaned}

    if memory_id is None:
        raise ValueError("memory_id is required for this action")

    if action == "pin":
        updated = db.update_memory_metadata(memory_id, visibility=visibility, pinned=True, tags=tags)
    elif action == "unpin":
        updated = db.update_memory_metadata(memory_id, visibility=visibility, pinned=False, tags=tags)
    elif action == "set_importance":
        if importance is None:
            raise ValueError("importance is required for set_importance")
        updated = db.update_memory_metadata(memory_id, visibility=visibility, importance=importance, tags=tags)
    elif action == "archive":
        updated = db.update_memory_metadata(
            memory_id, visibility=visibility, valid_until=db.now_iso(), pinned=False
        )
        if visibility == "standard":
            chroma_client.delete_ids("petit_memory", [f"mem_{memory_id}"])
    else:
        raise ValueError(f"unsupported manage_memory action: {action}")

    if action in {"pin", "unpin", "set_importance"} and visibility == "standard":
        chroma_client.add(
            "petit_memory",
            f"mem_{memory_id}",
            updated["content"],
            {
                "created_at": updated.get("created_at") or db.now_iso(),
                "type": updated.get("type") or "note",
                "source": updated.get("source") or "explicit",
                "importance": int(updated.get("importance") or 5),
                "pinned": int(updated.get("pinned") or 0),
            },
        )
    return {"action": action, "updated": True, "memory": updated}


@tool(
    name="summarize_now",
    description=(
        "これまでの未整理の会話を今すぐまとめて長期記憶に蓄積する。"
        "「ここまでの話まとめておいて」「今の状況を記録して」のような発話で使う。"
    ),
    parameters={"type": "object", "properties": {}},
    requires_confirmation=True,
)
def summarize_now() -> dict[str, Any]:
    # Imported lazily to avoid a circular import (summarizer -> tools 経由)
    from .. import summarizer

    return summarizer.summarize_pending(kind="interval", force=True)


@tool(
    name="sync_obsidian_vault",
    description=(
        "設定済みの既存Obsidian vaultを読み直し、MarkdownノートをRAG検索用にChromaへ索引化する。"
        "vaultにノートを追加・編集した後、すぐPETITに反映したいときに使う。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "max_files": {
                "type": "integer",
                "description": "今回同期する最大Markdownファイル数。未指定なら設定値を使う。",
            }
        },
    },
)
def sync_obsidian_vault(max_files: int | None = None) -> dict[str, Any]:
    return vault_indexer.index_configured_vaults(max_files=max_files)
