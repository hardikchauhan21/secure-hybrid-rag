"""Qdrant-backed hybrid (dense + BM25 sparse) vector store with RBAC push-down filters.

Works against a Qdrant server (``QDRANT_URL``), an embedded on-disk store
(``QDRANT_PATH``) or a purely in-memory store (tests). Access control is applied
*inside* the database query via a payload filter on ``department`` and
``classification_level`` – unauthorised chunks are never scored or returned.
"""

from __future__ import annotations

import logging
import uuid
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from qdrant_client import QdrantClient
from qdrant_client import models as qm

from app.ingestion.chunker import Chunk
from app.retrieval.embeddings import BM25SparseEncoder, Embedder

logger = logging.getLogger(__name__)

DENSE = "dense"
SPARSE = "sparse"
RRF_K = 60


@dataclass
class RetrievedChunk:
    id: str
    text: str
    score: float  # fused RRF score (rank-based, for ordering only)
    dense_score: float  # cosine similarity in [−1, 1]
    payload: dict = field(default_factory=dict)
    source_type: str = "internal"
    relevance: float = 0.0  # filled by the grader

    @property
    def doc_id(self) -> str:
        return self.payload.get("doc_id", "")

    @property
    def title(self) -> str:
        return self.payload.get("title", "")

    @property
    def department(self) -> str:
        return self.payload.get("department", "")

    @property
    def classification_level(self) -> int:
        return int(self.payload.get("classification_level", 99))

    def citation(self) -> dict:
        p = self.payload
        return {
            "id": self.id,
            "doc_id": p.get("doc_id"),
            "title": p.get("title"),
            "filename": p.get("filename"),
            "department": p.get("department"),
            "classification": p.get("classification"),
            "page": p.get("page"),
            "sheet": p.get("sheet"),
            "section": p.get("section"),
            "url": p.get("url"),
            "source_type": self.source_type,
            "snippet": self.text[:400],
            "score": round(self.relevance or self.dense_score, 3),
        }


# Whole words, lower-cased, no stemming: the same tokens an embedded (local) collection matches without an index
TEXT_INDEX = qm.TextIndexParams(type=qm.TextIndexType.TEXT, tokenizer=qm.TokenizerType.WORD, lowercase=True,
                                min_token_len=1, max_token_len=40)


def scope_filter(departments: list[str], max_level: int,
                 grants: Sequence[tuple[str, int]] = ()) -> qm.Filter:
    """Own departments up to the clearance, OR each temporarily granted department up to its granted level."""
    base = qm.Filter(
        must=[
            qm.FieldCondition(key="department", match=qm.MatchAny(any=list(departments))),
            qm.FieldCondition(key="classification_level", range=qm.Range(lte=max_level)),
        ]
    )
    if not grants:
        return base
    clauses = [base] + [
        qm.Filter(must=[
            qm.FieldCondition(key="department", match=qm.MatchValue(value=dept)),
            qm.FieldCondition(key="classification_level", range=qm.Range(lte=int(level))),
        ])
        for dept, level in grants
    ]
    return qm.Filter(should=clauses)


