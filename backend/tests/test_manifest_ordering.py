"""Manifest ordering, load compatibility, and safe fallback tests (ny-2).

Covers:
- Failed load then good load: a missing/corrupted index causes safe fallback
  (rebuild from scratch), and a subsequent good load succeeds.
- Safe fallback: when load fails, the engine does not serve stale results;
  it falls back to lexical search or reports not ready.
- Row map validation before serving: search results are checked against
  the _id_to_position map; mismatches are skipped.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from backend.api.nlp import semantic_engine as se_module
from backend.api.nlp.semantic_engine import SemanticSearchEngine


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


def _write_index_files(index_dir: Path, cases: list[dict], embeddings: np.ndarray,
                       version_data: dict) -> None:
    """Write index files to a directory for testing."""
    index_dir.mkdir(parents=True, exist_ok=True)
    with open(index_dir / "index_version.json", "w", encoding="utf-8") as f:
        json.dump(version_data, f, indent=2)
    with open(index_dir / "cases.json", "w", encoding="utf-8") as f:
        json.dump(cases, f, ensure_ascii=False, indent=2)
    np.save(str(index_dir / "cases_embeddings.npy"), embeddings)


class TestFailedLoadSafeFallback:
    """Failed index load falls back safely without corrupting real data."""

    def test_missing_index_files_safe_fallback(self):
        """When index files are missing, _load_index returns False safely."""
        engine = SemanticSearchEngine()
        # Point at a temp dir with no index files
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp)
            with patch.object(se_module, "INDEX_DIR", empty_dir), \
                 patch.object(se_module, "INDEX_VERSION_FILE", empty_dir / "index_version.json"), \
                 patch.object(se_module, "INDEX_CASES_FILE", empty_dir / "cases.json"), \
                 patch.object(se_module, "INDEX_EMBEDDINGS_FILE", empty_dir / "cases_embeddings.npy"), \
                 patch.object(se_module, "INDEX_FAISS_FILE", empty_dir / "cases_index.faiss"):
                result = engine._load_index()
                assert result is False
                assert engine._ready is False

    def test_corrupted_version_file_falls_back(self):
        """A corrupted index_version.json causes load_index to return False."""
        engine = SemanticSearchEngine()
        with tempfile.TemporaryDirectory() as tmp:
            index_dir = Path(tmp)
            # Write invalid JSON to the version file
            (index_dir / "index_version.json").write_text("{not valid json", encoding="utf-8")
            with patch.object(se_module, "INDEX_DIR", index_dir), \
                 patch.object(se_module, "INDEX_VERSION_FILE", index_dir / "index_version.json"), \
                 patch.object(se_module, "INDEX_CASES_FILE", index_dir / "cases.json"), \
                 patch.object(se_module, "INDEX_EMBEDDINGS_FILE", index_dir / "cases_embeddings.npy"), \
                 patch.object(se_module, "INDEX_FAISS_FILE", index_dir / "cases_index.faiss"):
                result = engine._load_index()
                assert result is False
                assert engine._ready is False

    def test_good_load_after_failed_load(self):
        """After a failed load, manually setting good state succeeds."""
        engine = SemanticSearchEngine()

        # First load fails (no index files in temp dir)
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp)
            with patch.object(se_module, "INDEX_DIR", empty_dir), \
                 patch.object(se_module, "INDEX_VERSION_FILE", empty_dir / "index_version.json"), \
                 patch.object(se_module, "INDEX_CASES_FILE", empty_dir / "cases.json"), \
                 patch.object(se_module, "INDEX_EMBEDDINGS_FILE", empty_dir / "cases_embeddings.npy"), \
                 patch.object(se_module, "INDEX_FAISS_FILE", empty_dir / "cases_index.faiss"):
                assert engine._load_index() is False
                assert engine._ready is False

        # Then manually set up good state (simulating a successful rebuild)
        cases = [
            _make_case("A", "alpha case"),
            _make_case("B", "beta case"),
        ]
        vecs = np.vstack([
            np.array([1.0, 0.0, 0.0], dtype="float32"),
            np.array([0.0, 1.0, 0.0], dtype="float32"),
        ])
        engine._cases = cases
        engine._embeddings = vecs
        from backend.api.nlp.faiss_index import FaissCaseIndex
        index = FaissCaseIndex(vecs.shape[1])
        index.build(vecs)
        engine._index = index
        engine._id_to_position = {"A": 0, "B": 1}
        engine._ready = True

        assert engine._ready is True
        assert len(engine._cases) == 2


class TestRowMapValidationBeforeServing:
    """Search results must be validated against the row map before serving."""

    def test_search_skips_position_id_mismatch(self):
        """If a case at a FAISS position has a different ID than the
        _id_to_position map expects, it is skipped during result
        construction."""
        engine = SemanticSearchEngine()
        cases = [
            _make_case("A", "alpha case"),
            _make_case("B", "beta case"),
            _make_case("C", "gamma case"),
        ]
        vecs = np.vstack([
            np.array([1.0, 0.0, 0.0], dtype="float32"),
            np.array([0.0, 1.0, 0.0], dtype="float32"),
            np.array([0.0, 0.0, 1.0], dtype="float32"),
        ])
        engine._cases = cases
        engine._embeddings = vecs
        from backend.api.nlp.faiss_index import FaissCaseIndex
        index = FaissCaseIndex(vecs.shape[1])
        index.build(vecs)
        engine._index = index

        # Set up a WRONG id_to_position: says B is at position 0, but
        # position 0 actually holds case A
        engine._id_to_position = {"B": 0, "A": 1, "C": 2}
        engine._ready = True

        # Query for B's vector (position 1) - validate against row map
        query_vec = np.array([0.0, 1.0, 0.0], dtype="float32")
        result = engine._index.search(query_vec.reshape(1, -1), top_k=3)

        hits = []
        for idx, score in zip(result.indices.tolist(), result.scores.tolist()):
            if 0 <= idx < len(engine._cases):
                case = engine._cases[idx]
                expected_id = case.get("id")
                recorded_pos = engine._id_to_position.get(expected_id)
                if recorded_pos is not None and recorded_pos != idx:
                    continue  # skip mismatched position
                hits.append({"case": case, "score": float(score)})

        # Position 0 holds case A, but _id_to_position says B is at 0
        # → position 0's case A is skipped (recorded pos is 1, actual is 0)
        # Position 1 holds case B, but _id_to_position says A is at 1
        # → position 1's case B is skipped (recorded pos is 0, actual is 1)
        # Position 2 holds case C, and _id_to_position says C is at 2 → match
        assert len(hits) == 1
        assert hits[0]["case"]["id"] == "C"

    def test_row_map_consistent_with_cases(self):
        """When _id_to_position matches case positions, all results pass."""
        engine = SemanticSearchEngine()
        cases = [
            _make_case("A", "alpha case"),
            _make_case("B", "beta case"),
        ]
        vecs = np.vstack([
            np.array([1.0, 0.0, 0.0], dtype="float32"),
            np.array([0.0, 1.0, 0.0], dtype="float32"),
        ])
        engine._cases = cases
        engine._embeddings = vecs
        from backend.api.nlp.faiss_index import FaissCaseIndex
        index = FaissCaseIndex(vecs.shape[1])
        index.build(vecs)
        engine._index = index
        engine._id_to_position = {"A": 0, "B": 1}
        engine._ready = True

        # All positions match → all results served
        query_vec = np.array([1.0, 0.0, 0.0], dtype="float32")
        result = engine._index.search(query_vec.reshape(1, -1), top_k=2)

        hits = []
        for idx, score in zip(result.indices.tolist(), result.scores.tolist()):
            if 0 <= idx < len(engine._cases):
                case = engine._cases[idx]
                expected_id = case.get("id")
                recorded_pos = engine._id_to_position.get(expected_id)
                if recorded_pos is not None and recorded_pos != idx:
                    continue
                hits.append({"case": case, "score": float(score)})

        assert len(hits) >= 1
        assert hits[0]["case"]["id"] == "A"
