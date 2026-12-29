"""Regression checks for the offline retrieval evaluation, without model downloads."""
import unittest

from memory.semantic import SemanticIndex
from tests import recall_benchmark as bench


class RecallEvaluation(unittest.TestCase):
    def test_separate_questions_and_denominators(self):
        dev = {q for _, q in bench.CASES} | set(bench.NEGATIVES)
        unseen = {q for _, q in bench.HOLDOUT} | set(bench.HARD_NEGATIVES)
        self.assertTrue(dev.isdisjoint(unseen))
        previous = dev | unseen | {q for row in bench.CORRECTIONS for q in row[2:]}
        self.assertTrue(previous.isdisjoint(q for row in bench.REVIEW for q in row[2:]))
        previous.update(q for row in bench.REVIEW for q in row[2:])
        previous.update(q for row in bench.PAIRED for q in row[1:])
        self.assertTrue(previous.isdisjoint(q for row in bench.CONVERSION for q in row[1:]))
        for options in ({}, {"holdout": True}, {"corrections": True}, {"review": True}, {"conversion": True}):
            report = bench.run(**options)
            self.assertFalse(any(report["shared_terms"]))
            self.assertEqual(report["positive_count"], len(report["target_ranks"]))
            counts = report["negative_hit_counts"]
            self.assertEqual(report["negative_count"], len(counts))
            self.assertEqual(report["negative_queries_with_hits"], sum(n > 0 for n in counts))
            self.assertEqual(report["first_query_ms"], report["elapsed_ms"][0])

    def test_paired_questions_share_a_topic(self):
        report = bench.run(paired=True)
        self.assertEqual(report["suite"], "paired")
        self.assertTrue(all(report["shared_terms"]))
        self.assertEqual(report["positive_count"], report["negative_count"])
        for text, query, negative in bench.PAIRED:
            self.assertTrue(set(bench._tokens(text)).intersection(
                bench._tokens(query), bench._tokens(negative)))

    def test_ranking_and_cold_cache(self):
        # An artificial oracle checks scoring only. It is never used by the CLI.
        vectors = {}
        for i, pair in enumerate(bench.HOLDOUT):
            for text in pair:
                vectors[text] = [int(j == i) for j in range(len(bench.HOLDOUT)+1)]
        calls = []

        def encode(texts):
            calls.extend(texts)
            return [vectors.get(t, [0]*len(bench.HOLDOUT)+[1]) for t in texts]

        index = SemanticIndex(encode, 0.95)
        for _ in range(2):
            report = bench.run(index, holdout=True)
            self.assertEqual(report["hits_at_1"], len(bench.HOLDOUT))
            self.assertEqual(report["negative_queries_with_hits"], len(bench.HARD_NEGATIVES))
        self.assertEqual(calls.count(bench.HOLDOUT[0][0]), 2)

    def test_correction_requires_expansion_for_old_anchor(self):
        vectors = {}
        size = len(bench.CORRECTIONS)
        for i, (old, correction, query, negative) in enumerate(bench.CORRECTIONS):
            anchor = old if i % 2 == 0 else correction
            vectors[anchor] = vectors[query] = [int(i == j) for j in range(size+1)]

        def encode(texts):
            return [vectors.get(t, [0]*size+[1]) for t in texts]

        report = bench.run(SemanticIndex(encode, 0.95), corrections=True)
        self.assertFalse(any(report["shared_terms"]))
        self.assertEqual(report["semantic_status"], "ok")
        self.assertEqual(report["hits_at_1"], size)
        self.assertEqual(report["corrections_in_hits"], size // 2)
        self.assertEqual(report["corrections_with_follow_up"], size)
        self.assertEqual(report["corrections_after_expand"], size)

    def test_encoder_failure_cannot_masquerade_as_a_score(self):
        with self.assertRaisesRegex(RuntimeError, "encoder_error"):
            bench.run(SemanticIndex(lambda texts: [], 0.7), holdout=True)
