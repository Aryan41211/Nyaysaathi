"""Index metadata compatibility check for NyaySaathi.

Validates that a saved index version matches the current runtime
configuration before querying. Prevents silent serving of results from
an incompatible encoder, dimension, or corpus.

Compatibility dimensions checked:
- encoder ID (model name) must match exactly
- output dimension must match exactly
- corpus content hash must match exactly (same records, same version)
- normalization flag is implied by the model (all-mpnet-base-v2 normalizes)

Returns (compatible: bool, reason: str, details: dict).
"""

from __future__ import annotations

from typing import Any

from .semantic_engine import MODEL_NAME


def check_index_compatibility(
    version_data: dict[str, Any],
    *,
    current_model: str = MODEL_NAME,
    current_dimension: int | None = None,
    current_corpus_hash: str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Check whether a saved index version is compatible with current config.

    Parameters
    ----------
    version_data : dict
        Saved index_version.json contents (model_name, dimension,
        corpus_hash, index_version, n_cases).
    current_model : str
        The encoder model identifier currently configured.
    current_dimension : int | None
        The expected embedding dimension. If None, dimension check is
        skipped (not recommended for production).
    current_corpus_hash : str | None
        The expected corpus content hash. If None, corpus check is
        skipped (not recommended for production).

    Returns
    -------
    (compatible, reason, details)
        compatible: True if all checked dimensions match.
        reason: human-readable explanation.
        details: dict with each check's pass/fail status.
    """
    details: dict[str, Any] = {
        "encoder_match": None,
        "dimension_match": None,
        "corpus_hash_match": None,
        "n_cases": version_data.get("n_cases"),
        "saved_model": version_data.get("model_name"),
        "saved_dimension": version_data.get("dimension"),
    }

    # 1. Encoder ID check — must match exactly.
    saved_model = version_data.get("model_name")
    details["encoder_match"] = saved_model == current_model
    if not details["encoder_match"]:
        return (
            False,
            f"encoder mismatch: current={current_model}, saved={saved_model}",
            details,
        )

    # 2. Dimension check — must match exactly when provided.
    if current_dimension is not None:
        saved_dim = version_data.get("dimension")
        details["dimension_match"] = saved_dim == current_dimension
        if not details["dimension_match"]:
            return (
                False,
                f"dimension mismatch: current={current_dimension}, saved={saved_dim}",
                details,
            )

    # 3. Corpus hash check — must match exactly when provided.
    if current_corpus_hash is not None:
        saved_hash = version_data.get("corpus_hash")
        details["corpus_hash_match"] = saved_hash == current_corpus_hash
        if not details["corpus_hash_match"]:
            return (
                False,
                f"corpus hash mismatch: saved={saved_hash}, expected={current_corpus_hash}",
                details,
            )

    return (
        True,
        "index compatible with current configuration",
        details,
    )


def build_manifest_from_version(version_data: dict[str, Any]) -> dict[str, Any]:
    """Assemble a run manifest from saved index version metadata.

    Returns a manifest with date/commit (unknown unless supplied),
    encoder ID, output dimension, normalize flag, FAISS index type,
    source IDs, raw count, deduplicated count, indexed passage count,
    language, and missing information flags.
    """
    return {
        "encoder_id": version_data.get("model_name", "unknown"),
        "encoder_revision": "unknown",  # not recorded in version metadata
        "output_dimension": version_data.get("dimension", 0),
        "normalize_flag": True,  # SentenceTransformer normalizes by default
        "faiss_dimension": version_data.get("dimension", 0),
        "index_type": "IndexFlatIP",  # hardcoded in FaissCaseIndex.build
        "similarity_metric": "inner_product (cosine on normalized vectors)",
        "source_ids": "unknown",  # not recorded in version metadata
        "raw_count": "unknown",  # not recorded in version metadata
        "deduplicated_count": version_data.get("n_cases", 0),
        "indexed_passage_count": version_data.get("n_cases", 0),
        "language": "en",
        "num_evaluation_queries": "unknown",  # not recorded
        "missing_information": [
            "date or commit of index build",
            "encoder revision",
            "source IDs",
            "raw (pre-deduplication) count",
            "number and source of evaluation queries",
        ],
    }
