"""Unit tests for NyaySaathi query processing and ranking.

Tests normalize_text, tokenize, expand_synonyms, process_query_text,
keyword_overlap_score, and category_relevance_score.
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

from api.nlp.query_processor import (
    normalize_text,
    tokenize,
    expand_synonyms,
    process_query_text,
)
from api.nlp.ranker import keyword_overlap_score, category_relevance_score


class NormalizeTextTest(TestCase):
    """Tests for normalize_text."""

    def test_lowercase(self):
        """Text is lowercased."""
        result = normalize_text("HELLO World")
        self.assertEqual(result, "hello world")

    def test_whitespace_normalized(self):
        """Multiple spaces collapsed to single."""
        result = normalize_text("hello    world")
        self.assertEqual(result, "hello world")

    def test_hinglish_mapping(self):
        """Hinglish terms mapped to English."""
        result = normalize_text("talaq")
        self.assertEqual(result, "divorce")

    def test_hinglish_sentence(self):
        """Hinglish sentence normalized."""
        result = normalize_text("salary nahi mila")
        self.assertEqual(result, "salary not paid")

    def test_special_characters_removed(self):
        """Non-alphanumeric characters removed."""
        result = normalize_text("hello, world!")
        self.assertEqual(result, "hello world")

    def test_empty_string(self):
        """Empty string returns empty string."""
        result = normalize_text("")
        self.assertEqual(result, "")

    def test_only_special_chars(self):
        """String with only special chars returns empty."""
        result = normalize_text("!@#$%")
        self.assertEqual(result, "")


class TokenizeTest(TestCase):
    """Tests for tokenize."""

    def test_basic_tokenize(self):
        """Basic tokenization."""
        tokens = tokenize(normalize_text("salary not paid"))
        self.assertIn("salary", tokens)
        self.assertIn("not", tokens)
        self.assertIn("paid", tokens)

    def test_stopwords_removed(self):
        """Stopwords are removed."""
        tokens = tokenize(normalize_text("the salary is not paid"))
        self.assertNotIn("the", tokens)
        self.assertNotIn("is", tokens)
        self.assertIn("salary", tokens)

    def test_hinglish_stopwords_removed(self):
        """Hinglish stopwords removed."""
        tokens = tokenize(normalize_text("meri salary nahi mila"))
        self.assertNotIn("meri", tokens)
        self.assertIn("salary", tokens)


class ExpandSynonymsTest(TestCase):
    """Tests for expand_synonyms."""

    def test_synonym_expansion(self):
        """Known tokens get synonyms."""
        expanded = expand_synonyms(["fraud"])
        self.assertIn("fraud", expanded)
        self.assertIn("cheating", expanded)
        self.assertIn("cyber fraud", expanded)

    def test_unknown_token(self):
        """Unknown tokens pass through unchanged."""
        expanded = expand_synonyms(["xyzzy"])
        self.assertEqual(expanded, ["xyzzy"])

    def test_no_duplicates(self):
        """No duplicate tokens in output."""
        expanded = expand_synonyms(["fraud", "scam"])
        self.assertEqual(len(expanded), len(set(expanded)))


class ProcessQueryTextTest(TestCase):
    """Tests for process_query_text."""

    def test_returns_dict_with_keys(self):
        """Returns dict with expected keys."""
        result = process_query_text("salary not paid")
        self.assertIn("normalized", result)
        self.assertIn("tokens", result)
        self.assertIn("expanded", result)
        self.assertIn("expanded_text", result)

    def test_empty_query(self):
        """Empty query returns empty normalized text."""
        result = process_query_text("")
        self.assertEqual(result["normalized"], "")
        self.assertEqual(result["tokens"], [])


class KeywordOverlapScoreTest(TestCase):
    """Tests for keyword_overlap_score."""

    def test_full_overlap(self):
        """All query terms present in case text."""
        score = keyword_overlap_score(["salary", "unpaid"], "salary is unpaid")
        self.assertAlmostEqual(score, 1.0)

    def test_partial_overlap(self):
        """Some query terms present."""
        score = keyword_overlap_score(["salary", "unpaid", "fraud"], "salary is unpaid")
        self.assertAlmostEqual(score, 2 / 3)

    def test_no_overlap(self):
        """No query terms present."""
        score = keyword_overlap_score(["fraud", "theft"], "salary is unpaid")
        self.assertAlmostEqual(score, 0.0)

    def test_empty_query_terms(self):
        """Empty query terms returns 0."""
        score = keyword_overlap_score([], "salary is unpaid")
        self.assertAlmostEqual(score, 0.0)


class CategoryRelevanceScoreTest(TestCase):
    """Tests for category_relevance_score."""

    def test_matching_category(self):
        """Query matches category hints."""
        score = category_relevance_score(
            "land boundary dispute", "Land and Property Disputes", "Land Boundary Dispute"
        )
        self.assertGreater(score, 0.0)

    def test_non_matching_category(self):
        """Query doesn't match any category hints."""
        score = category_relevance_score(
            "xyzzy qwerty asdf", "Land and Property Disputes", "Land Boundary Dispute"
        )
        self.assertAlmostEqual(score, 0.0)

    def test_empty_query(self):
        """Empty query returns 0."""
        score = category_relevance_score(
            "", "Land and Property Disputes", "Land Boundary Dispute"
        )
        self.assertAlmostEqual(score, 0.0)
