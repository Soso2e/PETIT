"""Long-term memory consolidation, similarity detection, and index hygiene.

Keeps SQLite as the canonical source of truth. Never deletes memory rows;
merges near-duplicates by setting ``superseded_by`` on the obsolete row and
transferring access counts / importance to the surviving row.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from . import chroma_client, db

log = logging.getLogger(__name__)

_SOURCE_PRIORITY = {
    "explicit": 3,
    "auto_knowledge": 2,
    "auto_episode": 1,
}


def _normalize_compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def _bigrams(compact: str) -> set[str]:
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def _alnum_tokens(text: str) -> set[str]:
    norm = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return set(re.findall(r"[a-z0-9]+", norm))


def text_similarity(a: str, b: str) -> float:
    """Compute normalized character bigram Dice similarity in [0.0, 1.0]."""
    ca, cb = _normalize_compact(a), _normalize_compact(b)
    if not ca or not cb:
        return 0.0
    if ca == cb:
        return 1.0
    # Distinct numbers/identifiers (e.g. "item 1" vs "item 2", "v1" vs "v2") should not be merged as duplicates.
    tok_a, tok_b = _alnum_tokens(a), _alnum_tokens(b)
    alnum_mismatch = bool((tok_a or tok_b) and tok_a != tok_b)
    shorter, longer = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
    if shorter in longer and len(shorter) >= 8:
        ratio = len(shorter) / len(longer)
        if ratio >= 0.65:
            score = round(max(0.85, ratio), 4)
            return min(score, 0.70) if alnum_mismatch else score
    ga, gb = _bigrams(ca), _bigrams(cb)
    if not ga or not gb:
        return 0.0
    overlap = len(ga & gb)
    score = round((2.0 * overlap) / (len(ga) + len(gb)), 4)
    return min(score, 0.70) if alnum_mismatch else score


def find_similar_memories(
    content: str,
    *,
    visibility: str = "standard",
    exclude_id: int | None = None,
    min_similarity: float = 0.72,
    limit: int = 5,
    include_episodes: bool = False,
) -> list[dict[str, Any]]:
    """Find active memories lexically similar to ``content``."""
    now = db.now_iso()
    source_clause = "" if include_episodes else " AND source != 'auto_episode'"
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM memory WHERE visibility=? AND superseded_by IS NULL "
            "AND (valid_until IS NULL OR valid_until>?)" + source_clause + " ORDER BY id DESC LIMIT 500",
            (visibility, now),
        ).fetchall()
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        if exclude_id is not None and int(row["id"]) == int(exclude_id):
            continue
        sim = text_similarity(content, row["content"])
        if sim >= min_similarity:
            item = dict(row)
            item["similarity"] = sim
            scored.append((sim, item))
    scored.sort(key=lambda pair: (pair[0], int(pair[1]["id"])), reverse=True)
    return [item for _, item in scored[:limit]]


def _rank_tuple(row: dict[str, Any]) -> tuple[int, int, int, int, int]:
    return (
        _SOURCE_PRIORITY.get(str(row.get("source") or ""), 0),
        int(row.get("pinned") or 0),
        int(row.get("importance") or 5),
        len(str(row.get("content") or "")),
        int(row.get("id") or 0),
    )


def consolidate_memories(
    *,
    visibility: str = "standard",
    similarity_threshold: float = 0.85,
    dry_run: bool = False,
    max_scan: int = 400,
) -> dict[str, Any]:
    """Merge near-duplicate active memories into the strongest surviving record."""
    now = db.now_iso()
    with db.get_connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM memory WHERE visibility=? AND superseded_by IS NULL "
                "AND (valid_until IS NULL OR valid_until>?) AND source != 'auto_episode' "
                "ORDER BY id DESC LIMIT ?",
                (visibility, now, max(1, int(max_scan))),
            ).fetchall()
        ]

    if len(rows) < 2:
        return {"scanned": len(rows), "merged": 0, "pairs": []}

    # Precompute bigrams for fast filtering before exact Dice calculation
    prepared = []
    for row in rows:
        compact = _normalize_compact(row["content"])
        prepared.append((row, compact, _bigrams(compact)))

    superseded_ids: set[int] = set()
    merges: list[tuple[dict[str, Any], dict[str, Any], float]] = []

    for i in range(len(prepared)):
        row_a, comp_a, bg_a = prepared[i]
        id_a = int(row_a["id"])
        if id_a in superseded_ids or not bg_a:
            continue
        for j in range(i + 1, len(prepared)):
            row_b, comp_b, bg_b = prepared[j]
            id_b = int(row_b["id"])
            if id_b in superseded_ids or not bg_b:
                continue
            # Avoid merging two distinct pinned memories unless practically identical
            both_pinned = bool(row_a.get("pinned")) and bool(row_b.get("pinned"))
            threshold = 0.94 if both_pinned else similarity_threshold
            # Quick length-ratio bound for Dice coefficient
            if len(comp_a) > 0 and len(comp_b) > 0:
                max_possible = (2.0 * min(len(bg_a), len(bg_b))) / (len(bg_a) + len(bg_b))
                if max_possible < threshold and min(len(comp_a), len(comp_b)) / max(len(comp_a), len(comp_b)) < 0.65:
                    continue
            sim = text_similarity(row_a["content"], row_b["content"])
            if sim < threshold:
                continue
            keeper, obsolete = (row_a, row_b) if _rank_tuple(row_a) >= _rank_tuple(row_b) else (row_b, row_a)
            superseded_ids.add(int(obsolete["id"]))
            merges.append((keeper, obsolete, sim))
            if int(obsolete["id"]) == id_a:
                break

    pairs_summary = [
        {"keeper_id": int(k["id"]), "obsolete_id": int(o["id"]), "similarity": sim}
        for k, o, sim in merges
    ]
    if dry_run or not merges:
        return {"scanned": len(rows), "merged": len(merges), "dry_run": dry_run, "pairs": pairs_summary}

    obsolete_chroma_ids: list[str] = []
    with db.get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for keeper, obsolete, _sim in merges:
            keeper_id, obsolete_id = int(keeper["id"]), int(obsolete["id"])
            current_keeper = conn.execute(
                "SELECT access_count, importance, pinned FROM memory WHERE id=? AND superseded_by IS NULL",
                (keeper_id,),
            ).fetchone()
            current_obsolete = conn.execute(
                "SELECT access_count, importance, pinned FROM memory WHERE id=? AND superseded_by IS NULL",
                (obsolete_id,),
            ).fetchone()
            if not current_keeper or not current_obsolete:
                continue
            merged_access = int(current_keeper["access_count"] or 0) + int(current_obsolete["access_count"] or 0)
            merged_importance = max(int(current_keeper["importance"] or 5), int(current_obsolete["importance"] or 5))
            merged_pinned = max(int(current_keeper["pinned"] or 0), int(current_obsolete["pinned"] or 0))
            conn.execute(
                "UPDATE memory SET access_count=?, importance=?, pinned=?, updated_at=? WHERE id=?",
                (merged_access, merged_importance, merged_pinned, now, keeper_id),
            )
            conn.execute(
                "UPDATE memory SET superseded_by=?, updated_at=? WHERE id=?",
                (keeper_id, now, obsolete_id),
            )
            obsolete_chroma_ids.append(f"mem_{obsolete_id}")

    if obsolete_chroma_ids and visibility == "standard":
        chroma_client.delete_ids("petit_memory", obsolete_chroma_ids)

    return {"scanned": len(rows), "merged": len(obsolete_chroma_ids), "dry_run": False, "pairs": pairs_summary}


def cleanup_inactive_index() -> int:
    """Remove superseded or expired memory vectors from ChromaDB."""
    now = db.now_iso()
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id FROM memory WHERE visibility='local_only' OR superseded_by IS NOT NULL "
            "OR (valid_until IS NOT NULL AND valid_until<=?)",
            (now,),
        ).fetchall()
    ids = [f"mem_{int(r['id'])}" for r in rows]
    if not ids:
        return 0
    # Delete in chunks to avoid oversized filter lists
    deleted = 0
    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        if chroma_client.delete_ids("petit_memory", chunk):
            deleted += len(chunk)
    return deleted


def run_maintenance() -> dict[str, Any]:
    """Run periodic memory consolidation and vector index cleanup."""
    result = consolidate_memories()
    cleaned = cleanup_inactive_index()
    stats = db.get_memory_stats()
    return {
        "consolidated": result.get("merged", 0),
        "scanned": result.get("scanned", 0),
        "cleaned_index": cleaned,
        "stats": stats,
    }
