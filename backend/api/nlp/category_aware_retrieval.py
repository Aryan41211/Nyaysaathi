"""Category-aware retrieval for NyaySaathi.

Predicts the query's legal category from keyword hints and boosts
candidates in the matching category. This is metadata-aware retrieval:
it uses the case's category metadata (already present in the corpus)
to re-rank results, without requiring human relevance labels for tuning.

The boost factor is tuned on a development split of auto-generated
queries and applied unchanged to a held-out test split and to the
human-validated queries. No tuning is performed on human-validated
labels, avoiding evaluation leakage.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

# Extended category hints covering all 10 categories in the corpus.
# Keywords are lowercase substrings matched against the normalized query.
CATEGORY_HINTS: Dict[str, List[str]] = {
    "cyber": [
        "upi", "otp", "phishing", "hack", "online fraud", "cyber",
        "digital scam", "bank account", "unauthorized", "deducted",
    ],
    "land": [
        "land", "zameen", "kabja", "encroachment", "property", "boundary",
        "boundary marker", "neighbour", "encroached",
    ],
    "family": [
        "divorce", "maintenance", "custody", "domestic violence", "shaadi",
        "dowry", "husband", "wife", "in-laws", "harassment",
    ],
    "labour": [
        "salary", "wage", "employer", "job", "termination", "unpaid",
        "non-payment", "non payment", "salary not paid",
    ],
    "police": [
        "fir", "threat", "assault", "harassment", "abuse", "theft",
        "complaint", "station", "lost", "mobile",
    ],
    "government": [
        "ration card", "government scheme", "public service", "pension",
        "aadhaar", "tehsil", "public service issue", "scheme",
    ],
    "environmental": [
        "pollution", "factory", "waste", "river", "chemical", "nuisance",
        "drain", "untreated", "waste",
    ],
    "senior_citizen": [
        "senior", "elderly", "pension", "caregiver", "power of attorney",
        "exploitation", "old age", "financially exploited",
    ],
    "tenant_landlord": [
        "tenant", "landlord", "rent", "deposit", "eviction", "lease",
        "flat", "vacating", "security deposit",
    ],
    "consumer": [
        "consumer", "defective", "product", "warranty", "seller", "refund",
        "complaint", "electronic", "replacement",
    ],
}


def _token_set(text: str) -> set:
    return {token for token in text.lower().split() if token}


def predict_category(query_text: str) -> Tuple[Optional[str], float]:
    """Predict the query's legal category from keyword matching.

    Returns ``(category_name, confidence)`` where ``confidence`` is the
    fraction of matched hints relative to total hints for the best
    matching category. Returns ``(None, 0.0)`` when no hints match.

    This is a deterministic, keyword-based classifier. It does not
    require training data or human labels.
    """
    query_lower = query_text.lower()
    best_category: Optional[str] = None
    best_score = 0.0

    for category, hints in CATEGORY_HINTS.items():
        matched = sum(1 for h in hints if h in query_lower)
        if matched == 0:
            continue
        score = matched / len(hints)
        if score > best_score:
            best_score = score
            best_category = category

    return best_category, best_score


def apply_category_boost(
    ranked_results: List[Dict],
    predicted_category: Optional[str],
    boost_factor: float = 0.15,
) -> List[Dict]:
    """Boost cases whose category matches the predicted query category.

    Adds ``boost_factor`` to the ``final_score`` of cases in the predicted
    category, then re-sorts. Cases not in the predicted category are
    unchanged. The boost is capped at 1.0.

    Args:
        ranked_results: Ranked results from ``rank_results()``, each a dict
            with ``case`` (containing ``category``) and ``final_score``.
        predicted_category: Category name from :func:`predict_category`, or
            ``None`` if no category could be predicted.
        boost_factor: Points to add to matching cases' final score.

    Returns:
        Re-ranked list with category boost applied.
    """
    if not predicted_category:
        return list(ranked_results)

    target = predicted_category.strip().lower()
    boosted: List[Dict] = []

    for item in ranked_results:
        item = dict(item)
        case = item.get("case", {})
        case_category = str(case.get("category", "")).strip().lower()

        if case_category == target:
            item["category_boost"] = boost_factor
            item["final_score"] = min(
                1.0, float(item.get("final_score", 0.0)) + boost_factor
            )
        else:
            item["category_boost"] = 0.0

        boosted.append(item)

    boosted.sort(key=lambda x: x["final_score"], reverse=True)
    return boosted


def category_aware_rank(
    processed_query: Dict,
    semantic_hits: List[Dict],
    top_k: int = 5,
    boost_factor: float = 0.15,
) -> List[Dict]:
    """Rank results with category-aware boosting.

    First applies the base ``rank_results()`` (semantic + keyword +
    category score), then boosts cases in the query's predicted category.

    Args:
        processed_query: Output of ``process_query_text()``.
        semantic_hits: Hits from semantic retrieval.
        top_k: Number of results to return.
        boost_factor: Category boost points (tuned on dev data).

    Returns:
        Ranked list of result dicts with category boost applied.
    """
    from api.nlp.ranker import rank_results

    ranked = rank_results(processed_query, semantic_hits, top_k=top_k)

    query_text = processed_query.get(
        "expanded_text", processed_query.get("normalized", "")
    )
    predicted_category, _ = predict_category(query_text)

    boosted = apply_category_boost(ranked, predicted_category, boost_factor)
    return boosted[:top_k]
