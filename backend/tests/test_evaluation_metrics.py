"""Unit tests for NyaySaathi retrieval evaluation metrics.

Tests the core metric functions: recall_at_k, precision_at_k, mrr, ndcg_at_k.
These are pure functions and do not require Django or the ML model.
"""

from __future__ import annotations

import math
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

from evaluation import recall_at_k, precision_at_k, mrr, ndcg_at_k, EvalQuery, evaluate_single_query


class RecallAtKTest(TestCase):
    """Tests for recall_at_k metric."""

    def test_recall_at_k_partial(self):
        """Some relevant items retrieved within k."""
        result = recall_at_k([True, False, True, False, False], k=3, n_relevant=4)
        self.assertAlmostEqual(result, 2 / 4)

    def test_recall_at_k_all_retrieved(self):
        """All relevant items retrieved within k."""
        result = recall_at_k([True, True, False, False], k=4, n_relevant=2)
        self.assertAlmostEqual(result, 1.0)

    def test_recall_at_k_no_relevant(self):
        """No relevant items in the corpus."""
        result = recall_at_k([False, False, False], k=3, n_relevant=0)
        self.assertAlmostEqual(result, 0.0)

    def test_recall_at_k_empty(self):
        """Empty retrieved list."""
        result = recall_at_k([], k=5, n_relevant=3)
        self.assertAlmostEqual(result, 0.0)

    def test_recall_at_k_k_larger_than_list(self):
        """k larger than number of retrieved items."""
        result = recall_at_k([True, False], k=10, n_relevant=2)
        self.assertAlmostEqual(result, 0.5)


class PrecisionAtKTest(TestCase):
    """Tests for precision_at_k metric."""

    def test_precision_at_k_partial(self):
        """Some retrieved items are relevant."""
        result = precision_at_k([True, False, True, False], k=4)
        self.assertAlmostEqual(result, 0.5)

    def test_precision_at_k_all_relevant(self):
        """All retrieved items are relevant."""
        result = precision_at_k([True, True, True], k=3)
        self.assertAlmostEqual(result, 1.0)

    def test_precision_at_k_none_relevant(self):
        """No retrieved items are relevant."""
        result = precision_at_k([False, False, False], k=3)
        self.assertAlmostEqual(result, 0.0)

    def test_precision_at_k_k_zero(self):
        """k=0 should return 0."""
        result = precision_at_k([True, True], k=0)
        self.assertAlmostEqual(result, 0.0)


class MRRTest(TestCase):
    """Tests for MRR metric."""

    def test_mrr_first_relevant(self):
        """First item is relevant."""
        result = mrr([True, False, False])
        self.assertAlmostEqual(result, 1.0)

    def test_mrr_second_relevant(self):
        """Second item is first relevant."""
        result = mrr([False, True, False])
        self.assertAlmostEqual(result, 0.5)

    def test_mrr_third_relevant(self):
        """Third item is first relevant."""
        result = mrr([False, False, True])
        self.assertAlmostEqual(result, 1.0 / 3.0)

    def test_mrr_no_relevant(self):
        """No relevant items."""
        result = mrr([False, False, False])
        self.assertAlmostEqual(result, 0.0)

    def test_mrr_empty(self):
        """Empty list."""
        result = mrr([])
        self.assertAlmostEqual(result, 0.0)


class NDCGAtKTest(TestCase):
    """Tests for nDCG@k metric."""

    def test_ndcg_at_k_perfect(self):
        """Perfect ranking: all relevant items at top."""
        result = ndcg_at_k([True, True, True], k=3, n_relevant=3)
        self.assertAlmostEqual(result, 1.0)

    def test_ndcg_at_k_no_relevant(self):
        """No relevant items."""
        result = ndcg_at_k([False, False], k=2, n_relevant=0)
        self.assertAlmostEqual(result, 0.0)

    def test_ndcg_at_k_empty(self):
        """Empty retrieved list."""
        result = ndcg_at_k([], k=5, n_relevant=3)
        self.assertAlmostEqual(result, 0.0)

    def test_ndcg_at_k_partial(self):
        """Partial relevance at various positions."""
        result = ndcg_at_k([True, False, True], k=3, n_relevant=2)
        dcg = 1.0 / math.log2(2) + 1.0 / math.log2(4)
        idcg = 1.0 / math.log2(2) + 1.0 / math.log2(3)
        expected = dcg / idcg
        self.assertAlmostEqual(result, expected, places=2)


class EvaluateSingleQueryTest(TestCase):
    """Tests for evaluate_single_query."""

    def test_evaluate_single_query_basic(self):
        """Basic evaluation with some relevant items retrieved."""
        query = EvalQuery(
            query_id="q1",
            query_text="test query",
            relevant_case_ids=["0", "1", "2"],
            label_source="auto-generated",
        )
        result = evaluate_single_query(query, ["0", "3", "1", "4", "2"], k_values=[1, 3, 5])

        self.assertEqual(result.query_id, "q1")
        self.assertEqual(result.ranked_relevant, [True, False, True, False, True])
        self.assertAlmostEqual(result.recall_at_k[1], 1 / 3)
        self.assertAlmostEqual(result.recall_at_k[3], 2 / 3)
        self.assertAlmostEqual(result.recall_at_k[5], 1.0)
        self.assertAlmostEqual(result.precision_at_k[1], 1.0)
        self.assertAlmostEqual(result.precision_at_k[3], 2 / 3)
        self.assertAlmostEqual(result.precision_at_k[5], 0.6)
        self.assertAlmostEqual(result.mrr, 1.0)

    def test_evaluate_single_query_no_relevant_retrieved(self):
        """No relevant items in the retrieved list."""
        query = EvalQuery(
            query_id="q2",
            query_text="test query",
            relevant_case_ids=["5", "6"],
            label_source="auto-generated",
        )
        result = evaluate_single_query(query, ["0", "1", "2"], k_values=[1, 3, 5])

        self.assertEqual(result.ranked_relevant, [False, False, False])
        self.assertAlmostEqual(result.recall_at_k[5], 0.0)
        self.assertAlmostEqual(result.mrr, 0.0)

    def test_evaluate_single_query_empty_relevant(self):
        """No relevant cases defined for the query."""
        query = EvalQuery(
            query_id="q3",
            query_text="test query",
            relevant_case_ids=[],
            label_source="auto-generated",
        )
        result = evaluate_single_query(query, ["0", "1"], k_values=[1, 5])
        self.assertAlmostEqual(result.recall_at_k[1], 0.0)
        self.assertAlmostEqual(result.ndcg_at_k[1], 0.0)
