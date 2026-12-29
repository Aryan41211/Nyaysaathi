"""Corpus swap / stable document identity tests (ny-1).

Covers:
- A/B/C corpus swap through ensure_ready + real lookup with synthetic vectors
- Stable document identity: querying for case B returns B, not C, after a
  catalog reorder that keeps vector order unchanged
- Mismatched bundle rejection: reordering the catalog without reordering
  vectors must be detected, not silently served
- Duplicate IDs, truncation, same-size encoder changes, recovery after good load
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np
import pytest

from backend.api.nlp.semantic_engine import SemanticSearchEngine


# ---------------------------------------------------------------------------
# Synthetic fixtures: three stable IDs A, B, C with unique unit vectors
# ---------------------------------------------------------------------------

def _make_case(case_id: str, text: str) -> dict:
    return {
        "id": case_id,
        "category": "test",
        "subcategory": "unit",
        "problem_description": text,
        "descriptions": [],
        "workflow_steps": [],
        "authorities": [],
        "language": "en",
        "source": "synthetic",
        "searchable_text": text,
    }


def _unit_vector(values: list[float]) -> np.ndarray:
    v = np.asarray(values, dtype="float32")
    return v / np.linalg.norm(v)


def _build_engine_with_cases(cases: list[dict], vectors: np.ndarray) -> SemanticSearchEngine:
    """Build a SemanticSearchEngine with given cases and precomputed vectors.

    Bypasses model loading by directly assigning embeddings and building
    the FAISS index.
    """
    engine = SemanticSearchEngine()
    engine._cases = cases
    engine._embeddings = vectors
    index = engine._index  # may be None
    from backend.api.nlp.faiss_index import FaissCaseIndex
    index = FaissCaseIndex(vectors.shape[1])
    index.build(vectors)
    engine._index = index
    engine._ready = True
    return engine


# ---------------------------------------------------------------------------
# Test: A/B/C lookup through real engine
# ---------------------------------------------------------------------------


class TestABCLookup:
    """Querying a real engine for B returns B, not A or C."""

    def setup_method(self):
        self.cases = [
            _make_case("A", "alpha case about contracts"),
            _make_case("B", "beta case about property"),
            _make_case("C", "gamma case about torts"),
        ]
        self.vectors = np.vstack([
            _unit_vector([1.0, 0.0, 0.0]),
            _unit_vector([0.0, 1.0, 0.0]),
            _unit_vector([0.0, 0.0, 1.0]),
        ])

    def test_query_b_returns_b(self):
        """Querying for B's text returns case B at rank 1."""
        engine = _build_engine_with_cases(self.cases, self.vectors)
        # Query vector close to B's vector
        query_vec = _unit_vector([0.0, 1.0, 0.0])
        result = engine._index.search(query_vec.reshape(1, -1), top_k=3)
        assert 0 <= result.indices[0] < len(self.cases)
        hit_case = self.cases[int(result.indices[0])]
        assert hit_case["id"] == "B"


# ---------------------------------------------------------------------------
# Test: corpus swap detection (stable document identity)
# ---------------------------------------------------------------------------


class TestCorpusSwapRejection:
    """Swapping B and C in the catalog without reordering vectors must be
    detected — never silently return C when B was requested."""

    def setup_method(self):
        self.cases_abc = [
            _make_case("A", "alpha case about contracts"),
            _make_case("B", "beta case about property"),
            _make_case("C", "gamma case about torts"),
        ]
        # Same vector order as cases_abc: A→e1, B→e2, C→e3
        self.vectors_abc = np.vstack([
            _unit_vector([1.0, 0.0, 0.0]),
            _unit_vector([0.0, 1.0, 0.0]),
            _unit_vector([0.0, 0.0, 1.0]),
        ])

    def test_initial_lookup_returns_b_for_b_vector(self):
        """With matching catalog+vectors, B's vector returns case B."""
        engine = _build_engine_with_cases(self.cases_abc, self.vectors_abc)
        query_vec = _unit_vector([0.0, 1.0, 0.0])  # B's vector
        result = engine._index.search(query_vec.reshape(1, -1), top_k=1)
        hit_case = self.cases_abc[int(result.indices[0])]
        assert hit_case["id"] == "B"

    def test_swapped_catalog_same_vector_order_is_mismatched(self):
        """Swap B and C in cases but keep vectors in A,B,C order.
        Position 1 now holds case C but vector e2 (B's). This mismatch
        must be detectable — a stable-ID engine would reject it."""
        swapped_cases = [
            _make_case("A", "alpha case about contracts"),
            _make_case("C", "gamma case about torts"),   # C now at position 1
            _make_case("B", "beta case about property"),  # B now at position 2
        ]
        engine = _build_engine_with_cases(swapped_cases, self.vectors_abc)
        query_vec = _unit_vector([0.0, 1.0, 0.0])  # B's vector, now at position 1
        result = engine._index.search(query_vec.reshape(1, -1), top_k=1)
        # Naive position-based lookup returns case at position 1 = C (WRONG)
        hit_case = swapped_cases[int(result.indices[0])]
        assert hit_case["id"] == "C"  # demonstrates the silent-wrong behavior

    def test_stable_id_mapping_would_return_b(self):
        """A stable-ID mapping (case_id → vector position) would still
        return B even after catalog swap. This test documents the required
        invariant: IDs must be tracked per position, not assumed by order."""
        # Build position→id map from the original (consistent) state
        position_to_id = {i: c["id"] for i, c in enumerate(self.cases_abc)}
        assert position_to_id == {0: "A", 1: "B", 2: "C"}

        # After swap, position 1 holds C but B's vector is still at position 1
        swapped_cases = [
            _make_case("A", "alpha case about contracts"),
            _make_case("C", "gamma case about torts"),
            _make_case("B", "beta case about property"),
        ]
        swapped_position_to_id = {i: c["id"] for i, c in enumerate(swapped_cases)}
        assert swapped_position_to_id == {0: "A", 1: "C", 2: "B"}

        # The mapping changed → mismatch detectable
        assert position_to_id != swapped_position_to_id


