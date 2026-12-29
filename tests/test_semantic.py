import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from memory.archive import Archive
from memory.semantic import SemanticIndex, local_encoder, local_index
from memory.shared import SharedMemory
from tests.test_shared import messages


class SemanticTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = Archive(self.root / "personal.db")
        self.inputs = []

        def encode(texts):
            self.inputs.extend(texts)
            return [[3, 0] if "单车" in t or "bicycle" in t else [0, 2] for t in texts]

        self.index = SemanticIndex(encode, 0.85)
        self.writer = SharedMemory(self.db, "one", "alpha")
        self.client = SharedMemory(self.db, "one", "beta", semantic=self.index,
                                   read_sources=["adapter:alpha"])
        self.writer.capture("old", "trip", [dict(messages("单车")[0], timestamp="2026-01-01T00:00:00Z")])

    def test_no_overlap_and_revision_cache(self):
        self.assertEqual(self.writer.recall("bicycle")["hits"], [])
        hit = self.client.before_prompt("bicycle")["hits"][0]
        self.assertEqual(hit["text"], "单车")
        self.assertEqual(self.client.before_prompt("cabbage")["hits"], [])
        self.assertEqual(self.inputs.count("单车"), 1)
        self.writer.capture("old", "trip", messages("potato"))
        self.assertEqual(self.client.before_prompt("bicycle")["hits"], [])
        self.assertEqual(len(self.client.before_prompt("potato")["hits"]), 1)
        self.db.revoke(hit["id"])
        self.assertEqual(self.client.before_prompt("potato")["hits"], [])
        self.assertEqual(self.index.cache, {})

    def test_authorize_before_encoding(self):
        SharedMemory(self.db, "one", "hidden").capture("x", "t", messages("private"))
        SharedMemory(self.db, "two", "gamma").capture("y", "t", messages("secret"))
        self.client.before_prompt("bicycle", mode="strict_blind")
        self.client.before_prompt("@trip")
        self.assertEqual(self.inputs, [])
        self.client.before_prompt("bicycle")
        self.assertEqual(self.inputs, ["bicycle", "单车"])
        self.inputs.clear()
        current = SharedMemory(self.db, "one", "alpha", semantic=self.index)
        current.before_prompt("bicycle", current_id="old")
        self.assertNotIn("单车", self.inputs)
        self.assertEqual(current.before_prompt("bicycle", current_id="old")["hits"], [])

    def test_exact_code_lookup_can_skip_inference(self):
        self.writer.capture("old", "trip", messages("在 src/queue.py 查 find_item 函数"))
        for term in ("src/queue.py", "find_item"):
            result = self.client.before_prompt(term)
            self.assertEqual(result["semantic_status"], "exact_lookup")
            self.assertEqual(result["hits"][0]["conversation_id"], "old")
        self.assertFalse(self.inputs)
        for term in ("queue.py", "find_item 哪里调用"):
            self.assertEqual(self.client.before_prompt(term)["semantic_status"], "ok")
        self.writer.capture("second", "test", messages("find_item 也出现在这里"))
        self.assertEqual(self.client.before_prompt("find_item")["semantic_status"], "ok")

    def test_chunk_and_capacity(self):
        self.writer.capture("old", "trip", messages("x"*900 + "单车 banana"))
        self.assertIn("单车", self.client.before_prompt("bicycle")["hits"][0]["text"])
        self.index.capacity = 1
        result = self.client.before_prompt("banana")
        self.assertEqual(result["semantic_status"], "capacity_exceeded")
        self.assertEqual(len(result["hits"]), 1)

    def test_budget_spans_history_and_resumes_without_reencoding(self):
        index = SemanticIndex(self.index.encode, .85, capacity=80, scan_seconds=1)
        self.client.semantic = index
        for i in range(65):
            self.writer.capture(str(i), "test", messages(str(i)))
        self.writer.capture("new", "test", messages("新单车"))
        with patch("memory.semantic.monotonic", side_effect=[0, 2]):
            result = self.client.before_prompt("bicycle")
        self.assertEqual(result["semantic_status"], "partial")
        self.assertEqual({h["conversation_id"] for h in result["hits"]}, {"old", "new"})
        self.assertEqual(len(index.cache), 32)
        result = self.client.before_prompt("bicycle")
        self.assertEqual(result["semantic_status"], "ok")
        self.assertEqual(len(index.cache), 67)
        self.assertEqual(self.inputs.count("单车"), 1)
        self.assertEqual(self.inputs.count("新单车"), 1)
        index.capacity = 12
        result = self.client.before_prompt("bicycle")
        self.assertEqual(result["semantic_status"], "partial")
        self.assertEqual({h["conversation_id"] for h in result["hits"]}, {"old", "new"})
        self.assertEqual(len(index.cache), 12)
        self.db.revoke(result["hits"][0]["id"])
        self.assertEqual(len(self.client.before_prompt("bicycle")["hits"]), 1)

    def test_warm_respects_permissions_and_reuses_vectors(self):
        self.client.semantic = SemanticIndex(self.index.encode, .85, capacity=100, scan_seconds=1)
        SharedMemory(self.db, "one", "hidden").capture("x", "t", messages("private"))
        with patch.object(self.client.semantic, "rank", wraps=self.client.semantic.rank) as rank:
            self.assertEqual(self.client.warm(), "ok")
            self.assertEqual(self.client.warm(), "ok")
            self.assertEqual(rank.call_count, 1)
        self.assertEqual(self.inputs, ["单车"])
        self.writer.capture("old", "trip", messages("new"))
        self.assertEqual(self.client.warm(), "ok")
        self.assertEqual(self.inputs, ["单车", "new"])
        self.assertEqual(self.client.recall("bicycle")["hits"], [])
        self.client.blind = True
        with self.assertRaises(ValueError):
            self.client.warm()

    def test_dominant_template_leaves_room_for_paraphrases(self):
        from memory.semantic import _diverse_candidates

        rows = [{"text": f"{i}分部的图书已经完成登记，请在仓库签字。"} for i in range(900)]
        rows.extend([{"text": "依据信头去重"}, {"text": "异地保存索引"}])
        shortlist = _diverse_candidates(rows)
        self.assertEqual(shortlist[1:], rows[-2:])
        self.assertEqual(shortlist[0]["text"], rows[0]["text"])
        cold = _diverse_candidates(rows[:1], dict(enumerate(rows)))
        self.assertEqual(cold, shortlist[:1])
        index = SemanticIndex(None, .5, reranker=lambda q, texts: [-3] * len(texts),
                              min_relevance=-4.3, min_residual=-2.5)
        self.assertEqual(index.refine("出版社的邮寄地址是什么？", shortlist), [
            dict(row, relevance=-3) for row in rows[-2:]])
        index.reranker = lambda q, texts: [1] * len(texts)
        self.assertEqual(index.refine("哪里确认签收？", shortlist)[0], dict(rows[0], relevance=1))
        self.assertEqual(_diverse_candidates(rows[-3:]), rows[-3:])

    def test_first_batch_keeps_non_template_evidence_without_common_characters(self):
        from random import Random
        from memory.semantic import _prioritize

        keys = list(range(10000))
        chunks = {i: {"text": f"{chr(0x4e00+i)}分部已经处理完毕，请领取{chr(0x4e00+i)}"}
                  for i in keys}
        chunks[4096]["text"] = "锁匙放在门口花盆底下"
        for seed in range(3):
            order = _prioritize(keys, chunks, "进不了家怎么办", Random(seed))
            self.assertIn(4096, order[:32])
            self.assertEqual(sorted(order), keys)

    def test_cold_scan_prioritizes_distinct_and_related_middle_turns(self):
        index = SemanticIndex(self.index.encode, .85, capacity=300, scan_seconds=.5)
        self.client.semantic = index
        for i in range(120):
            text = "单车" if i == 61 else f"票据编号{i}"
            self.writer.capture(str(i), "test", messages(text))
        with patch("memory.semantic.monotonic", side_effect=[0, 2]):
            result = self.client.before_prompt("bicycle")
        self.assertEqual({h["conversation_id"] for h in result["hits"]}, {"old", "61"})
        self.assertEqual(result["semantic_status"], "partial")

    def test_lazy_worker_expiry_and_reuse_of_unchanged_vectors(self):
        (self.root / "modules.json").touch()
        index = local_index(self.root, 0.85)
        self.client.semantic = index
        worker = index.encode.__self__
        with patch("concurrent.futures.ProcessPoolExecutor") as spawn:
            self.client.before_prompt("bicycle", mode="strict_blind")
            self.client.before_prompt("@trip")
            spawn.assert_not_called()
            pool = spawn.return_value
            pool.submit.return_value.result.return_value = [[1, 0]]
            self.assertTrue(self.client.before_prompt("bicycle")["hits"])
            self.assertEqual(pool.submit.call_count, 2)
            self.assertEqual(worker.timer.interval, 300)
            # Expire the worker synchronously without waiting five minutes.
            worker.timer.cancel()
            with patch("memory.semantic.current_thread", return_value=worker.timer):
                worker._expire()
            pool.shutdown.assert_called_once()
            self.assertIsNone(worker.pool)
            self.assertTrue(self.client.before_prompt("bicycle")["hits"])
            worker.timer.cancel()
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(pool.submit.call_count, 3)

    def test_onnx_requires_explicit_role_and_sibling_tokenizer(self):
        encoder = self.root / "encoder.onnx"
        ranker = self.root / "reranker.onnx"
        encoder.touch()
        ranker.touch()
        with self.assertRaises(ValueError):
            local_index(encoder, 0.5)
        (self.root / "tokenizer.json").touch()
        with self.assertRaises(ValueError):
            local_index(ranker, 0.5)
        with self.assertRaises(ValueError):
            local_index(encoder, 0.5, encoder, -4.3)
        with patch("memory.semantic._onnx") as load:
            index = local_index(encoder, 0.5, ranker, -4.3)
            load.assert_not_called()
            self.assertIsNone(index.encode.__self__.pool)
            local_encoder(encoder)
            load.assert_called_once_with(encoder.resolve(), pairs=False)

    def test_failure_and_invalid_settings(self):
        with self.assertRaises(ValueError):
            local_encoder(self.root)
        with self.assertRaises(ValueError):
            SemanticIndex(None, float("nan"))
        self.index.encode = lambda _: [[float("nan")]]
        result = self.client.before_prompt("bicycle")
        self.assertEqual(result, dict(method="lexical", hits=[], semantic_status="encoder_error"))

    def test_relevance_filters_both_channels_and_checks_output(self):
        self.writer.capture("other", "other", messages("单车价格"))
        SharedMemory(self.db, "one", "hidden").capture("secret", "hidden", messages("单车秘密"))
        seen = []

        def score(query, excerpts):
            seen.append((query, set(excerpts)))
            return [2 if t == "单车价格" else -1 for t in excerpts]

        self.client.semantic = SemanticIndex(self.index.encode, 0.85, reranker=score, min_relevance=2)
        self.client.before_prompt("单车", mode="strict_blind")
        self.client.before_prompt("@trip")
        self.assertFalse(seen)
        hit, = self.client.before_prompt("单车")["hits"]
        self.assertEqual((hit["text"], hit["relevance"]), ("单车价格", 2))
        self.assertEqual(seen, [("单车", {"单车", "单车价格"})])
        self.client.semantic.capacity = 0
        result = self.client.before_prompt("单车")
        self.assertEqual(result["semantic_status"], "capacity_exceeded")
        self.assertEqual([h["text"] for h in result["hits"]], ["单车价格"])
        for invalid in ([], [1, float("nan")], [3, 2, 1]):
            self.client.semantic.reranker = lambda q, texts: invalid
            self.assertEqual(self.client.before_prompt("单车"),
                             dict(method="none", semantic_status="reranker_error", hits=[]))

    def test_shared_phrase_alone_cannot_answer_attribute_question(self):
        self.writer.capture("old", "trip", messages("显示器支架只能夹在桌沿。"))
        queries = []

        def score(query, excerpts):
            queries.append(query)
            return [1 if "显示器" in query or "固定" in query else -1]

        self.client.semantic = SemanticIndex(self.index.encode, 0.85, reranker=score, min_relevance=0)
        self.assertFalse(self.client.before_prompt("显示器支架售价多少？")["hits"])
        self.assertEqual(queries, ["显示器支架售价多少？", "售价多少？"])
        hit, = self.client.before_prompt("显示器支架怎么固定？")["hits"]
        self.assertEqual(hit["residual_relevance"], 1)
        exact, = self.client.before_prompt("显示器支架")["hits"]
        self.assertNotIn("residual_relevance", exact)

    def test_separate_shared_nouns_need_attribute_support(self):
        def score(query, texts):
            return [2 if "相机" in query else -3] * len(texts)
        index = SemanticIndex(self.index.encode, .5, reranker=score,
                              min_relevance=-4.3, min_residual=-2.5)
        self.assertEqual(index.refine("相机的背带是什么材质？", [{"text": "相机配有背带。"}]), [])
        self.assertEqual(index.refine("相机的像素是多少？", [{"text": "相机配有背带。"}]), [])
        self.assertTrue(index.refine("相机", [{"text": "相机配有背带。"}]))

    def test_revoke_during_reranking(self):
        mid = self.client.read("trip")["messages"][0]["id"]

        def score(query, excerpts):
            self.db.revoke(mid)
            return [1]

        self.client.semantic = SemanticIndex(self.index.encode, 0.85, reranker=score, min_relevance=0)
        result = self.client.before_prompt("bicycle", include_follow_up=True)
        self.assertEqual(result, dict(method="none", semantic_status="archive_changed", hits=[]))
        self.assertFalse(self.client.semantic.cache)

    def test_concurrent_revoke_drops_pending_results(self):
        mid = self.client.read("trip")["messages"][0]["id"]
        encode = self.index.encode
        def revoke(texts):
            self.db.revoke(mid)
            self.index.encode = encode
            return encode(texts)
        self.index.encode = revoke
        result = self.client.before_prompt("bicycle")
        self.assertEqual(result["semantic_status"], "archive_changed")
        self.assertFalse(result["hits"])
