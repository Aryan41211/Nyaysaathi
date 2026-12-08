"""Evaluation methodology utilities for NyaySaathi retrieval.

Provides:
1. Train/validation/test splits for held-out evaluation.
2. Bootstrap confidence intervals for aggregated metrics.
3. Paired comparisons between retrieval systems on identical queries.

All functions are deterministic given a random seed.
"""

from __future__ import annotations

import random
import statistics
from typing import Any, Callable, Dict, List, Tuple

from . import EvalQuery, EvalResult, EvaluationReport


def build_train_val_test_split(
    queries: List[EvalQuery],
    *,
    train_frac: float = 0.6,
    val_frac: float = 0.2,
    test_frac: float = 0.2,
    seed: int = 42,
) -> Tuple[List[EvalQuery], List[EvalQuery], List[EvalQuery]]:
    """Split evaluation queries into train, validation, and test sets.

    Splits are deterministic given the same seed and query order. Queries
    are shuffled once using the seed, then divided by the specified
    fractions. The sum of train_frac, val_frac, and test_frac must be 1.0.

    Args:
        queries: List of evaluation queries to split.
        train_frac: Fraction of queries for training (default 0.6).
        val_frac: Fraction of queries for validation (default 0.2).
        test_frac: Fraction of queries for testing (default 0.2).
        seed: Random seed for reproducibility (default 42).

    Returns:
        Tuple of (train_queries, val_queries, test_queries).

    Raises:
        ValueError: If the fractions do not sum to 1.0.
    """
    if abs(train_frac + val_frac + test_frac - 1.0) > 1e-9:
        raise ValueError(
            f"Fractions must sum to 1.0, got {train_frac + val_frac + test_frac}"
        )

    if not queries:
        return [], [], []

    rng = random.Random(seed)
    shuffled = list(queries)
    rng.shuffle(shuffled)

    n = len(shuffled)
    n_train = int(n * train_frac)
    n_val = int(n * val_frac)
    # test gets the remainder to ensure all queries are assigned
    n_test = n - n_train - n_val

    train = shuffled[:n_train]
    val = shuffled[n_train : n_train + n_val]
    test = shuffled[n_train + n_val :]

    return train, val, test


def bootstrap_ci(
    values: List[float],
    *,
    n_bootstrap: int = 1000,
    seed: int = 42,
    alpha: float = 0.05,
) -> Tuple[float, float, float]:
    """Compute a bootstrap confidence interval for a list of values.

    Resamples with replacement from the input values and computes the mean
    of each resample. The confidence interval is the percentile interval
    at the specified alpha level.

    Args:
        values: List of numeric values (e.g., per-query recall@5).
        n_bootstrap: Number of bootstrap resamples (default 1000).
        seed: Random seed for reproducibility (default 42).
        alpha: Significance level (default 0.05 for 95% CI).

    Returns:
        Tuple of (lower_bound, mean, upper_bound).

    Raises:
        ValueError: If values is empty.
    """
    if not values:
        raise ValueError("Cannot compute CI on empty values")

    rng = random.Random(seed)
    n = len(values)
    bootstrap_means: List[float] = []

    for _ in range(n_bootstrap):
        sample = [rng.choice(values) for _ in range(n)]
        bootstrap_means.append(statistics.mean(sample))

    bootstrap_means.sort()
    lower_idx = int((alpha / 2) * n_bootstrap)
    upper_idx = int((1 - alpha / 2) * n_bootstrap) - 1
    lower_idx = max(0, min(lower_idx, n_bootstrap - 1))
    upper_idx = max(0, min(upper_idx, n_bootstrap - 1))

    mean = statistics.mean(values)
    return (bootstrap_means[lower_idx], mean, bootstrap_means[upper_idx])