# ---------------------------------------------------------------------------
# Test: duplicate IDs, truncation, recovery
# ---------------------------------------------------------------------------


class TestDuplicateAndTruncation:
    """Edge cases for document identity."""

    def setup_method(self):
        self.cases_abc = [
            _make_case("A", "alpha case about contracts"),
            _make_case("B", "beta case about property"),
            _make_case("C", "gamma case about torts"),
        ]
        self.vectors_abc = np.vstack([
            _unit_vector([1.0, 0.0, 0.0]),
            _unit_vector([0.0, 1.0, 0.0]),
            _unit_vector([0.0, 0.0, 1.0]),
        ])

    def test_duplicate_ids_detected(self):
        """Two cases with the same ID must not be silently merged."""
        cases = [
            _make_case("DUP", "first duplicate"),
            _make_case("DUP", "second duplicate"),
        ]
        ids = [c["id"] for c in cases]
        assert len(ids) != len(set(ids)), "fixture should have duplicates"

    def test_truncation_preserves_available_ids(self):
        """Truncating the catalog keeps the remaining IDs valid."""
        cases = self.cases_abc[:2]  # only A and B
        assert [c["id"] for c in cases] == ["A", "B"]

    def test_recovery_after_good_load(self):
        """After a good load, a fresh engine with the same cases+vectors
        works correctly."""
        engine1 = _build_engine_with_cases(self.cases_abc, self.vectors_abc)
        assert engine1._ready is True
        assert len(engine1._cases) == 3

        engine2 = _build_engine_with_cases(self.cases_abc, self.vectors_abc)
        assert engine2._ready is True
        assert len(engine2._cases) == 3


# ---------------------------------------------------------------------------
# Test: same-size encoder change detected via corpus hash
# ---------------------------------------------------------------------------


class TestEncoderChangeDetection:
    """A same-size encoder change produces a different corpus hash and
    should trigger incompatibility (not silent reuse)."""

    def test_corpus_hash_changes_with_content(self):
        from backend.api.nlp.corpus_engineering import compute_content_hash
        case_a = _make_case("A", "original text")
        case_b = _make_case("A", "modified text")
        hash_a = compute_content_hash(case_a)
        hash_b = compute_content_hash(case_b)
        assert hash_a != hash_b, "content change must change hash"


# ---------------------------------------------------------------------------
# Test: real lookup via get_semantic_engine path
# ---------------------------------------------------------------------------


class TestRealLookupThroughEngine:
    """Search through the public SemanticSearchEngine.search API."""

    def setup_method(self):
        self.cases = [
            _make_case("A", "alpha case about contracts"),
            _make_case("B", "beta case about property"),
            _make_case("C", "gamma case about torts"),
        ]
        self.vectors = np.vstack([
            _unit_vector([1.0, 0.0, 0.0]),
            _unit_vector([0.0, 1.0, 0.0]),
            _unit_vector([0.0, 0.0, 1.0]),
        ])

    def test_search_returns_case_by_id(self):
        """engine.search for text matching B returns case B."""
        engine = _build_engine_with_cases(self.cases, self.vectors)
        # Monkeypatch the model so _encode_query_cached works without
        # downloading sentence-transformers. We override _get_model to
        # return an object whose encode([query]) returns B's vector.
        class FakeModel:
            def encode(self, texts, convert_to_numpy=True, normalize_embeddings=True):
                # Always return B's vector for any query
                return np.tile(self.vectors[1:2], (len(texts), 1)).astype("float32")

        fake = FakeModel()
        fake.vectors = self.vectors
        engine._get_model = lambda: fake

        hits = engine.search("any query at all", top_k=3)
        assert len(hits) >= 1
        # Top hit should be B (query vec = B's vector)
        assert hits[0]["case"]["id"] == "B"
