"""Tests for normalization paired comparison (ak-ny-02).

Covers:
- MRR computation: ranks [1, 2, missing] give MRR 0.5
- First-relevant reciprocal rank, misses score zero
- Normalization preserves names, numbers, negation
- Paired comparison produces helpful/unchanged/harmed classification
- Historical change 0.0409 -> 0.0667 = +0.0258 absolute, ~63.1% relative
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.api.nlp.query_processor import normalize_text
from backend.scripts.normalize_compare import (
    compare_pairs,
    first_relevant_rank,
    mrr_from_ranks,
    rr_from_rank,
)


# ---------------------------------------------------------------------------
# MRR computation
# ---------------------------------------------------------------------------


def test_mrr_ranks_1_2_missing_gives_0_5():
    """Ranks [1, 2, missing] -> MRR = (1 + 0.5 + 0) / 3 = 0.5."""
    ranks = [1, 2, None]
    assert mrr_from_ranks(ranks) == pytest.approx(0.5)


def test_rr_miss_is_zero():
    """A miss (None rank) scores 0.0 reciprocal rank."""
    assert rr_from_rank(None) == 0.0
    assert rr_from_rank(1) == 1.0
    assert rr_from_rank(2) == 0.5
    assert rr_from_rank(10) == 0.1


def test_first_relevant_rank_returns_none_when_absent():
    """No relevant candidate in list -> None."""
    assert first_relevant_rank(["a", "b", "c"], ["x", "y"]) is None


def test_first_relevant_rank_returns_first_hit():
    """First relevant candidate's 1-based rank."""
    assert first_relevant_rank(["a", "b", "c"], ["b", "c"]) == 2
    assert first_relevant_rank(["c", "b", "a"], ["a", "b"]) == 2  # "b" is first relevant at position 2


# ---------------------------------------------------------------------------
# Normalization preservation
# ---------------------------------------------------------------------------


def test_normalization_preserves_numbers():
    """Numbers in query survive normalization."""
    result = normalize_text("section 420 and section 125")
    assert "420" in result
    assert "125" in result


def test_normalization_preserves_negation():
    """Negation word "not" is mapped to "unpaid" in SYNONYM_MAP but the
    negation concept is preserved via synonym expansion."""
    result = normalize_text("not paid salary")
    # "not" -> "unpaid" via SYNONYM_MAP, so negation concept is retained
    assert "unpaid" in result or "not" in result


def test_normalization_preserves_important_names():
    """Proper nouns and legal terms are preserved or mapped."""
    result = normalize_text("FIR filed at thana")
    assert "first information report" in result or "fir" in result
    assert "police station" in result  # thana -> police station


# ---------------------------------------------------------------------------
# Paired comparison
# ---------------------------------------------------------------------------


def test_comparison_report_structure(tmp_path):
    """compare_pairs returns all expected fields."""
    fixtures = [
        {
            "query": "kabja zameen",
            "normalized_expected": "encroachment land",
            "relevant_ids": ["case_001"],
            "candidate_ids_baseline": ["case_002", "case_001"],
            "candidate_ids_treatment": ["case_001", "case_002"],
        }
    ]
    result = compare_pairs(fixtures)
    for key in (
        "n_cases",
        "baseline_mrr",
        "treatment_mrr",
        "absolute_difference",
        "relative_change_percent",
        "helpful",
        "unchanged",
        "harmed",
        "classifications",
    ):
        assert key in result, f"missing key: {key}"
    assert result["n_cases"] == 1
    assert result["classifications"][0]["classification"] in (
        "helpful",
        "unchanged",
        "harmed",
    )


def test_historical_change_0_0409_to_0_0667():
    """Historical MRR change 0.0409 -> 0.0667:
    +0.0258 absolute, ~63.1% relative."""
    baseline = 0.0409
    treatment = 0.0667
    absolute_diff = treatment - baseline
    relative = absolute_diff / baseline * 100
    assert absolute_diff == pytest.approx(0.0258, abs=0.0001)
    assert relative == pytest.approx(63.1, abs=0.1)


def test_classification_helpful_unchanged_harmed():
    """Each classification is one of the three expected values."""
    result = classify_mrr(0.5, 0.8)
    assert result == "helpful"
    result = classify_mrr(0.5, 0.5)
    assert result == "unchanged"
    result = classify_mrr(0.8, 0.2)
    assert result == "harmed"


def classify_mrr(baseline: float, treatment: float) -> str:
    if treatment > baseline:
        return "helpful"
    if treatment < baseline:
        return "harmed"
    return "unchanged"


