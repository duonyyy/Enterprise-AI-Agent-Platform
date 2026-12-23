"""Real BM25 + E5/Qdrant with RRF, scoped to authorized source snapshots.

No in-process corpus, simulated semantic scores or lexical-only outage fallback.
This service-owned component is not exposed as a public route/Tool.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence

from .retrieval_types import (
    EmbeddingPort,
    KnowledgeAuthorization,
    KnowledgeChunk,
    RetrievalHit,
    RetrievalScope,
    RetrievalUnavailable,
    VectorHit,
    VectorIndex,
)

MAX_RETRIEVAL_CHUNKS = 256
MAX_TOP_K = 20
MAX_QUERY_BYTES = 8_192


def _fuse(dense: dict[str, float], lexical: dict[str, float], k: int) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for ranking in (dense, lexical):
        for rank, point in enumerate(ranking, 1):
            scores[point] = scores.get(point, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


class SnapshotRanking:
    """BM25Plus defaults over the entire snapshot, with only query-term statistics.

    Batch rankings cannot be fused directly. Keep global document frequencies,
    lengths and sparse term counts, never corpus text or passage vectors.
    """

    def __init__(self, query: str) -> None:
        self.terms = Counter(re.findall(r"\w+", query.casefold()))
        self.df: Counter[str] = Counter()
        self.rows: dict[str, tuple[int, Counter[str]]] = {}
        self.length = 0
        self.dense: dict[str, float] = {}

    def add(self, chunks: Sequence[KnowledgeChunk], hits: Sequence[VectorHit]) -> None:
        expected = {c.point_id for c in chunks}
        actual = {h.point_id for h in hits}
        if (
            not 1 <= len(chunks) <= MAX_RETRIEVAL_CHUNKS
            or len(expected) != len(chunks)
            or len(actual) != min(MAX_TOP_K, len(chunks))
            or len(hits) != len(actual)
            or not actual <= expected
            or not expected.isdisjoint(self.rows)
        ):
            raise RetrievalUnavailable("retrieval_index_returned_unexpected_point")
        for chunk in chunks:
            tokens = re.findall(r"\w+", chunk.text.casefold())
            counts = Counter(t for t in tokens if t in self.terms)
            self.length += len(tokens)
            self.df.update(counts.keys())
            self.rows[chunk.point_id] = (len(tokens), counts)
        self.dense.update((h.point_id, h.score) for h in hits)
        self.dense = self._best(self.dense)

    @staticmethod
    def _best(values: dict[str, float]) -> dict[str, float]:
        return dict(sorted(values.items(), key=lambda x: (-x[1], x[0]))[:MAX_TOP_K])

    def finish(self, top_k: int) -> list[tuple[str, float]]:
        n = len(self.rows)
        lexical: dict[str, float] = {}
        if n and self.length:
            avg = self.length / n
            weights = {t: self.terms[t] * math.log((n + 1) / df) for t, df in self.df.items()}
            # BM25Plus delta=1 contributes a constant for every matching row.
            baseline = sum(weights.values())
            for point, (size, tf) in self.rows.items():
                if tf:
                    norm = 1.5 * (0.25 + 0.75 * size / avg)
                    lexical[point] = baseline + sum(
                        weights[t] * freq * 2.5 / (norm + freq) for t, freq in tf.items()
                    )
        return _fuse(self.dense, self._best(lexical), 60)[:top_k]


class HybridRetriever:
    def __init__(
        self,
        *,
        embeddings: EmbeddingPort,
        index: VectorIndex,
        authorization: KnowledgeAuthorization,
        rrf_k: int = 60,
    ) -> None:
        if type(rrf_k) is not int or rrf_k < 1:
            raise ValueError("rrf_k_must_be_positive_integer")
        self._embeddings = embeddings
        self._index = index
        self._authorization = authorization
        self._rrf_k = rrf_k

    def index_document(self, chunk: KnowledgeChunk) -> str:
        self._authorization.require_index(chunk)
        vectors = self._embeddings.embed_passages((chunk.text,))
        self._authorization.require_index(chunk)
        return self._index.upsert(chunk, vectors[0])

    def search(
        self,
        query: str,
        *,
        scope: RetrievalScope,
        authorized_chunks: Sequence[KnowledgeChunk],
        top_k: int = 5,
    ) -> tuple[RetrievalHit, ...]:
        if type(top_k) is not int or not 1 <= top_k <= MAX_TOP_K:
            raise ValueError("retrieval_top_k_out_of_range")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("retrieval_query_empty")
        if len(query.encode("utf-8")) > MAX_QUERY_BYTES:
            raise ValueError("retrieval_query_too_large")
        if len(authorized_chunks) > MAX_RETRIEVAL_CHUNKS:
            raise ValueError("retrieval_candidate_limit_exceeded")
        if any(chunk.scope != scope for chunk in authorized_chunks):
            raise PermissionError("retrieval_scope_mismatch")
        if len({chunk.chunk_id for chunk in authorized_chunks}) != len(authorized_chunks):
            raise ValueError("retrieval_duplicate_chunk")
        chunks = self._recheck(scope, authorized_chunks)
        if not chunks:
            return ()
        dense = self._index.search(
            scope, chunks, self._embeddings.embed_query(query), limit=min(len(chunks), MAX_TOP_K)
        )
        lexical = self._lexical(query, chunks)
        by_point = {chunk.point_id: chunk for chunk in chunks}
        dense_scores: dict[str, float] = {}
        for hit in dense:
            if hit.point_id not in by_point or hit.point_id in dense_scores:
                raise RetrievalUnavailable("retrieval_index_returned_unexpected_point")
            dense_scores[hit.point_id] = hit.score
        lexical_scores = dict(lexical)
        ranked = _fuse(dense_scores, lexical_scores, self._rrf_k)
        still_allowed = {chunk.point_id for chunk in self._recheck(scope, chunks)}
        return tuple(
            RetrievalHit(
                by_point[point_id],
                score,
                dense_scores.get(point_id),
                lexical_scores.get(point_id),
            )
            for point_id, score in ranked
            if point_id in still_allowed
        )[:top_k]

    def _recheck(
        self, scope: RetrievalScope, chunks: Sequence[KnowledgeChunk]
    ) -> tuple[KnowledgeChunk, ...]:
        checked = tuple(self._authorization.recheck(scope, chunks))
        original = {chunk.point_id: chunk for chunk in chunks}
        if any(chunk.scope != scope or original.get(chunk.point_id) != chunk for chunk in checked):
            raise PermissionError("retrieval_authorization_snapshot_changed")
        if len({chunk.point_id for chunk in checked}) != len(checked):
            raise PermissionError("retrieval_authorization_duplicate_chunk")
        return checked

    @staticmethod
    def _lexical(query: str, chunks: Sequence[KnowledgeChunk]) -> list[tuple[str, float]]:
        try:
            from rank_bm25 import BM25Plus
        except ImportError as exc:
            raise RetrievalUnavailable("retrieval_bm25_dependency_missing") from exc
        terms = re.findall(r"\w+", query.casefold())
        corpus = [re.findall(r"\w+", chunk.text.casefold()) for chunk in chunks]
        if not terms or not any(corpus):
            return []
        values = BM25Plus(corpus).get_scores(terms)
        scores = [
            (chunk.point_id, float(value))
            for chunk, tokens, value in zip(chunks, corpus, values, strict=True)
            if set(tokens).intersection(terms)
        ]
        return sorted(scores, key=lambda pair: (-pair[1], pair[0]))[:MAX_TOP_K]