def paired_comparison(
    system_a_results: List[EvalResult],
    system_b_results: List[EvalResult],
    metric: str = "recall@5",
) -> Dict[str, Any]:
    """Compare two retrieval systems on identical queries using paired differences.

    Both systems must have been evaluated on the same set of queries (same
    query_ids in the same order). Computes the mean difference in the
    specified metric and a bootstrap confidence interval on the difference.

    Args:
        system_a_results: Per-query results for system A.
        system_b_results: Per-query results for system B.
        metric: Metric name to compare (e.g., "recall@5", "mrr", "ndcg@5").

    Returns:
        Dict with keys:
            - mean_a: Mean metric for system A
            - mean_b: Mean metric for system B
            - mean_difference: mean_b - mean_a
            - ci_lower: Lower bound of 95% CI on the difference
            - ci_upper: Upper bound of 95% CI on the difference
            - significant: Whether the 95% CI excludes zero
            - n_queries: Number of paired queries
            - metric: Metric name used

    Raises:
        ValueError: If the query IDs don't match between systems.
    """
    if len(system_a_results) != len(system_b_results):
        raise ValueError(
            f"Result counts differ: A={len(system_a_results)}, B={len(system_b_results)}"
        )

    # Verify query IDs match (paired comparison requires identical queries).
    for r_a, r_b in zip(system_a_results, system_b_results):
        if r_a.query_id != r_b.query_id:
            raise ValueError(
                f"Query ID mismatch: A={r_a.query_id}, B={r_b.query_id}"
            )

    n = len(system_a_results)
    if n == 0:
        return {
            "mean_a": 0.0,
            "mean_b": 0.0,
            "mean_difference": 0.0,
            "ci_lower": 0.0,
            "ci_upper": 0.0,
            "significant": False,
            "n_queries": 0,
            "metric": metric,
        }

    # Extract metric values per query.
    def _get_metric(result: EvalResult) -> float:
        if metric == "mrr":
            return result.mrr
        if metric.startswith("recall@"):
            k = int(metric.split("@")[1])
            return result.recall_at_k.get(k, 0.0)
        if metric.startswith("precision@"):
            k = int(metric.split("@")[1])
            return result.precision_at_k.get(k, 0.0)
        if metric.startswith("ndcg@"):
            k = int(metric.split("@")[1])
            return result.ndcg_at_k.get(k, 0.0)
        raise ValueError(f"Unknown metric: {metric}")

    values_a = [_get_metric(r) for r in system_a_results]
    values_b = [_get_metric(r) for r in system_b_results]

    mean_a = statistics.mean(values_a)
    mean_b = statistics.mean(values_b)
    differences = [b - a for a, b in zip(values_a, values_b)]
    mean_diff = statistics.mean(differences)

    ci_lower, _, ci_upper = bootstrap_ci(differences, seed=42)
    significant = (ci_lower > 0) or (ci_upper < 0)

    return {
        "mean_a": mean_a,
        "mean_b": mean_b,
        "mean_difference": mean_diff,
        "ci_lower": ci_lower,
        "ci_upper": ci_upper,
        "significant": significant,
        "n_queries": n,
        "metric": metric,
    }


def report_with_ci(
    report: EvaluationReport,
    *,
    n_bootstrap: int = 1000,
    seed: int = 42,
) -> Dict[str, Any]:
    """Enrich an EvaluationReport with bootstrap confidence intervals.

    For each metric in the report, computes per-query values and then a
    bootstrap CI on the mean.

    Args:
        report: EvaluationReport to enrich.
        n_bootstrap: Number of bootstrap resamples (default 1000).
        seed: Random seed for reproducibility (default 42).

    Returns:
        Dict mapping metric name to {lower, mean, upper, ci_width}.
    """
    if not report.per_query:
        return {}

    result: Dict[str, Any] = {}

    # Collect per-query values for each metric.
    metric_values: Dict[str, List[float]] = {}
    for r in report.per_query:
        for k in sorted(r.recall_at_k.keys()):
            key = f"recall@{k}"
            metric_values.setdefault(key, []).append(r.recall_at_k[k])
        for k in sorted(r.precision_at_k.keys()):
            key = f"precision@{k}"
            metric_values.setdefault(key, []).append(r.precision_at_k[k])
        for k in sorted(r.ndcg_at_k.keys()):
            key = f"ndcg@{k}"
            metric_values.setdefault(key, []).append(r.ndcg_at_k[k])
        metric_values.setdefault("mrr", []).append(r.mrr)

    for metric_name, values in metric_values.items():
        ci_lower, mean, ci_upper = bootstrap_ci(
            values, n_bootstrap=n_bootstrap, seed=seed
        )
        result[metric_name] = {
            "lower": ci_lower,
            "mean": mean,
            "upper": ci_upper,
            "ci_width": ci_upper - ci_lower,
        }

    return result
