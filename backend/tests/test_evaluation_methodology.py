"""Unit tests for NyaySaathi evaluation methodology utilities.

Tests train/val/test splits, bootstrap confidence intervals, and paired
comparisons. These are pure functions and do not require the ML model.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import django
from django.test import TestCase, override_settings


ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nyayasaathi.settings.development")
django.setup()

from evaluation import EvalQuery, EvalResult
from evaluation.methodology import (
    build_train_val_test_split,
    bootstrap_ci,
    paired_comparison,
)


def _make_query(qid: str, relevant: list) -> EvalQuery:
    """Helper to create an EvalQuery."""
    return EvalQuery(
        query_id=qid,
        query_text=f"query {qid}",
        relevant_case_ids=[str(i) for i in relevant],
        label_source="auto-generated",
    )


class TrainValTestSplitTest(TestCase):
    """Tests for build_train_val_test_split."""

    def test_split_returns_three_lists(self):
        """Split returns exactly three lists."""
        queries = [_make_query(f"q{i}", [i]) for i in range(100)]
        train, val, test = build_train_val_test_split(queries)
        self.assertIsInstance(train, list)
        self.assertIsInstance(val, list)
        self.assertIsInstance(test, list)

    def test_split_covers_all_queries(self):
        """All queries appear in exactly one split."""
        queries = [_make_query(f"q{i}", [i]) for i in range(100)]
        train, val, test = build_train_val_test_split(queries)
        all_ids = {q.query_id for q in train + val + test}
        self.assertEqual(len(all_ids), 100)

    def test_split_no_overlap(self):
        """No query appears in more than one split."""
        queries = [_make_query(f"q{i}", [i]) for i in range(100)]
        train, val, test = build_train_val_test_split(queries)
        train_ids = {q.query_id for q in train}
        val_ids = {q.query_id for q in val}
        test_ids = {q.query_id for q in test}
        self.assertEqual(len(train_ids & val_ids), 0)
        self.assertEqual(len(train_ids & test_ids), 0)
        self.assertEqual(len(val_ids & test_ids), 0)

    def test_split_fractions(self):
        """Split sizes approximately match requested fractions."""
        queries = [_make_query(f"q{i}", [i]) for i in range(1000)]
        train, val, test = build_train_val_test_split(
            queries, train_frac=0.7, val_frac=0.2, test_frac=0.1
        )
        self.assertAlmostEqual(len(train) / 1000, 0.7, delta=0.02)
        self.assertAlmostEqual(len(val) / 1000, 0.2, delta=0.02)
        self.assertAlmostEqual(len(test) / 1000, 0.1, delta=0.02)

    def test_split_invalid_fractions(self):
        """Fractions not summing to 1.0 raise ValueError."""
        queries = [_make_query(f"q{i}", [i]) for i in range(10)]
        with self.assertRaises(ValueError):
            build_train_val_test_split(queries, train_frac=0.5, val_frac=0.3, test_frac=0.3)

    def test_split_deterministic(self):
        """Same seed produces same split."""
        queries = [_make_query(f"q{i}", [i]) for i in range(50)]
        t1, v1, te1 = build_train_val_test_split(queries, seed=42)
        t2, v2, te2 = build_train_val_test_split(queries, seed=42)
        self.assertEqual([q.query_id for q in t1], [q.query_id for q in t2])
        self.assertEqual([q.query_id for q in v1], [q.query_id for q in v2])
        self.assertEqual([q.query_id for q in te1], [q.query_id for q in te2])

    def test_split_empty(self):
        """Empty query list returns three empty lists."""
        train, val, test = build_train_val_test_split([])
        self.assertEqual(train, [])
        self.assertEqual(val, [])
        self.assertEqual(test, [])


class BootstrapCITest(TestCase):
    """Tests for bootstrap_ci."""

    def test_ci_contains_mean(self):
        """CI lower <= mean <= CI upper."""
        values = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        lower, mean, upper = bootstrap_ci(values, n_bootstrap=500, seed=42)
        self.assertLessEqual(lower, mean)
        self.assertLessEqual(mean, upper)

    def test_ci_deterministic(self):
        """Same seed produces same CI."""
        values = [0.1, 0.5, 0.3, 0.8, 0.2]
        l1, m1, u1 = bootstrap_ci(values, n_bootstrap=500, seed=42)
        l2, m2, u2 = bootstrap_ci(values, n_bootstrap=500, seed=42)
        self.assertAlmostEqual(l1, l2)
        self.assertAlmostEqual(m1, m2)
        self.assertAlmostEqual(u1, u2)

    def test_ci_single_value(self):
        """CI on a single value has zero width."""
        values = [0.5]
        lower, mean, upper = bootstrap_ci(values, n_bootstrap=500, seed=42)
        self.assertAlmostEqual(lower, 0.5)
        self.assertAlmostEqual(mean, 0.5)
        self.assertAlmostEqual(upper, 0.5)

    def test_ci_empty_raises(self):
        """Empty values raise ValueError."""
        with self.assertRaises(ValueError):
            bootstrap_ci([], n_bootstrap=500, seed=42)


class PairedComparisonTest(TestCase):
    """Tests for paired_comparison."""

    def _make_result(self, query_id: str, ranked_relevant: list, n_relevant: int) -> EvalResult:
        """Create an EvalResult with given relevance pattern."""
        from evaluation import recall_at_k, precision_at_k, mrr, ndcg_at_k
        recall = {k: recall_at_k(ranked_relevant, k, n_relevant) for k in [1, 3, 5, 10]}
        precision = {k: precision_at_k(ranked_relevant, k) for k in [1, 3, 5, 10]}
        ndcg = {k: ndcg_at_k(ranked_relevant, k, n_relevant) for k in [1, 3, 5, 10]}
        return EvalResult(
            query_id=query_id,
            query_text="test",
            retrieved_case_ids=["x"] * len(ranked_relevant),
            ranked_relevant=ranked_relevant,
            recall_at_k=recall,
            precision_at_k=precision,
            mrr=mrr(ranked_relevant),
            ndcg_at_k=ndcg,
        )

    def test_paired_comparison_basic(self):
        """Basic paired comparison between two systems."""
        results_a = [
            self._make_result("q1", [True, False, False], 2),
            self._make_result("q2", [False, True, False], 2),
        ]
        results_b = [
            self._make_result("q1", [True, True, False], 2),
            self._make_result("q2", [False, False, True], 2),
        ]
        comparison = paired_comparison(results_a, results_b, metric="recall@5")
        self.assertIn("mean_a", comparison)
        self.assertIn("mean_b", comparison)
        self.assertIn("mean_difference", comparison)
        self.assertIn("ci_lower", comparison)
        self.assertIn("ci_upper", comparison)
        self.assertIn("significant", comparison)
        self.assertIn("n_queries", comparison)
        self.assertEqual(comparison["n_queries"], 2)

    def test_paired_comparison_query_mismatch(self):
        """Mismatched query IDs raise ValueError."""
        results_a = [self._make_result("q1", [True, False], 1)]
        results_b = [self._make_result("q2", [True, False], 1)]
        with self.assertRaises(ValueError):
            paired_comparison(results_a, results_b, metric="recall@5")

    def test_paired_comparison_empty(self):
        """Empty results return zeroed comparison."""
        comparison = paired_comparison([], [], metric="recall@5")
        self.assertEqual(comparison["n_queries"], 0)
        self.assertEqual(comparison["mean_difference"], 0.0)
        self.assertFalse(comparison["significant"])

    def test_paired_comparison_significant(self):
        """Large consistent difference is significant."""
        results_a = [
            self._make_result(f"q{i}", [False, False, False], 1)
            for i in range(20)
        ]
        results_b = [
            self._make_result(f"q{i}", [True, False, False], 1)
            for i in range(20)
        ]
        comparison = paired_comparison(results_a, results_b, metric="recall@5")
        self.assertTrue(comparison["significant"])
        self.assertAlmostEqual(comparison["mean_difference"], 1.0)
