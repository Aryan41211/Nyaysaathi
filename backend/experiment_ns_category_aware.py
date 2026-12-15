"""Controlled experiment: category-aware retrieval for NyaySaathi.

Hypothesis: Predicting the query's legal category and boosting candidates
in the matching category improves Recall@5, especially on human-validated
queries where legal queries are category-specific.

Experimental protocol (no test-set tuning):
- Split auto-generated queries into dev (70%) / test (30%), seed 42.
- Tune boost_factor on dev (0.05, 0.10, 0.15, 0.20).
- Evaluate best boost on held-out test set.
- Apply the SAME boost (no tuning) to human-validated queries.
- Report bootstrap 95% CIs and paired significance vs MPNet baseline.

No human-validated labels are used for tuning. The human-validated set is
held-out entirely.

Usage:
    python experiment_ns_category_aware.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import django

BACKEND = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nyayasaathi.settings.development")
django.setup()

import numpy as np

from api.nlp.category_aware_retrieval import (
    CATEGORY_HINTS,
    apply_category_boost,
    category_aware_rank,
    predict_category,
)
from api.nlp.hybrid_retrieval import HybridRetriever
from api.nlp.semantic_engine import get_semantic_engine
from evaluation import EvalQuery, evaluate_single_query, aggregate
from evaluation.dataset import build_auto_generated_dataset
from evaluation.methodology import (
    bootstrap_ci,
    build_train_val_test_split,
    paired_comparison,
    report_with_ci,
)

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
)

RESULTS_DIR = BACKEND / "experiment_results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

K_VALUES = [1, 3, 5, 10]
N_BOOTSTRAP = 1000
SEED = 42

# Boost factors to tune on dev set (no human-validated labels used).
BOOST_CANDIDATES = [0.05, 0.10, 0.15, 0.20]

# Human-validated dataset path.
HUMAN_VALIDATED_PATH = (
    BACKEND / "evaluation" / "datasets" / "human_validated.json"
)


# ---------------------------------------------------------------------------
# Retrieval functions (return case index strings)
# ---------------------------------------------------------------------------


def load_deduped_cases() -> list:
    engine = get_semantic_engine()
    engine.ensure_ready()
    return engine.get_cases()


def case_to_index(cases: list) -> dict:
    return {
        (
            str(c.get("category", "")).strip().lower(),
            str(c.get("subcategory", "")).strip().lower(),
            str(c.get("problem_description", "")).strip().lower(),
        ): i
        for i, c in enumerate(cases)
    }


class BaselineDenseRetriever:
    """MPNet dense retrieval baseline (current best configuration)."""

    def __init__(self, cases: list, engine):
        self.cases = cases
        self.case_to_index = case_to_index(cases)
        self.engine = engine

    def search(self, query: str, top_k: int = 5) -> list:
        hits = self.engine.search(query, top_k=top_k * 2)
        indices = []
        for hit in hits:
            case = hit["case"]
            key = (
                str(case.get("category", "")).strip().lower(),
                str(case.get("subcategory", "")).strip().lower(),
                str(case.get("problem_description", "")).strip().lower(),
            )
            idx = self.case_to_index.get(key)
            if idx is not None:
                indices.append(str(idx))
        return indices[:top_k]


class CategoryAwareRetriever:
    """MPNet dense retrieval + category-aware boosting."""

    def __init__(self, cases: list, engine, boost_factor: float = 0.15):
        self.cases = cases
        self.case_to_index = case_to_index(cases)
        self.engine = engine
        self.boost_factor = boost_factor

    def search(self, query: str, top_k: int = 5) -> list:
        hits = self.engine.search(query, top_k=top_k * 2)

        # Convert to rank_results-compatible format.
        semantic_hits = [
            {
                "case": hit["case"],
                "semantic_score": float(hit.get("semantic_score", 0.0)),
            }
            for hit in hits
        ]

        # Build processed_query for category-aware ranking.
        from api.nlp.query_processor import process_query_text

        processed = process_query_text(query)

        ranked = category_aware_rank(
            processed, semantic_hits, top_k=top_k,
            boost_factor=self.boost_factor,
        )

        indices = []
        for item in ranked:
            case = item.get("case", {})
            key = (
                str(case.get("category", "")).strip().lower(),
                str(case.get("subcategory", "")).strip().lower(),
                str(case.get("problem_description", "")).strip().lower(),
            )
            idx = self.case_to_index.get(key)
            if idx is not None:
                indices.append(str(idx))
        return indices[:top_k]


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def evaluate_system(
    name: str,
    retrieve_fn,
    queries: list,
) -> dict:
    """Evaluate a retrieval system on a set of queries."""
    per_query = []
    for query in queries:
        retrieved = retrieve_fn(query.query_text, top_k=10)
        result = evaluate_single_query(query, retrieved, k_values=K_VALUES)
        per_query.append(result)

    report = aggregate(per_query, name, queries[0].label_source if queries else "unknown")
    r5 = [r.recall_at_k[5] for r in per_query]
    ci = bootstrap_ci(r5, n_bootstrap=N_BOOTSTRAP, seed=SEED)

    return {
        "metrics": report.metrics,
        "n_queries": report.n_queries,
        "recall_at_5_ci95": {"lo": ci[0], "mean": ci[1], "hi": ci[2]},
        "per_query_recall_at_5": r5,
        "per_query": per_query,
    }


def latency_benchmark(
    name: str,
    retrieve_fn,
    test_queries: list,
    n_runs: int = 3,
) -> dict:
    import statistics

    latencies = []
    for _ in range(n_runs):
        for query in test_queries:
            t0 = time.perf_counter()
            retrieve_fn(query, top_k=5)
            latencies.append((time.perf_counter() - t0) * 1000.0)
    latencies.sort()
    n = len(latencies)
    return {
        "p50_ms": round(latencies[int(n * 0.5)], 2),
        "p95_ms": round(latencies[int(n * 0.95)], 2),
        "p99_ms": round(latencies[int(n * 0.99)], 2),
        "mean_ms": round(sum(latencies) / n, 2),
    }


# ---------------------------------------------------------------------------
# Human-validated dataset loading
# ---------------------------------------------------------------------------


def load_human_validated() -> list:
    if not HUMAN_VALIDATED_PATH.exists():
        return []
    import json as _json

    with open(HUMAN_VALIDATED_PATH, "r", encoding="utf-8") as f:
        data = _json.load(f)

    raw = data.get("queries", data) if isinstance(data, dict) else data
    queries = []
    for q in raw:
        queries.append(
            EvalQuery(
                query_id=q["query_id"],
                query_text=q["query_text"],
                relevant_case_ids=list(q.get("relevant_case_ids", [])),
                relevance_grades=q.get("relevance_grades", {}),
                label_source=q.get("label_source", "human-validated"),
                metadata=q.get("metadata", {}),
            )
        )
    return queries


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    logger.info("Loading corpus")
    cases = load_deduped_cases()
    logger.info("Loaded %d deduplicated cases", len(cases))

    engine = get_semantic_engine()
    engine.ensure_ready()

    baseline = BaselineDenseRetriever(cases, engine)

    # Datasets.
    auto_queries = build_auto_generated_dataset(cases)
    logger.info("Auto-generated queries: %d", len(auto_queries))

    human_queries = load_human_validated()
    logger.info("Human-validated queries: %d", len(human_queries))

    # Train/val/test split on auto-generated queries.
    train_q, val_q, test_q = build_train_val_test_split(
        auto_queries, train_frac=0.6, val_frac=0.2, test_frac=0.2, seed=SEED
    )
    logger.info(
        "Split: train=%d val=%d test=%d",
        len(train_q), len(val_q), len(test_q),
    )

    dev_queries = train_q + val_q  # 80% for dev/tuning
    test_queries = test_q         # 20% held-out for final evaluation

    latency_queries = [q.query_text for q in test_queries[:50]]

    # ------------------------------------------------------------------
    # Tune boost_factor on dev set (auto-generated only)
    # ------------------------------------------------------------------
    logger.info("Tuning boost_factor on dev set (%d queries)", len(dev_queries))

    boost_results = {}
    for boost in BOOST_CANDIDATES:
        retriever = CategoryAwareRetriever(cases, engine, boost_factor=boost)
        ev = evaluate_system(
            f"CategoryAware (boost={boost})", retriever.search, dev_queries
        )
        boost_results[boost] = ev
        logger.info(
            "  boost=%.2f: R@5=%.4f CI95=[%.4f, %.4f]",
            boost,
            ev["metrics"].get("recall@5", 0),
            ev["recall_at_5_ci95"]["lo"],
            ev["recall_at_5_ci95"]["hi"],
        )

    # Select best boost by mean Recall@5 on dev.
    best_boost = max(
        boost_results,
        key=lambda b: boost_results[b]["metrics"].get("recall@5", 0),
    )
    logger.info(
        "Selected boost_factor=%.2f (dev R@5=%.4f)",
        best_boost,
        boost_results[best_boost]["metrics"].get("recall@5", 0),
    )

    # ------------------------------------------------------------------
    # Evaluate on held-out test set (auto-generated)
    # ------------------------------------------------------------------
    logger.info("Evaluating on held-out test set (%d queries)", len(test_queries))

    baseline_ev = evaluate_system(
        "Baseline (MPNet dense)", baseline.search, test_queries
    )
    category_ev = evaluate_system(
        f"CategoryAware (boost={best_boost})",
        CategoryAwareRetriever(cases, engine, boost_factor=best_boost).search,
        test_queries,
    )

    baseline_lat = latency_benchmark(
        "Baseline", baseline.search, latency_queries
    )
    category_lat = latency_benchmark(
        f"CategoryAware (boost={best_boost})",
        CategoryAwareRetriever(cases, engine, boost_factor=best_boost).search,
        latency_queries,
    )

    # Paired significance on held-out test.
    paired = paired_comparison(
        baseline_ev["per_query"], category_ev["per_query"], metric="recall@5"
    )

    # ------------------------------------------------------------------
    # Evaluate on human-validated queries (NO tuning - same boost as test)
    # ------------------------------------------------------------------
    human_results = {}
    if human_queries:
        logger.info("Evaluating on human-validated queries (%d)", len(human_queries))
        human_lat_queries = [q.query_text for q in human_queries[:50]]

        baseline_human = evaluate_system(
            "Baseline (MPNet dense)", baseline.search, human_queries
        )
        category_human = evaluate_system(
            f"CategoryAware (boost={best_boost})",
            CategoryAwareRetriever(cases, engine, boost_factor=best_boost).search,
            human_queries,
        )
        human_lat = latency_benchmark(
            "Baseline", baseline.search, human_lat_queries
        )
        category_human_lat = latency_benchmark(
            f"CategoryAware (boost={best_boost})",
            CategoryAwareRetriever(cases, engine, boost_factor=best_boost).search,
            human_lat_queries,
        )

        human_results = {
            "baseline": baseline_human,
            "category_aware": category_human,
            "baseline_latency": human_lat,
            "category_aware_latency": category_human_lat,
        }

    # ------------------------------------------------------------------
    # Assemble results
    # ------------------------------------------------------------------
    results = {
        "experiment_id": f"ns_category_aware_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}",
        "timestamp": datetime.now(UTC).isoformat(),
        "environment": {"python": sys.version, "device": "CPU-only"},
        "dataset": {
            "n_cases": len(cases),
            "n_auto_queries": len(auto_queries),
            "n_dev_queries": len(dev_queries),
            "n_test_queries": len(test_queries),
            "n_human_queries": len(human_queries),
            "label_source_auto": "auto-generated (category proxy, LOW confidence)",
            "label_source_human": "human-validated (0-3 grades, HIGH confidence)",
            "split": "dev 80% / test 20%, seed 42",
        },
        "threshold_tuning": {
            "boost_candidates": BOOST_CANDIDATES,
            "dev_results": {
                str(b): {
                    "recall_at_5": boost_results[b]["metrics"].get("recall@5", 0),
                    "ci95": boost_results[b]["recall_at_5_ci95"],
                }
                for b in BOOST_CANDIDATES
            },
            "selected_boost": best_boost,
        },
        "held_out_test": {
            "baseline": {
                **baseline_ev,
                "latency_ms": baseline_lat,
            },
            "category_aware": {
                **category_ev,
                "latency_ms": category_lat,
            },
            "paired_comparison": {
                "metric": "recall@5",
                "mean_difference": paired["mean_difference"],
                "ci_lower": paired["ci_lower"],
                "ci_upper": paired["ci_upper"],
                "significant": paired["significant"],
                "n_queries": paired["n_queries"],
            },
        },
        "human_validated": human_results,
    }

    out_path = RESULTS_DIR / "ns_category_aware.json"

    # Convert EvalResult objects to plain dicts for JSON serialization.
    def _convert(obj):
        if isinstance(obj, dict):
            return {k: _convert(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_convert(v) for v in obj]
        from dataclasses import is_dataclass
        if is_dataclass(obj):
            return asdict(obj)
        return obj

    serializable = _convert(results)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(serializable, f, indent=2)
    logger.info("Results saved to %s", out_path)

    # Print summary.
    print("\n" + "=" * 80)
    print("NyaySaathi — Category-Aware Retrieval Experiment")
    print("=" * 80)
    print(f"Model: MPNet (all-mpnet-base-v2, 768d) | Device: CPU-only")
    print(f"Dev queries: {len(dev_queries)} | Test queries: {len(test_queries)}")
    print(f"Human-validated queries: {len(human_queries)}")
    print()
    print("Boost tuning on dev set (auto-generated):")
    print("-" * 80)
    for b in BOOST_CANDIDATES:
        r = boost_results[b]["metrics"].get("recall@5", 0)
        ci = boost_results[b]["recall_at_5_ci95"]
        marker = " <-- SELECTED" if b == best_boost else ""
        print(f"  boost={b:.2f}: R@5={r:.4f} CI95=[{ci['lo']:.4f}, {ci['hi']:.4f}]{marker}")
    print()
    print("Held-out test set (auto-generated, 20% held-out):")
    print("-" * 80)
    bm = baseline_ev["metrics"]
    cm = category_ev["metrics"]
    print(f"  Baseline (MPNet dense):  R@5={bm.get('recall@5',0):.4f} "
          f"CI95=[{baseline_ev['recall_at_5_ci95']['lo']:.4f}, {baseline_ev['recall_at_5_ci95']['hi']:.4f}]")
    print(f"  Category-aware (boost={best_boost}): R@5={cm.get('recall@5',0):.4f} "
          f"CI95=[{category_ev['recall_at_5_ci95']['lo']:.4f}, {category_ev['recall_at_5_ci95']['hi']:.4f}]")
    print(f"  Paired difference: {paired['mean_difference']:+.4f} "
          f"CI95=[{paired['ci_lower']:+.4f}, {paired['ci_upper']:+.4f}] "
          f"{'SIGNIFICANT' if paired['significant'] else 'not significant'}")
    print()
    print("Human-validated (90 queries, NO tuning, same boost as test):")
    print("-" * 80)
    if human_queries:
        bh = baseline_human["metrics"]
        ch = category_human["metrics"]
        print(f"  Baseline (MPNet dense):  R@5={bh.get('recall@5',0):.4f} "
              f"CI95=[{baseline_human['recall_at_5_ci95']['lo']:.4f}, {baseline_human['recall_at_5_ci95']['hi']:.4f}]")
        print(f"  Category-aware (boost={best_boost}): R@5={ch.get('recall@5',0):.4f} "
              f"CI95=[{category_human['recall_at_5_ci95']['lo']:.4f}, {category_human['recall_at_5_ci95']['hi']:.4f}]")
    print("=" * 80 + "\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
