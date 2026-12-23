"""Persistent Qdrant REST adapter (legacy search API compatible with server 1.9).

Only vector identity/provenance is stored. Text and authorization remain at the source.
No local/in-memory mode, automatic retries or collection recreation on mismatch.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .e5_identity import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL,
    EMBEDDING_REVISION,
    MAX_EMBEDDING_BATCH,
)
from .knowledge_types import KnowledgeChunk, RetrievalScope, RetrievalUnavailable, VectorHit


class VectorPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schemaVersion: Literal["1.0"] = "1.0"
    tenant_id: str
    workspace_id: str
    base_id: str
    document_id: str
    document_version_id: str
    chunk_id: str
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    embedding_model: Literal["intfloat/multilingual-e5-small"] = EMBEDDING_MODEL
    embedding_revision: Literal["614241f622f53c4eeff9890bdc4f31cfecc418b3"] = EMBEDDING_REVISION

    @field_validator(
        "tenant_id", "workspace_id", "base_id", "document_id", "document_version_id", "chunk_id"
    )
    @classmethod
    def require_uuid(cls, value: str) -> str:
        if str(UUID(value)) != value:
            raise ValueError("vector_payload_requires_canonical_uuid")
        return value


def vector_payload(chunk: KnowledgeChunk) -> VectorPayload:
    return VectorPayload(
        tenant_id=str(chunk.scope.tenant_id),
        workspace_id=str(chunk.scope.workspace_id),
        base_id=str(chunk.base_id),
        document_id=str(chunk.document_id),
        document_version_id=str(chunk.document_version_id),
        chunk_id=str(chunk.chunk_id),
        content_hash=chunk.content_hash,
    )


class QdrantVectorIndex:
    def __init__(
        self,
        *,
        url: str,
        collection: str,
        api_key: str | None = None,
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("qdrant_requires_trusted_server_url")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", collection):
            raise ValueError("qdrant_collection_invalid")
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 60:
            raise ValueError("qdrant_timeout_invalid")
        self._collection = collection
        self._url = url.rstrip("/")
        self._timeout = timeout_seconds
        self._headers = {"api-key": api_key} if api_key else {}
        self._owns_client = client is None
        self._client = client or httpx.Client(trust_env=False, follow_redirects=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    @property
    def collection(self) -> str:
        return self._collection

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def ensure_collection(self) -> None:
        """Explicit provisioning operation; existing incompatible vectors are never erased."""
        try:
            response = self._client.get(
                f"{self._url}/collections/{self._collection}",
                headers=self._headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise RetrievalUnavailable("qdrant_unavailable") from exc
        if response.status_code == 404:
            self._request(
                "PUT",
                "",
                {
                    "vectors": {
                        "size": EMBEDDING_DIMENSIONS,
                        "distance": "Cosine",
                    }
                },
            )
        self._require_collection()

    def check_collection(self) -> None:
        """Read-only startup check; never provisions or recreates a collection."""
        self._require_collection()

    def _require_collection(self) -> None:
        result = self._request("GET", "")
        if not isinstance(result, dict):
            raise RetrievalUnavailable("qdrant_collection_response_invalid")
        try:
            vectors = result["config"]["params"]["vectors"]
        except (KeyError, TypeError) as exc:
            raise RetrievalUnavailable("qdrant_collection_response_invalid") from exc
        if (
            not isinstance(vectors, dict)
            or vectors.get("size") != EMBEDDING_DIMENSIONS
            or vectors.get("distance") != "Cosine"
        ):
            raise RetrievalUnavailable("qdrant_collection_model_mismatch")

    def upsert(self, chunk: KnowledgeChunk, vector: Sequence[float]) -> str:
        self._require_collection()
        self._require_vector(vector)
        result = self._request(
            "PUT",
            "/points?wait=true",
            {
                "points": [
                    {
                        "id": chunk.point_id,
                        "vector": list(vector),
                        "payload": vector_payload(chunk).model_dump(),
                    }
                ]
            },
        )
        if not isinstance(result, dict) or result.get("status") != "completed":
            raise RetrievalUnavailable("qdrant_write_not_confirmed")
        return chunk.point_id

    def upsert_verified(self, chunk: KnowledgeChunk, vector: Sequence[float]) -> str:
        """Write once, then read back identity and values; never retry an uncertain write.

        The trusted caller still owns authorization, fencing, accounting and SQL
        activation. A read-back is an observation, not a publication receipt.
        """
        point_id = self.upsert(chunk, vector)
        self.verify_points([chunk], [vector])
        return point_id

    def verify_points(
        self,
        chunks: Sequence[KnowledgeChunk],
        vectors: Sequence[Sequence[float]],
        *,
        allow_missing: bool = False,
    ) -> tuple[str, ...]:
        """Verify a bounded batch against trusted source identities and expected E5 vectors.

        This read-only operation can reconcile a lost write acknowledgement.
        It does not assert the completeness of a whole document or grant access.
        Qdrant stores normalized float32 Cosine vectors, so comparisons permit
        float32 rounding (relative 1e-5, absolute 1e-6), not a different vector.
        """
        chunks = tuple(chunks)
        if not 1 <= len(chunks) <= MAX_EMBEDDING_BATCH or len(chunks) != len(vectors):
            raise ValueError("qdrant_verification_batch_invalid")
        first = chunks[0]
        identity = (first.scope, first.base_id, first.document_id, first.document_version_id)
        if any(
            (chunk.scope, chunk.base_id, chunk.document_id, chunk.document_version_id) != identity
            for chunk in chunks
        ):
            raise PermissionError("qdrant_verification_scope_mismatch")
        expected = {chunk.point_id: vector_payload(chunk) for chunk in chunks}
        if len(expected) != len(chunks) or len({chunk.chunk_id for chunk in chunks}) != len(chunks):
            raise ValueError("qdrant_duplicate_point")
        # Copy mutable input vectors before remote I/O, then validate every one.
        expected_vectors = tuple(tuple(vector) for vector in vectors)
        for vector in expected_vectors:
            self._require_vector(vector)
        self._require_collection()
        result = self._request(
            "POST",
            "/points",
            {"ids": list(expected), "with_payload": True, "with_vector": True},
        )
        points = self._validate_points(result, expected)
        if not allow_missing and set(points) != set(expected):
            raise RetrievalUnavailable("qdrant_index_missing_or_stale")
        for chunk, expected_vector in zip(chunks, expected_vectors, strict=True):
            if chunk.point_id not in points:
                continue
            actual = points[chunk.point_id].get("vector")
            if not isinstance(actual, list):
                raise RetrievalUnavailable("qdrant_vector_response_invalid")
            try:
                self._require_vector(actual)
            except (TypeError, ValueError) as exc:
                raise RetrievalUnavailable("qdrant_vector_response_invalid") from exc
            if any(
                not math.isclose(value, wanted, rel_tol=1e-5, abs_tol=1e-6)
                for value, wanted in zip(actual, expected_vector, strict=True)
            ):
                raise RetrievalUnavailable("qdrant_vector_mismatch")
        return tuple(point_id for point_id in expected if point_id in points)

    def verify_document_membership(
        self, chunks: Sequence[KnowledgeChunk], *, allow_missing: bool = False
    ) -> None:
        """Reject missing AND extra points within one exact document/model namespace."""
        chunks = tuple(chunks)
        if not 1 <= len(chunks) <= 10000:
            raise ValueError("qdrant_document_bounds_invalid")
        first = chunks[0]
        identity = (first.scope, first.base_id, first.document_id, first.document_version_id)
        if any(
            (c.scope, c.base_id, c.document_id, c.document_version_id) != identity for c in chunks
        ):
            raise PermissionError("qdrant_verification_scope_mismatch")
        expected = {c.point_id: vector_payload(c) for c in chunks}
        if len(expected) != len(chunks):
            raise ValueError("qdrant_duplicate_point")
        self._require_collection()
        fields = vector_payload(first).model_dump()
        keys = (
            "tenant_id",
            "workspace_id",
            "base_id",
            "document_id",
            "document_version_id",
            "embedding_model",
            "embedding_revision",
        )
        body: dict[str, object] = {
            "filter": {"must": [{"key": k, "match": {"value": fields[k]}} for k in keys]},
            "with_payload": True,
            "with_vector": False,
            "limit": 256,
        }
        seen: set[str] = set()
        offsets: set[str] = set()
        for _ in range(41):
            result = self._request("POST", "/points/scroll", body)
            if not isinstance(result, dict):
                raise RetrievalUnavailable("qdrant_scroll_response_invalid")
            found = self._validate_points(result.get("points"), expected)
            if seen.intersection(found):
                raise RetrievalUnavailable("qdrant_duplicate_point")
            seen.update(found)
            offset = result.get("next_page_offset")
            if offset is None:
                if not allow_missing and seen != set(expected):
                    raise RetrievalUnavailable("qdrant_index_missing_or_stale")
                return
            if not found or not isinstance(offset, str) or offset in offsets:
                raise RetrievalUnavailable("qdrant_scroll_response_invalid")
            offsets.add(offset)
            body["offset"] = offset
        raise RetrievalUnavailable("qdrant_document_bounds_invalid")

    def document_points(
        self,
        scope: RetrievalScope,
        base: UUID,
        document: UUID,
        version: UUID | None,
        chunks: Sequence[KnowledgeChunk],
    ) -> tuple[str, ...]:
        """Return verified, present exact IDs and reject unexpected document points."""
        if any(
            (c.scope, c.base_id, c.document_id) != (scope, base, document)
            or (version is not None and c.document_version_id != version)
            for c in chunks
        ):
            raise ValueError("qdrant_verification_scope_mismatch")
        expected = {c.point_id: vector_payload(c) for c in chunks}
        if len(expected) != len(chunks) or len(chunks) > 10000:
            raise ValueError("qdrant_document_bounds_invalid")
        self._require_collection()
        values = {
            "tenant_id": scope.tenant_id,
            "workspace_id": scope.workspace_id,
            "base_id": base,
            "document_id": document,
        }
        if version is not None:
            values["document_version_id"] = version
        body: dict[str, object] = {
            "filter": {
                "must": [
                    {"key": key, "match": {"value": str(value)}} for key, value in values.items()
                ]
            },
            "with_payload": True,
            "with_vector": False,
            "limit": 256,
        }
        seen: set[str] = set()
        offsets: set[str] = set()
        for _ in range(41):
            result = self._request("POST", "/points/scroll", body)
            if not isinstance(result, dict):
                raise RetrievalUnavailable("qdrant_scroll_response_invalid")
            found = self._validate_points(result.get("points"), expected)
            if seen.intersection(found):
                raise RetrievalUnavailable("qdrant_duplicate_point")
            seen.update(found)
            offset = result.get("next_page_offset")
            if offset is None:
                return tuple(sorted(seen))
            if not found or not isinstance(offset, str) or offset in offsets:
                raise RetrievalUnavailable("qdrant_scroll_response_invalid")
            offsets.add(offset)
            body["offset"] = offset
        raise RetrievalUnavailable("qdrant_document_bounds_invalid")

    def delete_document_point(self, chunk: KnowledgeChunk) -> None:
        """Delete only an exact point with its expected canonical ownership payload."""
        self._require_collection()
        expected = {chunk.point_id: vector_payload(chunk)}
        query = {"ids": [chunk.point_id], "with_payload": True, "with_vector": False}
        if not self._validate_points(self._request("POST", "/points", query), expected):
            return
        result = self._request("POST", "/points/delete?wait=true", {"points": [chunk.point_id]})
        if not isinstance(result, dict) or result.get("status") != "completed":
            raise RetrievalUnavailable("qdrant_delete_unconfirmed")
        if self._validate_points(self._request("POST", "/points", query), expected):
            raise RetrievalUnavailable("qdrant_delete_unconfirmed")

    def search(
        self,
        scope: RetrievalScope,
        chunks: Sequence[KnowledgeChunk],
        vector: Sequence[float],
        *,
        limit: int,
    ) -> tuple[VectorHit, ...]:
        if not chunks or len(chunks) > 256 or type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("qdrant_search_bounds_invalid")
        if any(chunk.scope != scope for chunk in chunks):
            raise PermissionError("qdrant_scope_mismatch")
        expected = {chunk.point_id: vector_payload(chunk) for chunk in chunks}
        if len(expected) != len(chunks):
            raise ValueError("qdrant_duplicate_point")
        self._require_vector(vector)
        self._require_collection()
        points = self._request(
            "POST",
            "/points",
            {
                "ids": list(expected),
                "with_payload": True,
                "with_vector": False,
            },
        )
        found = self._validate_points(points, expected)
        if set(found) != set(expected):
            raise RetrievalUnavailable("qdrant_index_missing_or_stale")
        matches = self._request(
            "POST",
            "/points/search",
            {
                "vector": list(vector),
                "limit": limit,
                "with_payload": True,
                "with_vector": False,
                "filter": {
                    "must": [
                        {"key": "tenant_id", "match": {"value": str(scope.tenant_id)}},
                        {"key": "workspace_id", "match": {"value": str(scope.workspace_id)}},
                        {"key": "embedding_model", "match": {"value": EMBEDDING_MODEL}},
                        {"key": "embedding_revision", "match": {"value": EMBEDDING_REVISION}},
                        {"has_id": list(expected)},
                    ]
                },
            },
        )
        validated = self._validate_points(matches, expected)
        if not validated or len(validated) > limit:
            raise RetrievalUnavailable("qdrant_search_response_invalid")
        hits = []
        for point_id, point in validated.items():
            score = point.get("score")
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not math.isfinite(score)
                or not -1.0001 <= score <= 1.0001
            ):
                raise RetrievalUnavailable("qdrant_score_invalid")
            hits.append(VectorHit(point_id, float(score)))
        return tuple(sorted(hits, key=lambda hit: (-hit.score, hit.point_id)))

    @staticmethod
    def _validate_points(
        points: object,
        expected: dict[str, VectorPayload],
    ) -> dict[str, dict[str, object]]:
        if not isinstance(points, list):
            raise RetrievalUnavailable("qdrant_points_response_invalid")
        found: dict[str, dict[str, object]] = {}
        for point in points:
            if not isinstance(point, dict) or not isinstance(point.get("id"), str):
                raise RetrievalUnavailable("qdrant_point_invalid")
            point_id = point["id"]
            try:
                UUID(point_id)
                payload = VectorPayload.model_validate(point.get("payload"))
            except (ValueError, ValidationError) as exc:
                raise RetrievalUnavailable("qdrant_payload_invalid") from exc
            if point_id in found or expected.get(point_id) != payload:
                raise RetrievalUnavailable("qdrant_payload_mismatch")
            found[point_id] = point
        return found

    @staticmethod
    def _require_vector(vector: Sequence[float]) -> None:
        if len(vector) != EMBEDDING_DIMENSIONS or any(
            type(value) not in {int, float} or not math.isfinite(value) for value in vector
        ):
            raise ValueError("qdrant_embedding_invalid")
        if not math.isclose(sum(value * value for value in vector), 1.0, abs_tol=1e-4):
            raise ValueError("qdrant_embedding_not_normalized")

    def _request(
        self,
        method: str,
        suffix: str,
        body: dict[str, object] | None = None,
    ) -> object:
        try:
            response = self._client.request(
                method,
                f"{self._url}/collections/{self._collection}{suffix}",
                json=body,
                headers=self._headers,
                timeout=self._timeout,
                follow_redirects=False,
            )
            response.raise_for_status()
            envelope = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # A failed write may already have committed remotely. No automatic retry here.
            raise RetrievalUnavailable("qdrant_request_unconfirmed") from exc
        if (
            not isinstance(envelope, dict)
            or envelope.get("status") != "ok"
            or "result" not in envelope
        ):
            raise RetrievalUnavailable("qdrant_response_invalid")
        return envelope["result"]