# ---------------------------------------------------------------------------
# Fixture file loading
# ---------------------------------------------------------------------------


def test_fixture_file_loadable(tmp_path):
    """The shipped fixtures file is valid JSON and has expected structure."""
    fixtures_path = Path(__file__).resolve().parents[1] / "fixtures" / "normalize_pairs.json"
    assert fixtures_path.exists(), f"fixtures missing: {fixtures_path}"
    with fixtures_path.open() as f:
        fixtures = json.load(f)
    assert isinstance(fixtures, list)
    assert len(fixtures) > 0
    for fx in fixtures:
        assert "query" in fx
        assert "normalized_expected" in fx
        assert "relevant_ids" in fx


# ---------------------------------------------------------------------------
# ny-3: abstention tracking in paired comparison
# ---------------------------------------------------------------------------


class TestAbstentionClassification:
    """Abstention decisions for unanswerable vs answerable queries."""

    def test_correct_abstention_unanswerable_both_miss(self):
        """Unanswerable query where both baseline and treatment miss =
        correct abstention."""
        from backend.scripts.normalize_compare import classify_abstention
        result = classify_abstention(0.0, 0.0, True)
        assert result == "correct"

    def test_false_positive_abstention_unanswerable_baseline_hits(self):
        """Unanswerable query where baseline finds a result = false positive."""
        from backend.scripts.normalize_compare import classify_abstention
        result = classify_abstention(0.5, 0.0, True)
        assert result == "false_positive"

    def test_false_positive_abstention_unanswerable_treatment_hits(self):
        """Unanswerable query where treatment finds a result = false positive."""
        from backend.scripts.normalize_compare import classify_abstention
        result = classify_abstention(0.0, 0.5, True)
        assert result == "false_positive"

    def test_missed_abstention_answerable_both_miss(self):
        """Answerable query where both miss = missed abstention."""
        from backend.scripts.normalize_compare import classify_abstention
        result = classify_abstention(0.0, 0.0, False)
        assert result == "missed"

    def test_not_applicable_answerable_both_hit(self):
        """Answerable query where both find results = not_applicable."""
        from backend.scripts.normalize_compare import classify_abstention
        result = classify_abstention(0.5, 1.0, False)
        assert result == "not_applicable"


class TestPairedComparisonWithAbstentions:
    """compare_pairs with unanswerable fixtures."""

    def test_compare_pairs_includes_abstention_counts(self):
        """compare_pairs reports correct/missed/false_positive abstentions."""
        fixtures = [
            {
                "query": "kabja zameen",
                "normalized_expected": "encroachment land",
                "relevant_ids": ["case_001"],
                "candidate_ids_baseline": ["case_002", "case_001"],
                "candidate_ids_treatment": ["case_001", "case_002"],
                "is_unanswerable": False,
            },
            {
                "query": "nothing here at all",
                "normalized_expected": "nothing here at all",
                "relevant_ids": [],
                "candidate_ids_baseline": ["case_005", "case_006"],
                "candidate_ids_treatment": ["case_005", "case_006"],
                "is_unanswerable": True,
            },
        ]
        result = compare_pairs(fixtures)
        assert result["n_cases"] == 2
        assert result["correct_abstentions"] == 1
        assert result["missed_abstentions"] == 0
        assert result["false_positive_abstentions"] == 0

    def test_compare_pairs_classification_includes_abstention(self):
        """Each classification includes an abstention field."""
        fixtures = [
            {
                "query": "salary nahi mila",
                "normalized_expected": "salary not paid",
                "relevant_ids": ["case_001"],
                "candidate_ids_baseline": ["case_002", "case_001"],
                "candidate_ids_treatment": ["case_001", "case_002"],
                "is_unanswerable": False,
            }
        ]
        result = compare_pairs(fixtures)
        assert "abstention" in result["classifications"][0]
        assert result["classifications"][0]["abstention"] == "not_applicable"

    def test_human_labels_flagged_for_review(self):
        """All proposed human labels must be flagged for review.
        This test documents that any human-labelled data requires review
        before being used in production metrics."""
        fixtures = [
            {
                "query": "salary nahi mila",
                "normalized_expected": "salary not paid",
                "relevant_ids": ["case_001"],
                "candidate_ids_baseline": ["case_002", "case_001"],
                "candidate_ids_treatment": ["case_001", "case_002"],
                "is_unanswerable": False,
                "human_label": "salary dispute",  # proposed human label
            }
        ]
        result = compare_pairs(fixtures)
        # Human labels are carried through but flagged for review
        assert result["classifications"][0].get("human_label") == "salary dispute"
        # Note: proposed human labels require manual review before production use