class QdrantStore:
    def __init__(
        self,
        embedder: Embedder,
        collection: str,
        *,
        url: str | None = None,
        api_key: str | None = None,
        path: str | None = None,
    ):
        self.embedder = embedder
        self.sparse = BM25SparseEncoder()
        self.collection = collection
        if url:
            self.client = QdrantClient(url=url, api_key=api_key, timeout=30)
        elif path:
            self.client = QdrantClient(path=path)
        else:
            self.client = QdrantClient(":memory:")
        self._ensure_collection()

    # ----------------------------------------------------------------- schema
    def _ensure_collection(self) -> None:
        try:
            self._create_collection()
        except Exception:
            # several API servers starting together: another one created it between our check and create
            if not self.client.collection_exists(self.collection):
                raise
            logger.info("collection %s was created by another server", self.collection)
            self._create_collection()

    def _create_collection(self) -> None:
        if self.client.collection_exists(self.collection):
            info = self.client.get_collection(self.collection)
            vectors = info.config.params.vectors
            existing_dim = vectors[DENSE].size if isinstance(vectors, dict) and DENSE in vectors else None
            if existing_dim not in (None, self.embedder.dim):
                raise RuntimeError(
                    f"Collection '{self.collection}' has dim {existing_dim} but embedder "
                    f"'{self.embedder.name}' produces {self.embedder.dim}. Re-index or change QDRANT_COLLECTION."
                )
            if "text" not in (info.payload_schema or {}):  # a collection from before word counts
                self._payload_index("text", TEXT_INDEX)
            return
        self.client.create_collection(
            self.collection,
            vectors_config={DENSE: qm.VectorParams(size=self.embedder.dim, distance=qm.Distance.COSINE)},
            sparse_vectors_config={SPARSE: qm.SparseVectorParams(modifier=qm.Modifier.IDF)},
        )
        for key, schema in (
            ("department", qm.PayloadSchemaType.KEYWORD),
            ("classification_level", qm.PayloadSchemaType.INTEGER),
            ("doc_id", qm.PayloadSchemaType.KEYWORD),
            ("text", TEXT_INDEX),
        ):
            self._payload_index(key, schema)

    def _payload_index(self, key: str, schema) -> None:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # embedded mode ignores payload indexes
                self.client.create_payload_index(self.collection, key, field_schema=schema)
        except Exception as exc:  # index already exists / unsupported in embedded mode
            logger.debug("payload index %s not created: %s", key, exc)

    # ------------------------------------------------------------------ write
    def upsert_chunks(self, doc_meta: dict, chunks: list[Chunk], batch_size: int = 64) -> int:
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            dense = self.embedder.embed_documents([c.embed_text for c in batch])
            points = []
            for chunk, vec in zip(batch, dense, strict=True):
                idx, vals = self.sparse.encode_document(chunk.embed_text)
                payload = {
                    **doc_meta,
                    **{k: v for k, v in chunk.metadata.items() if v is not None},
                    "text": chunk.text,
                    "context_header": chunk.context_header,
                    "chunk_index": chunk.index,
                }
                points.append(
                    qm.PointStruct(
                        id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_meta['doc_id']}:{chunk.index}")),
                        vector={DENSE: vec, SPARSE: qm.SparseVector(indices=idx, values=vals)},
                        payload=payload,
                    )
                )
            self.client.upsert(self.collection, points=points, wait=True)
        return len(chunks)

    def document_text(self, doc_id: str) -> str:
        """The indexed text of one document, chunk by chunk in order (used to compare versions)."""
        flt = qm.Filter(must=[qm.FieldCondition(key="doc_id", match=qm.MatchValue(value=doc_id))])
        parts: list[tuple[int, str]] = []
        offset = None
        while True:
            points, offset = self.client.scroll(self.collection, scroll_filter=flt, limit=256, offset=offset,
                                                with_payload=["text", "chunk_index"], with_vectors=False)
            parts += [(int((p.payload or {}).get("chunk_index", 0)), (p.payload or {}).get("text", ""))
                      for p in points]
            if offset is None:
                break
        return "\n".join(text for _, text in sorted(parts))

    def document_payloads(self, doc_id: str) -> list[dict]:
        """Every chunk's payload of one document, in order (used to rewrite them, e.g. to redact a name)."""
        flt = qm.Filter(must=[qm.FieldCondition(key="doc_id", match=qm.MatchValue(value=doc_id))])
        out: list[dict] = []
        offset = None
        while True:
            points, offset = self.client.scroll(self.collection, scroll_filter=flt, limit=256, offset=offset,
                                                with_payload=True, with_vectors=False)
            out += [dict(p.payload or {}) for p in points]
            if offset is None:
                break
        return sorted(out, key=lambda p: int(p.get("chunk_index", 0)))

    def delete_document(self, doc_id: str) -> None:
        self.client.delete(
            self.collection,
            points_selector=qm.FilterSelector(
                filter=qm.Filter(must=[qm.FieldCondition(key="doc_id", match=qm.MatchValue(value=doc_id))])
            ),
            wait=True,
        )

    def set_document_payload(self, doc_id: str, payload: dict) -> None:
        """Change payload fields (e.g. classification) on every chunk of a document."""
        self.client.set_payload(
            self.collection, payload=payload,
            points=qm.FilterSelector(
                filter=qm.Filter(must=[qm.FieldCondition(key="doc_id", match=qm.MatchValue(value=doc_id))])
            ),
            wait=True,
        )

    def word_counts(self, words: Sequence[str], departments: list[str], max_level: int,
                    grants: Sequence[tuple[str, int]] = (), *, min_chunks: int = 0) -> tuple[int, dict[str, int]]:
        """How many chunks the asker can read, and how many of them contain each word (whole word, any case).

        Counted under the same RBAC filter as retrieval, so a word that appears only in documents the asker can't
        read counts 0. Below ``min_chunks`` readable chunks the words aren't counted (an empty dict).
        """
        scope = scope_filter(departments, max_level, grants)
        total = self.client.count(self.collection, count_filter=scope, exact=True).count
        if total < min_chunks:
            return total, {}
        counts = {}
        for word in words:
            flt = qm.Filter(must=[qm.FieldCondition(key="text", match=qm.MatchText(text=word)), scope])
            counts[word] = self.client.count(self.collection, count_filter=flt, exact=True).count
        return total, counts

    def count(self) -> int:
        return self.client.count(self.collection, exact=True).count

    # ------------------------------------------------------------------- read
    def hybrid_search(
        self, query: str, departments: list[str], max_level: int, *, limit: int = 6, candidates: int = 24,
        grants: Sequence[tuple[str, int]] = (),
    ) -> list[RetrievedChunk]:
        if not departments and not grants:
            return []
        flt = scope_filter(departments, max_level, grants)
        qvec = np.asarray(self.embedder.embed_query(query), dtype=np.float32)
        qn = float(np.linalg.norm(qvec)) or 1.0

        dense_hits = self.client.query_points(
            self.collection, query=qvec.tolist(), using=DENSE, query_filter=flt,
            limit=candidates, with_payload=True,
        ).points
        sparse_hits = []
        idx, vals = self.sparse.encode_query(query)
        if idx:
            sparse_hits = self.client.query_points(
                self.collection, query=qm.SparseVector(indices=idx, values=vals), using=SPARSE,
                query_filter=flt, limit=candidates, with_payload=True, with_vectors=[DENSE],
            ).points

        fused: dict[str, float] = {}
        dense_score: dict[str, float] = {}
        payloads: dict[str, dict] = {}
        for rank, p in enumerate(dense_hits):
            pid = str(p.id)
            fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank + 1)
            dense_score[pid] = float(p.score)
            payloads[pid] = p.payload or {}
        for rank, p in enumerate(sparse_hits):
            pid = str(p.id)
            fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank + 1)
            payloads.setdefault(pid, p.payload or {})
            if pid not in dense_score:
                vec = p.vector.get(DENSE) if isinstance(p.vector, dict) else None
                if vec is not None:
                    v = np.asarray(vec, dtype=np.float32)
                    dense_score[pid] = float(v @ qvec / ((float(np.linalg.norm(v)) or 1.0) * qn))
                else:
                    dense_score[pid] = 0.0

        ranked = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        return [
            RetrievedChunk(
                id=pid, text=payloads[pid].get("text", ""), score=score,
                dense_score=dense_score.get(pid, 0.0), payload=payloads[pid],
            )
            for pid, score in ranked
        ]
