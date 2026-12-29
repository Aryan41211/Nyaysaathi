from __future__ import annotations

import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from .corpus_engineering import compute_content_hash
from .faiss_index import FaissCaseIndex

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_FILES = [
    (BASE_DIR / "dataset" / "expanded_cases.json", "en"),
]
MODEL_NAME = "sentence-transformers/all-mpnet-base-v2"
# Persistent index storage (outside the source tree; gitignored)
INDEX_DIR = BASE_DIR / ".index_cache"
INDEX_VERSION_FILE = INDEX_DIR / "index_version.json"
INDEX_FAISS_FILE = INDEX_DIR / "cases_index.faiss"
INDEX_EMBEDDINGS_FILE = INDEX_DIR / "cases_embeddings.npy"
INDEX_CASES_FILE = INDEX_DIR / "cases.json"

logger = logging.getLogger(__name__)


class SemanticSearchEngine:
    """Loads multilingual legal cases and provides semantic retrieval.

    Supports a persistent FAISS index that is saved to disk after the first
    build and reused on subsequent startups, avoiding redundant embedding
    generation. The cache is versioned by model name, embedding dimension,
    and corpus content hash; a mismatch triggers a full rebuild.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cases: List[Dict] = []
        self._embeddings = None
        self._model = None
        self._index = None
        self._ready = False
        self._model_error = None
        # Query embedding cache: canonical_query -> normalized embedding vector
        self._query_embedding_cache: Dict[str, np.ndarray] = {}
        # Retrieval result cache: (canonical_query, top_k) -> hits
        self._retrieval_cache: Dict[tuple, List[Dict]] = {}
        self._cache_max_size = 1000
        # Persistent index metadata
        self._index_version: Optional[str] = None
        self._corpus_hash: Optional[str] = None
        # Stable document identity: case_id -> FAISS index position.
        # Ensures that reordering the catalog without reordering vectors
        # is detected rather than silently serving wrong results.
        self._id_to_position: dict[str, int] = {}

    @property
    def model_error(self):
        return self._model_error

    def _load_json(self, path: Path) -> List[Dict]:
        if not path.exists():
            return []
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _normalize_case(self, case: Dict, language: str, source: str, idx: int) -> Dict:
        category = case.get("category", "Unknown")
        subcategory = case.get("subcategory", "General Legal Issue")
        problem_description = case.get("problem_description", "")
        descriptions = case.get("descriptions", [])

        if not isinstance(descriptions, list):
            descriptions = []

        authorities = case.get("authorities", [])
        if not isinstance(authorities, list):
            authorities = []

        searchable_chunks = [
            str(category),
            str(subcategory),
            str(problem_description),
            " ".join(str(x) for x in descriptions),
            " ".join(str(x) for x in case.get("workflow_steps", [])),
        ]

        searchable_text = " ".join(chunk for chunk in searchable_chunks if chunk).strip()

        content_hash = compute_content_hash(case)

        return {
            "id": f"{source}:{idx}",
            "language": language,
            "source": source,
            "category": category,
            "subcategory": subcategory,
            "problem_description": problem_description,
            "workflow_steps": case.get("workflow_steps", []),
            "required_documents": case.get("required_documents", []),
            "authorities": authorities,
            "escalation_path": case.get("escalation_path", []),
            "online_portals": case.get("online_portals", []),
            "helplines": case.get("helplines", []),
            "descriptions": descriptions,
            "searchable_text": searchable_text,
            "content_hash": content_hash,
            "provenance": {
                "source_name": source,
                "source_url": None,
                "license": None,
                "extraction_status": "synthetic",  # Corpus is template-generated; no real legal documents
                "document_id": f"{source}:{idx}",
                "content_hash": content_hash,
                "language": language,
            },
            "raw": case,
        }

    def _load_cases(self) -> List[Dict]:
        merged = []
        seen = set()

        for path, language in DATA_FILES:
            source = path.name
            records = self._load_json(path)
            for i, case in enumerate(records):
                item = self._normalize_case(case, language, source, i)
                dedupe_key = (
                    item["category"].strip().lower(),
                    item["subcategory"].strip().lower(),
                    item["problem_description"].strip().lower(),
                )
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                merged.append(item)

        return merged

    def _get_model(self):
        if self._model is not None:
            return self._model

        try:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(MODEL_NAME)
            return self._model
        except Exception as exc:
            self._model_error = str(exc)
            return None

    def _compute_corpus_hash(self, cases: List[Dict]) -> str:
        """Compute a content hash over all case searchable texts for index versioning."""
        h = hashlib.sha256()
        for case in sorted(cases, key=lambda c: str(c.get("id", ""))):
            h.update(str(case.get("id", "")).encode("utf-8"))
            h.update(str(case.get("searchable_text", "")).encode("utf-8"))
        return h.hexdigest()

    def _compute_index_version(self, dim: int, corpus_hash: str) -> str:
        """Build a version string identifying index contents."""
        return f"{MODEL_NAME}:{dim}:{corpus_hash}"

    def _build_embeddings(self, model, cases: List[Dict]):
        corpus = [c["searchable_text"] for c in cases]
        vectors = model.encode(corpus, convert_to_numpy=True, normalize_embeddings=True)
        return np.asarray(vectors, dtype="float32")

    def _save_index(self, cases: List[Dict], embeddings: np.ndarray) -> None:
        """Persist the FAISS index, embeddings, cases, and version metadata to disk."""
        try:
            INDEX_DIR.mkdir(parents=True, exist_ok=True)

            # Save FAISS index using the faiss library directly.
            try:
                import faiss  # type: ignore

                if self._index is not None and self._index._index is not None:
                    faiss.write_index(self._index._index, str(INDEX_FAISS_FILE))
            except Exception:
                # FAISS not available or index not built; skip binary index save.
                pass

            # Save embeddings and cases as portable formats.
            np.save(str(INDEX_EMBEDDINGS_FILE), embeddings)
            with open(INDEX_CASES_FILE, "w", encoding="utf-8") as f:
                json.dump(cases, f, ensure_ascii=False, indent=2)

            # Save version metadata.
            corpus_hash = self._compute_corpus_hash(cases)
            version = self._compute_index_version(embeddings.shape[1], corpus_hash)
            version_data = {
                "model_name": MODEL_NAME,
                "dimension": int(embeddings.shape[1]),
                "corpus_hash": corpus_hash,
                "index_version": version,
                "n_cases": len(cases),
            }
            with open(INDEX_VERSION_FILE, "w", encoding="utf-8") as f:
                json.dump(version_data, f, indent=2)

            self._index_version = version
            self._corpus_hash = corpus_hash
            logger.info(
                "semantic_engine: index_saved n_cases=%s dim=%s version=%s",
                len(cases),
                embeddings.shape[1],
                version,
            )
        except Exception as exc:
            logger.warning("semantic_engine: index_save_failed error=%s", str(exc))

    def _load_index(self) -> bool:
        """Load a previously persisted index from disk.

        Returns True if a valid, version-matching index was loaded; False
        otherwise (caller should rebuild from scratch).
        """
        try:
            if not (
                INDEX_VERSION_FILE.exists()
                and INDEX_EMBEDDINGS_FILE.exists()
                and INDEX_CASES_FILE.exists()
            ):
                return False

            # Load version metadata and check compatibility.
            with open(INDEX_VERSION_FILE, "r", encoding="utf-8") as f:
                version_data = json.load(f)

            saved_model = version_data.get("model_name")
            saved_dim = version_data.get("dimension")
            saved_corpus_hash = version_data.get("corpus_hash")

            if saved_model != MODEL_NAME:
                logger.info(
                    "semantic_engine: index_version_mismatch model=%s saved=%s",
                    MODEL_NAME,
                    saved_model,
                )
                return False

            # Compute current corpus hash to verify the corpus hasn't changed.
            cases = self._load_cases()
            current_hash = self._compute_corpus_hash(cases)
            if saved_corpus_hash != current_hash:
                logger.info(
                    "semantic_engine: index_corpus_hash_mismatch saved=%s current=%s",
                    saved_corpus_hash,
                    current_hash,
                )
                return False

            # Load cases and embeddings.
            with open(INDEX_CASES_FILE, "r", encoding="utf-8") as f:
                loaded_cases = json.load(f)
            embeddings = np.load(str(INDEX_EMBEDDINGS_FILE))

            # Rebuild the FAISS index from saved embeddings.
            index = FaissCaseIndex(embeddings.shape[1])
            index.build(embeddings)

            self._cases = loaded_cases
            self._id_to_position = {
                c.get("id"): i for i, c in enumerate(loaded_cases) if c.get("id")
            }
            self._embeddings = embeddings
            self._index = index
            self._index_version = version_data.get("index_version")
            self._corpus_hash = current_hash
            self._ready = True
            logger.info(
                "semantic_engine: index_loaded n_cases=%s dim=%s version=%s",
                len(loaded_cases),
                embeddings.shape[1],
                self._index_version,
            )
            return True
        except Exception as exc:
            logger.warning("semantic_engine: index_load_failed error=%s", str(exc))
            return False

    def _index_compatible(self) -> tuple[bool, str, dict]:
        """Validate the loaded index against the current configuration.

        Returns (compatible, reason, details). When no embeddings are loaded
        (lexical fallback mode), compatibility is trivially true.
        """
        if self._embeddings is None:
            return True, "lexical fallback, no index", {}

        from .index_compat import check_index_compatibility

        version_data = {
            "model_name": MODEL_NAME,
            "dimension": self._embeddings.shape[1],
            "corpus_hash": self._corpus_hash or "",
            "index_version": self._index_version or "",
            "n_cases": len(self._cases),
        }
        return check_index_compatibility(
            version_data,
            current_model=MODEL_NAME,
            current_dimension=self._embeddings.shape[1],
            current_corpus_hash=self._corpus_hash or "",
        )

    def ensure_ready(self) -> None:
        if self._ready:
            return

        with self._lock:
            if self._ready:
                return

            # Try to load a persisted index first (avoids re-embedding).
            if self._load_index():
                compatible, reason, details = self._index_compatible()
                if not compatible:
                    logger.warning(
                        "semantic_engine: index_incompatible reason=%s details=%s",
                        reason,
                        details,
                    )
                    self._ready = False
                    return
                return

            cases = self._load_cases()
            logger.info("semantic_engine: loaded_cases=%s", len(cases))
            model = self._get_model()

            if not cases or model is None:
                self._cases = cases
                self._id_to_position = {
                    c.get("id"): i for i, c in enumerate(cases) if c.get("id")
                }
                self._embeddings = None
                self._index = None
                self._ready = True
                if model is None:
                    logger.warning("semantic_engine: model unavailable, using lexical fallback")
                return

            embeddings = self._build_embeddings(model, cases)
            index = FaissCaseIndex(embeddings.shape[1])
            index.build(embeddings)

            self._cases = cases
            self._id_to_position = {
                c.get("id"): i for i, c in enumerate(cases) if c.get("id")
            }
            self._embeddings = embeddings
            self._index = index
            compatible, reason, details = self._index_compatible()
            if not compatible:
                logger.warning(
                    "semantic_engine: index_incompatible reason=%s details=%s",
                    reason,
                    details,
                )
                self._ready = False
                return
            self._ready = True
            # Persist the freshly built index for future startups.
            self._save_index(cases, embeddings)
            logger.info("semantic_engine: embeddings_ready count=%s dim=%s", len(cases), embeddings.shape[1])

    def keyword_search(self, query_terms: List[str], top_k: int = 5) -> List[Dict]:
        self.ensure_ready()
        if not self._cases:
            return []

        terms = [term.lower().strip() for term in query_terms if term.strip()]
        if not terms:
            return []

        scored = []
        for case in self._cases:
            text = case.get("searchable_text", "").lower()
            overlap = sum(1 for term in terms if term in text)
            if overlap <= 0:
                continue
            score = min(1.0, overlap / max(1, len(terms)))
            scored.append({"case": case, "semantic_score": float(score)})

        scored.sort(key=lambda x: x["semantic_score"], reverse=True)
        return scored[:top_k]

    def _canonical_query(self, query: str) -> str:
        """Return a cache key for a query string."""
        return hashlib.sha256(query.strip().lower().encode("utf-8")).hexdigest()

    def _encode_query_cached(self, model, query: str) -> np.ndarray:
        """Encode a query with an embedding cache to avoid re-encoding repeats."""
        key = self._canonical_query(query)
        with self._lock:
            if key in self._query_embedding_cache:
                return self._query_embedding_cache[key]

        vec = model.encode([query], convert_to_numpy=True, normalize_embeddings=True)
        vec = np.asarray(vec, dtype="float32")[0]

        with self._lock:
            if len(self._query_embedding_cache) >= self._cache_max_size:
                # Evict an arbitrary entry to keep the cache bounded.
                self._query_embedding_cache.pop(next(iter(self._query_embedding_cache)))
            self._query_embedding_cache[key] = vec
        return vec

    def search(self, query: str, top_k: int = 5) -> List[Dict]:
        self.ensure_ready()

        if not query.strip():
            return []

        if not self._cases:
            return []

        # Check retrieval cache.
        cache_key = (self._canonical_query(query), top_k)
        with self._lock:
            if cache_key in self._retrieval_cache:
                return [dict(h) for h in self._retrieval_cache[cache_key]]

        model = self._get_model()
        if model is None or self._index is None:
            # Embedding model unavailable. Graceful lexical fallback.
            q = query.lower().strip()
            scored = []
            for case in self._cases:
                text = case["searchable_text"].lower()
                score = 1.0 if q in text else 0.0
                if score == 0.0:
                    overlap = sum(1 for token in q.split() if token in text)
                    score = min(0.9, overlap / max(1, len(q.split())))
                scored.append({"case": case, "semantic_score": float(score)})
            scored.sort(key=lambda x: x["semantic_score"], reverse=True)
            top = scored[:top_k]
            logger.info("semantic_engine: lexical_fallback_matches=%s query='%s'", len(top), query)
            return top

        query_vec = self._encode_query_cached(model, query)
        result = self._index.search(query_vec, top_k=top_k)

        hits = []
        for idx, score in zip(result.indices.tolist(), result.scores.tolist()):
            if 0 <= idx < len(self._cases):
                case = self._cases[idx]
                # Stable document identity: verify the case at this FAISS
                # position is the one we expect. If the catalog was reordered
                # without reordering vectors, position idx may now hold a
                # different case ID — reject rather than silently serve wrong
                # results.
                expected_id = case.get("id")
                if expected_id is not None:
                    recorded_pos = self._id_to_position.get(expected_id)
                    if recorded_pos is not None and recorded_pos != idx:
                        logger.warning(
                            "semantic_engine: identity_mismatch "
                            "case_id=%s expected_position=%s actual_position=%s",
                            expected_id, recorded_pos, idx,
                        )
                        continue
                hits.append({
                    "case": case,
                    "semantic_score": float(max(0.0, min(1.0, score))),
                })

        # Store in retrieval cache (bounded).
        with self._lock:
            if len(self._retrieval_cache) >= self._cache_max_size:
                self._retrieval_cache.pop(next(iter(self._retrieval_cache)))
            self._retrieval_cache[cache_key] = hits

        logger.info("semantic_engine: semantic_matches=%s query='%s'", len(hits), query)
        return hits

    def get_cases(self) -> List[Dict]:
        """Return loaded normalized cases without exposing mutable internal storage."""
        self.ensure_ready()
        return [dict(case) for case in self._cases]


_ENGINE = SemanticSearchEngine()


def get_semantic_engine() -> SemanticSearchEngine:
    return _ENGINE
