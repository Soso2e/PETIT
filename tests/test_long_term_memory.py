from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import (
    ambient,
    brain,
    chroma_client,
    config,
    db,
    memory_consolidator,
    request_context,
    summarizer,
    tools,
)
from backend.tools import memory


class LongTermMemoryOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        p = patch.object(config, "DB_PATH", Path(self.temp.name) / "app.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()
        with db.get_connection() as conn:
            conn.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,source TEXT,privacy TEXT,created_at TEXT)")
            conn.executemany(
                "INSERT INTO threads VALUES(?,?,?,?)",
                [
                    ("web", "web", "standard", db.now_iso()),
                    ("private", "desktop", "local_only", db.now_iso()),
                ],
            )
        for target in ("add", "delete_ids", "query", "sync_structured_data"):
            mock_target = patch.object(chroma_client, target, return_value=None if target == "query" else True)
            mock_target.start()
            self.addCleanup(mock_target.stop)
        tools.register_builtin_tools()

    def test_save_memory_metadata_and_similar_hint(self):
        with request_context.bind(request_id="r1", session_id="web", is_admin=True):
            first = memory.save_memory(
                "ユーザーは毎朝8時にブラックコーヒーを飲むのが習慣",
                type="preference",
                pinned=True,
                tags=["coffee", "morning"],
            )
            self.assertTrue(first["saved"])
            self.assertTrue(first["created"])
            self.assertEqual(first["importance"], 7)
            self.assertEqual(first["pinned"], 1)
            self.assertEqual(first["tags"], "coffee,morning")

            second = memory.save_memory(
                "ユーザーは毎朝8時にブラックコーヒーを飲む習慣がある",
                type="preference",
            )
            self.assertTrue(second["saved"])
            self.assertIn("similar_existing", second)
            self.assertEqual(second["similar_existing"][0]["id"], first["id"])

    def test_list_mode_filtering_and_paging(self):
        for i in range(6):
            db.save_memory_item(f"プロジェクト記録 {i}", "project", "explicit", importance=4 + (i % 4))
        db.save_memory_item("好みの設定: ダークテーマ", "preference", "auto_knowledge", pinned=True)

        listed = memory.search_memory("", limit=3, offset=0)
        self.assertEqual(listed["search_type"], "list")
        self.assertEqual(listed["total_count"], 7)
        self.assertTrue(listed["has_more"])
        self.assertEqual(len(listed["memories"]), 3)
        # Pinned item must surface first
        self.assertEqual(listed["memories"][0]["type"], "preference")
        self.assertIn("stats", listed)
        self.assertEqual(listed["stats"]["pinned"], 1)

        page2 = memory.search_memory("*", limit=3, offset=6)
        self.assertEqual(len(page2["memories"]), 1)
        self.assertFalse(page2["has_more"])

        filtered = memory.search_memory("", type="preference", source="auto_knowledge")
        self.assertEqual(filtered["total_count"], 1)
        self.assertEqual(filtered["memories"][0]["content"], "好みの設定: ダークテーマ")

    def test_hybrid_ranking_and_access_tracking(self):
        low_id, _ = db.save_memory_item("Pythonのテストはpytestで実行する", "fact", "auto_episode", importance=3)
        high_id, _ = db.save_memory_item("Pythonのテストはpytestで実行してPR前に確認する", "decision", "explicit", importance=9, pinned=True)

        with patch.object(
            chroma_client,
            "query",
            side_effect=lambda col, *_a, **_kw: (
                [
                    {"id": f"mem_{low_id}", "document": "low", "distance": 0.15, "metadata": {}},
                    {"id": f"mem_{high_id}", "document": "high", "distance": 0.25, "metadata": {}},
                ]
                if col == "petit_memory"
                else []
            ),
        ):
            res = memory.search_memory("Python pytest テスト", limit=2, include_vault=False)

        self.assertEqual(len(res["memories"]), 2)
        self.assertEqual(res["memories"][0]["id"], high_id)
        with db.get_connection() as conn:
            row = conn.execute("SELECT access_count, last_accessed_at FROM memory WHERE id=?", (high_id,)).fetchone()
            self.assertGreaterEqual(int(row["access_count"]), 1)
            self.assertIsNotNone(row["last_accessed_at"])

    def test_partial_keyword_fallback_when_not_all_words_match(self):
        db.save_memory_item("朝はブラックコーヒーを飲む", "preference", "explicit")
        res = memory.search_memory("コーヒー 紅茶 朝", limit=5, include_vault=False)
        self.assertEqual(len(res["memories"]), 1)
        self.assertEqual(res["memories"][0]["match_kind"], "partial_keywords")

    def test_manage_memory_and_consolidation(self):
        id1, _ = db.save_memory_item("PETITの記憶はSQLiteを正本として保存する", "decision", "auto_knowledge", importance=5)
        id2, _ = db.save_memory_item("PETITの記憶はSQLiteを正本として保存する方針", "decision", "explicit", importance=8)
        db.touch_memory_items([id1])
        db.touch_memory_items([id1])

        with request_context.bind(request_id="r2", session_id="web", is_admin=True):
            pin_res = memory.manage_memory("pin", memory_id=id2, tags="architecture")
            self.assertTrue(pin_res["updated"])
            self.assertEqual(pin_res["memory"]["pinned"], 1)

            con_res = memory.manage_memory("consolidate")
            self.assertEqual(con_res["merged"], 1)

        with db.get_connection() as conn:
            old_row = conn.execute("SELECT superseded_by FROM memory WHERE id=?", (id1,)).fetchone()
            new_row = conn.execute("SELECT access_count, importance, pinned FROM memory WHERE id=?", (id2,)).fetchone()
            self.assertEqual(old_row["superseded_by"], id2)
            self.assertGreaterEqual(int(new_row["access_count"]), 2)
            self.assertEqual(int(new_row["importance"]), 8)
            self.assertEqual(int(new_row["pinned"]), 1)

        with request_context.bind(request_id="r3", session_id="web", is_admin=True):
            arch_res = memory.manage_memory("archive", memory_id=id2)
            self.assertIsNotNone(arch_res["memory"]["valid_until"])

    def test_distinct_alphanumeric_tokens_are_not_merged(self):
        id_a, _ = db.save_memory_item("ユーザーの長く続く事実その1", "fact", "auto_knowledge")
        id_b, _ = db.save_memory_item("ユーザーの長く続く事実その2", "fact", "auto_knowledge")
        res = memory_consolidator.consolidate_memories()
        self.assertEqual(res["merged"], 0)
        self.assertNotEqual(id_a, id_b)

    def test_summarizer_reinforces_existing_similar_memory(self):
        existing_id, _ = db.save_memory_item("ユーザーは毎朝8時にコーヒーを飲む", "preference", "explicit")
        db.save_conversation("毎朝コーヒー飲むよ", "覚えておきますね！", session_id="web")

        fake_summary = json.dumps(
            {
                "title": "朝の習慣",
                "summary": "朝のコーヒー習慣について話した",
                "decisions": [],
                "facts": [],
                "work_in_progress": [],
                "next_action": [],
                "durable_knowledge": [
                    {"kind": "preference", "text": "ユーザーは毎朝8時にコーヒーを飲む習慣"}
                ],
            },
            ensure_ascii=False,
        )
        with patch.object(summarizer, "chat_completion", return_value={"content": fake_summary}):
            res = summarizer.summarize_pending(force=True)

        self.assertTrue(res["summarized"])
        self.assertEqual(res["memories_saved"], 0)
        self.assertEqual(res["memories_reinforced"], 1)
        with db.get_connection() as conn:
            row = conn.execute("SELECT access_count FROM memory WHERE id=?", (existing_id,)).fetchone()
            self.assertGreaterEqual(int(row["access_count"]), 1)

    def test_brain_compact_preserves_balanced_search_results(self):
        raw = json.dumps(
            {
                "memories": [{"id": i} for i in range(10)],
                "episodes": [{"title": f"ep{i}"} for i in range(5)],
                "vault_notes": [{"text": f"v{i}"} for i in range(5)],
            }
        )
        compacted = json.loads(brain.compact(raw, "search_memory"))
        self.assertEqual(len(compacted["memories"]), 6)
        self.assertEqual(len(compacted["episodes"]), 3)
        self.assertEqual(len(compacted["vault_notes"]), 3)
        self.assertEqual(compacted["context_limit"], 12)

    def test_ambient_recalls_pinned_and_relevant_memories(self):
        pinned_id, _ = db.save_memory_item("ユーザーの名前はそそ", "profile", "explicit", pinned=True)
        rel_id, _ = db.save_memory_item("卒研では強化学習の敵AIを検証する", "project", "auto_knowledge")
        db.save_memory_item("一時的なエラーが発生した", "fact", "auto_episode")

        with request_context.bind(request_id="r4", session_id="web", is_admin=True):
            built = ambient.build("web", user_message="卒研の敵AIについて相談したい")

        self.assertIn("ユーザーの名前はそそ", built["text"])
        self.assertIn("強化学習の敵AI", built["text"])
        self.assertNotIn("一時的なエラー", built["text"])
        self.assertIn("memory", built["sections"])
        with db.get_connection() as conn:
            p_row = conn.execute("SELECT access_count FROM memory WHERE id=?", (pinned_id,)).fetchone()
            r_row = conn.execute("SELECT access_count FROM memory WHERE id=?", (rel_id,)).fetchone()
            self.assertGreaterEqual(int(p_row["access_count"]), 1)
            self.assertGreaterEqual(int(r_row["access_count"]), 1)


if __name__ == "__main__":
    unittest.main()
