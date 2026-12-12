"""NyaySaathi — MMR diversity-aware ranking ablation experiment.

Compares, on identical queries and labels:

1. Dense (MPNet 768d) baseline — top-k by relevance.
2. Dense + query expansion (multi-query RRF fusion).
3. Dense + MMR re-ranking (lambda=0.7).
4. Dense + MMR re-ranking (lambda=0.5) — higher diversity pressure.
5. Dense + query expansion + MMR (lambda=0.7).

Evaluated on:
- Auto-generated labels (232 queries, category proxy, LOW confidence).
- Human-validated labels (90 queries, 0-3 grades, HIGH confidence).

Reports per-system metrics with bootstrap 95% CIs, paired significance tests
vs. the baseline, latency, and an MMR diversity diagnostic (average pairwise
cosine similarity among selected docs; lower = more diverse).

No hyperparameters are tuned against the test data; lambda values are fixed
a priori. This is an ablation, not a search.

Usage:
    python experiment_ns_mmr_ablation.py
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
import numpy as np
from sentence_transformers import SentenceTransformer

BACKEND = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nyayasaathi.settings.development")
django.setup()

from api.nlp.hybrid_retrieval import _case_content_key
from api.nlp.mmr_reranker import (
    mmr_rerank,
    mmr_diversity_score,
    _cosine_similarity_matrix,
)
from api.nlp.query_processor import expand_query_variants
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

MPNET = "sentence-transformers/all-mpnet-base-v2"
K_VALUES = [1, 3, 5, 10]
N_BOOTSTRAP = 1000
SEED = 42
MMR_POOL = 50  # candidate pool size for MMR re-ranking

# Lambda values fixed a priori (not tuned on test data).
MMR_LAMBDA_RELEVANCE = 0.7
MMR_LAMBDA_DIVERSITY = 0.5


# ---------------------------------------------------------------------------
# Corpus + embeddings
# ---------------------------------------------------------------------------


def load_deduped_cases() -> list:
    engine = get_semantic_engine()
    engine.ensure_ready()
    return engine.get_cases()


def build_embeddings_and_similarity(cases: list):
    """Compute MPNet embeddings and pairwise cosine similarity for all cases."""
    model = SentenceTransformer(MPNET)
    texts = [c.get("searchable_text", "") for c in cases]
    vecs = model.encode(
        texts, convert_to_numpy=True, normalize_embeddings=True,
        batch_size=32, show_progress_bar=False,
    )
    embeddings = np.asarray(vecs, dtype="float32")
    similarity = _cosine_similarity_matrix(embeddings)
    return model, embeddings, similarity


def case_to_index(cases: list) -> dict:
    return {_case_content_key(c): i for i, c in enumerate(cases)}


# ---------------------------------------------------------------------------
# Retrieval functions (return case index strings)
# ---------------------------------------------------------------------------


class DenseRetriever:
    """Dense MPNet retriever over the deduped corpus."""

    def __init__(self, cases, model, embeddings):
        self.cases = cases
        self.case_to_index = case_to_index(cases)
        self.model = model
        self.embeddings = embeddings

    def _encode(self, query: str) -> np.ndarray:
        return self.model.encode(
            [query], convert_to_numpy=True, normalize_embeddings=True,
        )[0]

    def search(self, query: str, top_k: int = 10):
        qv = self._encode(query)
        sims = self.embeddings @ qv  # cosine (embeddings normalized)
        order = np.argsort(-sims)
        ids, scores = [], []
        for i in order:
            idx = int(i)
            if idx < len(self.cases):
                ids.append(str(idx))
                scores.append(float(sims[idx]))
            if len(ids) >= top_k * 2:
                break
        return ids, scores


def dense_baseline(retriever: DenseRetriever):
    def fn(query: str, top_k: int = 5):
        ids, _ = retriever.search(query, top_k=top_k)
        return ids[:top_k]
    return fn


def dense_mmr(retriever: DenseRetriever, similarity: np.ndarray, lambda_param: float):
    def fn(query: str, top_k: int = 5):
        ids, scores = retriever.search(query, top_k=MMR_POOL)
        cand = [int(i) for i in ids]
        rel = {i: s for i, s in zip(cand, scores)}
        selected = mmr_rerank(
            rel, similarity, cand, lambda_param=lambda_param, top_k=top_k,
        )
        return [str(i) for i in selected]
    return fn


def dense_expansion(retriever: DenseRetriever):
    def fn(query: str, top_k: int = 5):
        variants = expand_query_variants(query, max_variants=5)
        # RRF fuse across variants.
        scores: dict = {}
        k_rrf = 60
        for variant in variants:
            ids, s = retriever.search(variant, top_k=top_k * 2)
            for rank, i in enumerate(ids, start=1):
                idx = int(i)
                scores[idx] = scores.get(idx, 0.0) + 1.0 / (k_rrf + rank)
        fused = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        return [str(i) for i, _ in fused[:top_k]]
    return fn


def dense_expansion_mmr(retriever: DenseRetriever, similarity: np.ndarray, lambda_param: float):
    def fn(query: str, top_k: int = 5):
        variants = expand_query_variants(query, max_variants=5)
        scores: dict = {}
        k_rrf = 60
        for variant in variants:
            ids, s = retriever.search(variant, top_k=top_k * 2)
            for rank, i in enumerate(ids, start=1):
                idx = int(i)
                scores[idx] = scores.get(idx, 0.0) + 1.0 / (k_rrf + rank)
        cand = sorted(scores.keys(), key=lambda i: -scores[i])[:MMR_POOL]
        rel = {i: scores[i] for i in cand}
        selected = mmr_rerank(
            rel, similarity, cand, lambda_param=lambda_param, top_k=top_k,
        )
        return [str(i) for i in selected]
    return fn


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def evaluate_system(name, retrieve_fn, queries):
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


def latency_benchmark(name, retrieve_fn, test_queries, n_runs=3):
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


def diversity_diagnostic(name, retrieve_fn, retriever, similarity, queries, top_k=5):
    """Average pairwise similarity among top-k selected docs (lower=diverse)."""
    vals = []
    for query in queries[: min(50, len(queries))]:
        ids, _ = retriever.search(query.query_text, top_k=MMR_POOL)
        # Re-run the retrieve_fn to get the actual selected set.
        selected = retrieve_fn(query.query_text, top_k=top_k)
        sel_idx = [int(i) for i in selected]
        vals.append(mmr_diversity_score(sel_idx, similarity))
    return float(sum(vals) / len(vals)) if vals else 0.0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    logger.info("Loading corpus")
    cases = load_deduped_cases()
    logger.info("Loaded %d deduplicated cases", len(cases))

    model, embeddings, similarity = build_embeddings_and_similarity(cases)
    logger.info("Computed embeddings %s and similarity matrix", embeddings.shape)

    retriever = DenseRetriever(cases, model, embeddings)

    # Datasets.
    auto_queries = build_auto_generated_dataset(cases)
    logger.info("Auto-generated queries: %d", len(auto_queries))

    human_path = BACKEND / "evaluation" / "datasets" / "human_validated.json"
    human_queries = []
    if human_path.exists():
        import json as _json
        with open(human_path, "r", encoding="utf-8") as _f:
            _human_data = _json.load(_f)
        _human_list = _human_data.get("queries", _human_data) if isinstance(_human_data, dict) else _human_data
        human_queries = [
            EvalQuery(
                query_id=q["query_id"],
                query_text=q["query_text"],
                relevant_case_ids=list(q.get("relevant_case_ids", [])),
                relevance_grades=q.get("relevance_grades", {}),
                label_source=q.get("label_source", "human-validated"),
                metadata=q.get("metadata", {}),
            )
            for q in _human_list
        ]
    logger.info("Human-validated queries: %d", len(human_queries))

    # Train/val/test split for auto-generated (held-out test). Human set too
    # small to split meaningfully; evaluate on all.
    _, _, auto_test = build_train_val_test_split(
        auto_queries, train_frac=0.6, val_frac=0.2, test_frac=0.2, seed=SEED
    )
    logger.info("Auto-generated test split: %d", len(auto_test))

    test_queries_latency = [q.query_text for q in auto_test[:50]]

    systems = {
        "Dense (MPNet baseline)": dense_baseline(retriever),
        "Dense + query expansion (multi-query RRF)": dense_expansion(retriever),
        "Dense + MMR (lambda=0.7)": dense_mmr(
            retriever, similarity, MMR_LAMBDA_RELEVANCE
        ),
        "Dense + MMR (lambda=0.5)": dense_mmr(
            retriever, similarity, MMR_LAMBDA_DIVERSITY
        ),
        "Dense + expansion + MMR (lambda=0.7)": dense_expansion_mmr(
            retriever, similarity, MMR_LAMBDA_RELEVANCE
        ),
    }

    results = {
        "experiment_id": f"nyaysaathi_mmr_ablation_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}",
        "timestamp": datetime.now(UTC).isoformat(),
        "environment": {"python": sys.version, "device": "CPU-only", "model": MPNET},
        "dataset": {
            "n_cases": len(cases),
            "n_auto_queries": len(auto_queries),
            "n_auto_test": len(auto_test),
            "n_human_queries": len(human_queries),
            "label_source_auto": "auto-generated (category proxy, LOW confidence)",
            "label_source_human": "human-validated (0-3 grades, HIGH confidence)",
        },
        "systems": {},
        "paired_comparisons": {},
        "latency": {},
        "diversity": {},
    }

    # Evaluate on auto-generated test set.
    for name, fn in systems.items():
        logger.info("Evaluating %s (auto test)", name)
        ev = evaluate_system(name, fn, auto_test)
        lat = latency_benchmark(name, fn, test_queries_latency)
        div = diversity_diagnostic(name, fn, retriever, similarity, auto_test)
        results["systems"][name] = {
            "label_source": "auto-generated (test split)",
            **ev,
            "latency_ms": lat,
            "diversity_avg_pairwise_sim": round(div, 4),
        }

    # Evaluate on all human-validated queries.
    if human_queries:
        human_latency_queries = [q.query_text for q in human_queries[:50]]
        for name, fn in systems.items():
            logger.info("Evaluating %s (human validated)", name)
            ev = evaluate_system(name, fn, human_queries)
            lat = latency_benchmark(name, fn, human_latency_queries)
            div = diversity_diagnostic(name, fn, retriever, similarity, human_queries)
            if "human_validated" not in results["systems"][name]:
                results["systems"][name]["human_validated"] = {}
            results["systems"][name]["human_validated"] = {
                **ev,
                "latency_ms": lat,
                "diversity_avg_pairwise_sim": round(div, 4),
            }

    # Paired comparisons vs baseline on auto-generated test set.
    baseline_name = "Dense (MPNet baseline)"
    base_ev = results["systems"][baseline_name]
    base_per_query = base_ev["per_query"]
    for name in systems:
        if name == baseline_name:
            continue
        ev = results["systems"][name]
        for metric in ["recall@5", "mrr", "ndcg@5"]:
            comp = paired_comparison(base_per_query, ev["per_query"], metric=metric)
            key = f"{baseline_name} vs {name}"
            results["paired_comparisons"].setdefault(key, {})[metric] = comp

    # Save.
    out_path = RESULTS_DIR / "mmr_ablation.json"

    # Convert EvalResult objects to plain dicts for JSON serialization.
    def _convert_per_query(obj):
        if isinstance(obj, dict):
            for k, v in list(obj.items()):
                if k == "per_query" and isinstance(v, list):
                    obj[k] = [asdict(r) for r in v]
                else:
                    _convert_per_query(v)
        elif isinstance(obj, list):
            for item in obj:
                _convert_per_query(item)

    _convert_per_query(results)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    logger.info("Results saved to %s", out_path)

    # Print summary.
    print_summary(results)
    return 0


def print_summary(results: dict) -> None:
    print("\n" + "=" * 80)
    print("NyaySaathi — MMR Diversity-Aware Ranking Ablation")
    print("=" * 80)
    print(f"Model: {MPNET} | Device: CPU-only | Test queries (auto): {results['dataset']['n_auto_test']}")
    print(f"Human-validated queries: {results['dataset']['n_human_queries']}")
    print()
    print(
        f"{'System':<45} {'R@5':>7} {'CI lo':>7} {'CI hi':>7} {'MRR':>7} {'nDCG@5':>8} {'p50ms':>7} {'divSim':>7}"
    )
    print("-" * 80)
    for name, data in results["systems"].items():
        m = data["metrics"]
        ci = data["recall_at_5_ci95"]
        lat = data["latency_ms"]
        print(
            f"{name:<45} "
            f"{m.get('recall@5',0):>7.4f} {ci['lo']:>7.4f} {ci['hi']:>7.4f} "
            f"{m.get('mrr',0):>7.4f} {m.get('ndcg@5',0):>8.4f} "
            f"{lat['p50_ms']:>7.2f} {data.get('diversity_avg_pairwise_sim',0):>7.4f}"
        )

    print()
    print("Paired comparisons vs Dense (MPNet baseline) — auto-generated test split:")
    print("-" * 80)
    for pair, metrics in results["paired_comparisons"].items():
        for metric, comp in metrics.items():
            sig = "SIGNIFICANT" if comp["significant"] else "not significant"
            print(
                f"  {pair} [{metric}]: diff={comp['mean_difference']:+.4f} "
                f"CI=[{comp['ci_lower']:+.4f}, {comp['ci_upper']:+.4f}] {sig}"
            )

    print()
    print("Human-validated Recall@5 (all 90 queries):")
    print("-" * 80)
    for name, data in results["systems"].items():
        hv = data.get("human_validated")
        if hv:
            m = hv["metrics"]; ci = hv["recall_at_5_ci95"]
            print(
                f"  {name:<45} R@5={m.get('recall@5',0):.4f} "
                f"CI95=[{ci['lo']:.4f}, {ci['hi']:.4f}] MRR={m.get('mrr',0):.4f}"
            )
    print("=" * 80 + "\n")


if __name__ == "__main__":
    sys.exit(main())
