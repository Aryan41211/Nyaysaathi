"""Controlled retrieval experiment for NyaySaathi.

Compares TF-IDF, BM25, dense (MPNet), and hybrid retrieval using
auto-generated labels with train/val/test splits, bootstrap confidence
intervals, and paired comparisons. Results are saved to JSON for
reproducibility.

Usage:
    python scripts/run_controlled_experiment.py
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import os
import django

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nyayasaathi.settings.development")
django.setup()

from api.data_loader import CASES
from api.nlp.bm25_index import BM25Index
from api.nlp.hybrid_retrieval import HybridRetriever
from api.nlp.semantic_engine import get_semantic_engine
from api.search_engine import simple_search
from evaluation import (
    EvalQuery,
    aggregate,
    evaluate_single_query,
)
from evaluation.dataset import build_auto_generated_dataset
from evaluation.methodology import (
    bootstrap_ci,
    build_train_val_test_split,
    paired_comparison,
    report_with_ci,
)

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

RESULTS_DIR = BACKEND / "experiment_results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

K_VALUES = [1, 3, 5, 10]
N_BOOTSTRAP = 1000
SEED = 42


def _retrieve_tfidf(query_text: str, top_k: int = 10) -> list:
    results = simple_search(query_text)
    indices = []
    # simple_search returns case dicts; match by content to CASES
    case_to_idx = {
        (str(c.get("category", "")).strip().lower(),
         str(c.get("subcategory", "")).strip().lower(),
         str(c.get("problem_description", "")).strip().lower()): i
        for i, c in enumerate(CASES)
    }
    for case in results:
        key = (
            str(case.get("category", "")).strip().lower(),
            str(case.get("subcategory", "")).strip().lower(),
            str(case.get("problem_description", "")).strip().lower(),
        )
        if key in case_to_idx:
            indices.append(str(case_to_idx[key]))
    return indices[:top_k]


def _retrieve_bm25(query_text: str, bm25_index: BM25Index, top_k: int = 10) -> list:
    results = bm25_index.search(query_text, top_k=top_k * 2)
    case_to_idx = {
        (str(c.get("category", "")).strip().lower(),
         str(c.get("subcategory", "")).strip().lower(),
         str(c.get("problem_description", "")).strip().lower()): i
        for i, c in enumerate(CASES)
    }
    indices = []
    for doc in results:
        key = (
            str(doc.get("category", "")).strip().lower(),
            str(doc.get("subcategory", "")).strip().lower(),
            str(doc.get("problem_description", "")).strip().lower(),
        )
        if key in case_to_idx:
            indices.append(str(case_to_idx[key]))
    return indices[:top_k]


def _retrieve_dense(query_text: str, engine, top_k: int = 10) -> list:
    hits = engine.search(query_text, top_k=top_k * 2)
    case_to_idx = {
        (str(c.get("category", "")).strip().lower(),
         str(c.get("subcategory", "")).strip().lower(),
         str(c.get("problem_description", "")).strip().lower()): i
        for i, c in enumerate(CASES)
    }
    indices = []
    for hit in hits:
        case = hit["case"]
        key = (
            str(case.get("category", "")).strip().lower(),
            str(case.get("subcategory", "")).strip().lower(),
            str(case.get("problem_description", "")).strip().lower(),
        )
        if key in case_to_idx:
            indices.append(str(case_to_idx[key]))
    return indices[:top_k]


def _retrieve_hybrid(query_text: str, hybrid: HybridRetriever, top_k: int = 10) -> list:
    results = hybrid.search(query_text, top_k=top_k * 2)
    case_to_idx = {
        (str(c.get("category", "")).strip().lower(),
         str(c.get("subcategory", "")).strip().lower(),
         str(c.get("problem_description", "")).strip().lower()): i
        for i, c in enumerate(CASES)
    }
    indices = []
    for case in results:
        key = (
            str(case.get("category", "")).strip().lower(),
            str(case.get("subcategory", "")).strip().lower(),
            str(case.get("problem_description", "")).strip().lower(),
        )
        if key in case_to_idx:
            indices.append(str(case_to_idx[key]))
    return indices[:top_k]


def _measure_latency(retrieve_fn, query_texts: list, top_k: int = 5, n_warmup: int = 3) -> dict:
    """Measure p50/p95/p99 latency for a retrieval function."""
    # Warmup
    for q in query_texts[:n_warmup]:
        retrieve_fn(q, top_k)

    latencies = []
    for q in query_texts:
        start = time.perf_counter()
        retrieve_fn(q, top_k)
        elapsed = (time.perf_counter() - start) * 1000  # ms
        latencies.append(elapsed)

    latencies.sort()
    n = len(latencies)
    return {
        "p50_ms": round(latencies[int(n * 0.5)], 2),
        "p95_ms": round(latencies[int(n * 0.95)], 2),
        "p99_ms": round(latencies[int(n * 0.99)], 2),
        "mean_ms": round(sum(latencies) / n, 2),
        "min_ms": round(latencies[0], 2),
        "max_ms": round(latencies[-1], 2),
        "n_samples": n,
    }


def run_experiment() -> dict:
    """Run the full controlled experiment."""
    logger.info("Loading %d cases", len(CASES))

    # Build evaluation dataset (auto-generated labels).
    queries = build_auto_generated_dataset(CASES)
    logger.info("Built %d auto-generated evaluation queries", len(queries))

    # Split into train/val/test (test set used for final comparison).
    train_q, val_q, test_q = build_train_val_test_split(
        queries, train_frac=0.6, val_frac=0.2, test_frac=0.2, seed=SEED
    )
    logger.info(
        "Split: train=%d val=%d test=%d",
        len(train_q), len(val_q), len(test_q),
    )

    # Initialize retrieval systems.
    engine = get_semantic_engine()
    engine.ensure_ready()
    bm25_index = BM25Index(CASES)
    hybrid = HybridRetriever(
        semantic_engine=engine,
        bm25_index=bm25_index,
        use_tfidf=True,
        use_bm25=True,
        use_dense=True,
        top_k=5,
        fusion="weighted",
        weights={"tfidf": 0.1, "bm25": 0.2, "dense": 0.7},
    )

    # Define retrieval functions.
    systems = {
        "TF-IDF": lambda q, k: _retrieve_tfidf(q, top_k=k),
        "BM25": lambda q, k: _retrieve_bm25(q, bm25_index, top_k=k),
        "Dense (MPNet 768d)": lambda q, k: _retrieve_dense(q, engine, top_k=k),
        "Hybrid (TF-IDF+BM25+Dense)": lambda q, k: _retrieve_hybrid(q, hybrid, top_k=k),
    }

    # Test queries for latency measurement.
    latency_queries = [q.query_text for q in test_q[:50]]

    results = {
        "experiment_id": f"nyaysaathi_controlled_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}",
        "timestamp": datetime.now(UTC).isoformat(),
        "environment": {
            "python": sys.version,
            "django": django.get_version(),
            "device": "CPU-only",
        },
        "dataset": {
            "n_cases": len(CASES),
            "n_evaluation_queries": len(queries),
            "n_train": len(train_q),
            "n_val": len(val_q),
            "n_test": len(test_q),
            "label_source": "auto-generated (category proxy)",
            "label_confidence": "LOW",
        },
        "systems": {},
        "paired_comparisons": {},
        "latency": {},
    }

    # Evaluate each system on the test set.
    for system_name, retrieve_fn in systems.items():
        logger.info("Evaluating %s on %d test queries", system_name, len(test_q))
        per_query = []
        for query in test_q:
            retrieved_ids = retrieve_fn(query.query_text, 10)
            result = evaluate_single_query(query, retrieved_ids, k_values=K_VALUES)
            per_query.append(result)

        report = aggregate(per_query, system_name, "auto-generated")
        report_with_ci_data = report_with_ci(report, n_bootstrap=N_BOOTSTRAP, seed=SEED)

        # Latency measurement.
        latency = _measure_latency(retrieve_fn, latency_queries, top_k=5)

        results["systems"][system_name] = {
            "metrics": report.metrics,
            "metrics_with_ci": report_with_ci_data,
            "latency_ms": latency,
            "n_queries": report.n_queries,
        }

    # Paired comparisons: Dense vs each other system.
    dense_per_query = None
    for system_name, retrieve_fn in systems.items():
        if system_name.startswith("Dense"):
            # Re-run to get per-query results for dense.
            per_query = []
            for query in test_q:
                retrieved_ids = retrieve_fn(query.query_text, 10)
                result = evaluate_single_query(query, retrieved_ids, k_values=K_VALUES)
                per_query.append(result)
            dense_per_query = per_query
            break

    for system_name, retrieve_fn in systems.items():
        if system_name.startswith("Dense"):
            continue
        per_query = []
        for query in test_q:
            retrieved_ids = retrieve_fn(query.query_text, 10)
            result = evaluate_single_query(query, retrieved_ids, k_values=K_VALUES)
            per_query.append(result)

        for metric in ["recall@5", "mrr", "ndcg@5"]:
            comp = paired_comparison(dense_per_query, per_query, metric=metric)
            key = f"Dense vs {system_name}"
            if key not in results["paired_comparisons"]:
                results["paired_comparisons"][key] = {}
            results["paired_comparisons"][key][metric] = comp

    # Save results.
    output_path = RESULTS_DIR / "controlled_experiment.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    logger.info("Results saved to %s", output_path)
    return results


def print_summary(results: dict) -> None:
    """Print a human-readable summary of experiment results."""
    print("\n" + "=" * 80)
    print("NyaySaathi Controlled Retrieval Experiment")
    print("=" * 80)
    print(f"Experiment ID: {results['experiment_id']}")
    print(f"Test queries: {results['dataset']['n_test']}")
    print(f"Label source: {results['dataset']['label_source']}")
    print()

    print(f"{'System':<35} {'R@5':>8} {'P@5':>8} {'MRR':>8} {'nDCG@5':>8} {'p50ms':>8}")
    print("-" * 80)
    for name, data in results["systems"].items():
        m = data["metrics"]
        lat = data["latency_ms"]
        print(
            f"{name:<35} "
            f"{m.get('recall@5', 0):>8.4f} "
            f"{m.get('precision@5', 0):>8.4f} "
            f"{m.get('mrr', 0):>8.4f} "
            f"{m.get('ndcg@5', 0):>8.4f} "
            f"{lat['p50_ms']:>8.2f}"
        )

    print()
    print("Paired Comparisons (Dense vs others):")
    print("-" * 80)
    for pair, metrics in results["paired_comparisons"].items():
        for metric, comp in metrics.items():
            sig = "SIGNIFICANT" if comp["significant"] else "not significant"
            print(
                f"  {pair} [{metric}]: diff={comp['mean_difference']:+.4f} "
                f"CI=[{comp['ci_lower']:+.4f}, {comp['ci_upper']:+.4f}] {sig}"
            )
    print("=" * 80 + "\n")


if __name__ == "__main__":
    results = run_experiment()
    print_summary(results)
