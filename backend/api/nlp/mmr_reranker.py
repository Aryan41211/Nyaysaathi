"""Maximal Marginal Relevance (MMR) diversity re-ranking for NyaySaathi.

MMR re-ranks retrieval candidates to balance relevance to the query with
diversity among the selected documents, reducing redundant results in the
top-k. For a candidate document ``d`` and an already-selected set ``S``:

    MMR(d) = lambda * relevance(q, d) - (1 - lambda) * max_{d' in S} similarity(d, d')

where ``lambda`` in [0, 1] controls the relevance/diversity tradeoff:
- lambda = 1.0 : pure relevance ranking (no diversity pressure).
- lambda = 0.0 : pure diversity selection.

This module is a pure function: it takes pre-computed relevance scores and a
pre-computed cosine-similarity matrix, performs no model loading, no I/O, and
is deterministic for a fixed input (ties broken by original rank order).

References:
- Carbonell & Goldstein, "The Use of MMR, Diversity-Based Reranking for
  Reordering Documents and Producing Summaries" (SIGIR 1998).
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


def _cosine_similarity_matrix(embeddings: np.ndarray) -> np.ndarray:
    """Compute pairwise cosine similarity between rows of ``embeddings``.

    Rows are assumed to be L2-normalized; if not, they are normalized here.
    Returns a symmetric (n, n) matrix with 1.0 on the diagonal.
    """
    emb = np.asarray(embeddings, dtype="float32")
    norms = np.linalg.norm(emb, axis=1, keepdims=True)
    norms = np.where(norms == 0.0, 1.0, norms)
    emb = emb / norms
    sim = emb @ emb.T
    # Clip small numerical errors to [-1, 1].
    sim = np.clip(sim, -1.0, 1.0)
    return sim


def mmr_rerank(
    relevance_scores: Sequence[float],
    similarity_matrix: np.ndarray,
    candidate_indices: Sequence[int],
    *,
    lambda_param: float = 0.7,
    top_k: int | None = None,
    already_selected: Optional[Sequence[int]] = None,
) -> List[int]:
    """Re-rank candidate documents using Maximal Marginal Relevance.

    Greedy selection: start from ``already_selected`` (or the single most
    relevant candidate), then repeatedly add the candidate with the highest
    MMR score until ``top_k`` documents are selected or no candidates remain.

    Args:
        relevance_scores: Relevance score for every document index (aligned
            with ``similarity_matrix`` rows/cols). Higher = more relevant.
        similarity_matrix: Square (n, n) cosine-similarity matrix over all
            documents. Rows/cols aligned with ``relevance_scores``.
        candidate_indices: Document indices eligible for selection.
        lambda_param: Relevance/diversity tradeoff in [0, 1].
        top_k: Number of documents to select. If None, selects all candidates.
        already_selected: Pre-selected document indices (in selection order).

    Returns:
        Selected document indices in MMR selection order.
    """
    if not candidate_indices:
        return []

    lambda_param = float(min(max(lambda_param, 0.0), 1.0))
    sim = np.asarray(similarity_matrix, dtype="float32")
    rel = {int(i): float(relevance_scores[int(i)]) for i in candidate_indices}

    top_k = top_k or len(candidate_indices)
    top_k = min(top_k, len(candidate_indices))

    selected: List[int] = list(already_selected or [])
    # Start from the most relevant candidate if nothing pre-selected.
    if not selected:
        best = max(candidate_indices, key=lambda i: rel.get(i, 0.0))
        selected = [int(best)]

    remaining = [int(i) for i in candidate_indices if i not in selected]

    while len(selected) < top_k and remaining:
        best_candidate = None
        best_score = None
        for cand in remaining:
            # Max similarity to any already-selected document.
            max_sim = 0.0
            for sel in selected:
                s = float(sim[cand, sel])
                if s > max_sim:
                    max_sim = s
            relevance = rel.get(cand, 0.0)
            score = lambda_param * relevance - (1.0 - lambda_param) * max_sim
            if best_score is None or score > best_score:
                best_score = score
                best_candidate = cand
        if best_candidate is None:
            break
        selected.append(best_candidate)
        remaining.remove(best_candidate)

    return selected


def mmr_rerank_from_embeddings(
    query_embedding: np.ndarray,
    doc_embeddings: np.ndarray,
    doc_indices: Sequence[int],
    *,
    lambda_param: float = 0.7,
    top_k: int | None = None,
) -> List[int]:
    """Convenience: MMR re-ranking from raw query and document embeddings.

    Relevance is cosine similarity between the query embedding and each doc
    embedding. Diversity is pairwise cosine similarity between doc embeddings.

    Args:
        query_embedding: 1-D array, the query's embedding vector.
        doc_embeddings: 2-D array (n_docs, dim) of document embeddings.
        doc_indices: Document indices eligible for selection (aligned with
            rows of ``doc_embeddings``).
        lambda_param: Relevance/diversity tradeoff in [0, 1].
        top_k: Number of documents to select.

    Returns:
        Selected document indices in MMR selection order.
    """
    q = np.asarray(query_embedding, dtype="float32").ravel()
    docs = np.asarray(doc_embeddings, dtype="float32")

    # Relevance: cosine similarity between query and each document.
    q_norm = np.linalg.norm(q)
    q_norm = q_norm if q_norm > 0.0 else 1.0
    doc_norms = np.linalg.norm(docs, axis=1, keepdims=True)
    doc_norms = np.where(doc_norms == 0.0, 1.0, doc_norms)
    docs_norm = docs / doc_norms
    q_normed = q / q_norm
    relevance = docs_norm @ q_normed
    relevance = np.clip(relevance, -1.0, 1.0)

    similarity = _cosine_similarity_matrix(docs)
    indices = [int(i) for i in doc_indices]
    return mmr_rerank(relevance, similarity, indices, lambda_param=lambda_param, top_k=top_k)


def mmr_diversity_score(
    selected_indices: Sequence[int],
    similarity_matrix: np.ndarray,
) -> float:
    """Average pairwise cosine similarity among selected documents.

    Lower = more diverse. Useful as a diagnostic to confirm MMR reduces
    redundancy relative to pure relevance ranking.
    """
    idx = [int(i) for i in selected_indices]
    if len(idx) < 2:
        return 0.0
    sim = np.asarray(similarity_matrix, dtype="float32")
    vals = []
    for i in range(len(idx)):
        for j in range(i + 1, len(idx)):
            vals.append(float(sim[idx[i], idx[j]]))
    return float(sum(vals) / len(vals)) if vals else 0.0
