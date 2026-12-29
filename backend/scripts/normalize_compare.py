"""Offline paired comparison: original query vs normalized query.

Compares first-relevant reciprocal rank (MRR) between raw (un-normalized)
and Hinglish-normalized queries on a small, anonymized fixture set.
Read-only: does not modify any saved results, does not load models,
does not access protected data.

Usage:
    python scripts/normalize_compare.py [--fixtures fixtures/normalize_pairs.json]

Outputs:
    Counts, baseline, treatment, absolute difference, named relative change,
    per-case helpful/unchanged/harmed classification.

Exit codes:
    0 — comparison complete
    2 — fixtures file missing or unreadable
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from api.nlp.query_processor import normalize_text


def load_fixtures(path: Path) -> list[dict]:
    try:
        with path.open() as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"MISSING: {path}", file=sys.stderr)
        sys.exit(2)
    except json.JSONDecodeError as e:
        print(f"INVALID JSON: {path}: {e}", file=sys.stderr)
        sys.exit(2)


def first_relevant_rank(candidate_ids: list[str], relevant_ids: list[str]) -> int | None:
    """Return 1-based rank of first relevant candidate, or None if absent."""
    relevant_set = set(relevant_ids)
    for rank, cid in enumerate(candidate_ids, start=1):
        if cid in relevant_set:
            return rank
    return None


def rr_from_rank(rank: int | None) -> float:
    """Reciprocal rank: 1/rank if found, 0.0 if miss."""
    if rank is None:
        return 0.0
    return 1.0 / rank


def mrr_from_ranks(ranks: list[int | None]) -> float:
    """Mean reciprocal rank over a list of ranks (misses score zero)."""
    if not ranks:
        return 0.0
    return sum(rr_from_rank(r) for r in ranks) / len(ranks)


def classify_case(baseline_rr: float, treatment_rr: float) -> str:
    """Classify a single case as helpful / unchanged / harmed."""
    if treatment_rr > baseline_rr:
        return "helpful"
    if treatment_rr < baseline_rr:
        return "harmed"
    return "unchanged"


def classify_abstention(
    baseline_rr: float, treatment_rr: float, is_unanswerable: bool
) -> str:
    """Classify abstention decision for a case.

    - If the case is unanswerable and both baseline and treatment abstain
      (RR = 0.0 for both), the abstention is "correct".
    - If the case is answerable but the system abstains (RR = 0.0), it's a
      "missed" abstention (failed to find a relevant result).
    - If the case is unanswerable but the system returns a result
      (RR > 0.0), it's a "false positive" (should have abstained).
    - Otherwise, abstention is "not_applicable" (system answered, case is answerable).
    """
    if is_unanswerable:
        if baseline_rr == 0.0 and treatment_rr == 0.0:
            return "correct"
        if baseline_rr > 0.0 or treatment_rr > 0.0:
            return "false_positive"
    else:
        if baseline_rr == 0.0 or treatment_rr == 0.0:
            return "missed"
    return "not_applicable"


def compare_pairs(fixtures: list[dict]) -> dict:
    """Run paired comparison: baseline (raw) vs treatment (normalized).

    Each fixture has:
      - query: original user text
      - normalized_expected: the expected normalized form
      - relevant_ids: candidate IDs considered relevant (ground truth)
      - candidate_ids_baseline: ranked candidate IDs for raw query
      - candidate_ids_treatment: ranked candidate IDs for normalized query
      - is_unanswerable: whether the query has no relevant answer (optional,
        defaults to False). When True, both systems should abstain.
    """
    baseline_ranks: list[int | None] = []
    treatment_ranks: list[int | None] = []
    classifications: list[dict] = []

    for fx in fixtures:
        query = fx.get("query", "")
        relevant_ids = fx.get("relevant_ids", [])
        baseline_ids = fx.get("candidate_ids_baseline", [])
        treatment_ids = fx.get("candidate_ids_treatment", [])
        normalized_expected = fx.get("normalized_expected", "")
        is_unanswerable = fx.get("is_unanswerable", False)

        # Verify normalization produces the expected output.
        normalized_actual = normalize_text(query)
        normalization_ok = normalized_actual == normalized_expected

        baseline_rank = first_relevant_rank(baseline_ids, relevant_ids)
        treatment_rank = first_relevant_rank(treatment_ids, relevant_ids)

        baseline_rr = rr_from_rank(baseline_rank)
        treatment_rr = rr_from_rank(treatment_rank)

        baseline_ranks.append(baseline_rank)
        treatment_ranks.append(treatment_rank)

        entry = {
            "query": query,
            "normalized_expected": normalized_expected,
            "normalized_actual": normalized_actual,
            "normalization_ok": normalization_ok,
            "relevant_ids": relevant_ids,
            "is_unanswerable": is_unanswerable,
            "baseline_rank": baseline_rank,
            "treatment_rank": treatment_rank,
            "baseline_rr": round(baseline_rr, 4),
            "treatment_rr": round(treatment_rr, 4),
            "classification": classify_case(baseline_rr, treatment_rr),
            "abstention": classify_abstention(
                baseline_rr, treatment_rr, is_unanswerable
            ),
        }
        if "human_label" in fx:
            entry["human_label"] = fx["human_label"]
        classifications.append(entry)

    baseline_mrr = mrr_from_ranks(baseline_ranks)
    treatment_mrr = mrr_from_ranks(treatment_ranks)
    absolute_diff = treatment_mrr - baseline_mrr
    relative_change = (
        (absolute_diff / baseline_mrr * 100) if baseline_mrr > 0 else None
    )

    helpful = sum(1 for c in classifications if c["classification"] == "helpful")
    unchanged = sum(1 for c in classifications if c["classification"] == "unchanged")
    harmed = sum(1 for c in classifications if c["classification"] == "harmed")

    correct_abstentions = sum(
        1 for c in classifications if c["abstention"] == "correct"
    )
    missed_abstentions = sum(
        1 for c in classifications if c["abstention"] == "missed"
    )
    false_positive_abstentions = sum(
        1 for c in classifications if c["abstention"] == "false_positive"
    )

    return {
        "n_cases": len(fixtures),
        "baseline_mrr": round(baseline_mrr, 4),
        "treatment_mrr": round(treatment_mrr, 4),
        "absolute_difference": round(absolute_diff, 4),
        "relative_change_percent": (
            round(relative_change, 1) if relative_change is not None else None
        ),
        "helpful": helpful,
        "unchanged": unchanged,
        "harmed": harmed,
        "correct_abstentions": correct_abstentions,
        "missed_abstentions": missed_abstentions,
        "false_positive_abstentions": false_positive_abstentions,
        "classifications": classifications,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Paired comparison: original vs normalized query MRR"
    )
    parser.add_argument(
        "--fixtures",
        default="fixtures/normalize_pairs.json",
        help="Path to fixture JSON",
    )
    args = parser.parse_args()

    fixtures_path = Path(args.fixtures)
    if not fixtures_path.exists():
        print(f"MISSING: {fixtures_path}", file=sys.stderr)
        sys.exit(2)

    fixtures = load_fixtures(fixtures_path)
    result = compare_pairs(fixtures)

    print("# Normalization Paired Comparison Report\n")
    print(f"Fixtures: {fixtures_path}")
    print(f"Cases: {result['n_cases']}")
    print(f"Baseline MRR: {result['baseline_mrr']}")
    print(f"Treatment MRR: {result['treatment_mrr']}")
    print(f"Absolute difference: {result['absolute_difference']}")
    if result["relative_change_percent"] is not None:
        print(f"Relative change: {result['relative_change_percent']}%")
    print(f"Helpful: {result['helpful']}, Unchanged: {result['unchanged']}, Harmed: {result['harmed']}")
    print(
        f"Abstentions: correct={result['correct_abstentions']}, "
        f"missed={result['missed_abstentions']}, "
        f"false_positives={result['false_positive_abstentions']}"
    )

    print("\n## Per-Case Classification\n")
    for c in result["classifications"]:
        print(
            f"- {c['classification']}: \"{c['query']}\" -> "
            f"baseline_rank={c['baseline_rank']}, "
            f"treatment_rank={c['treatment_rank']}, "
            f"baseline_rr={c['baseline_rr']}, "
            f"treatment_rr={c['treatment_rr']}, "
            f"normalization_ok={c['normalization_ok']}"
        )


if __name__ == "__main__":
    main()
