"""Typed 08-D identities; a plan or proof never grants authorization."""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .knowledge_compaction import KnowledgeCompactionAnnotations
from .knowledge_intake import canonical_intake


class IndexPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    model_config_id: UUID
    model: Literal["intfloat/multilingual-e5-small"] = "intfloat/multilingual-e5-small"
    revision: Literal["614241f622f53c4eeff9890bdc4f31cfecc418b3"] = (
        "614241f622f53c4eeff9890bdc4f31cfecc418b3"
    )
    dimensions: Literal[384] = 384
    distance: Literal["Cosine"] = "Cosine"
    collection: str = Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(canonical_intake(self.model_dump(mode="json"))).hexdigest()


class IndexedPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chunk_id: UUID
    point_id: UUID
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    vector_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class IndexProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    plan_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    points: tuple[IndexedPoint, ...] = Field(min_length=1, max_length=10000)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(canonical_intake(self.model_dump(mode="json"))).hexdigest()


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    document_id: UUID
    document_version_id: UUID
    revision: int = Field(ge=1, le=9223372036854775807)
    status: Literal["published"] = "published"


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    compaction_annotations: KnowledgeCompactionAnnotations | None = None


class IndexReadyEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: UUID
    workspace_id: UUID
    document_version_id: UUID
    proof_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class DocumentPublishedEvent(Publication):
    tenant_id: UUID
    workspace_id: UUID


class IndexedVector(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    point: IndexedPoint
    vector: tuple[float, ...] = Field(min_length=384, max_length=384)


class IndexArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: UUID
    workspace_id: UUID
    base_id: UUID
    document_id: UUID
    document_version_id: UUID
    plan: IndexPlan
    vectors: tuple[IndexedVector, ...] = Field(min_length=1, max_length=10000)

    def proof(self) -> IndexProof:
        ids = [v.point.chunk_id for v in self.vectors]
        if len(set(ids)) != len(ids) or len({v.point.point_id for v in self.vectors}) != len(ids):
            raise ValueError("duplicate_index_member")
        for member in self.vectors:
            if vector_digest(member.vector) != member.point.vector_sha256:
                raise ValueError("index_vector_digest_mismatch")
        return IndexProof(plan_sha256=self.plan.sha256, points=tuple(v.point for v in self.vectors))


def vector_digest(vector: Sequence[float]) -> str:
    if len(vector) != 384 or any(
        type(v) not in (float, int) or not math.isfinite(v) for v in vector
    ):
        raise ValueError("index_vector_invalid")
    if not math.isclose(sum(v * v for v in vector), 1.0, abs_tol=1e-4):
        raise ValueError("index_vector_not_normalized")
    return hashlib.sha256(struct.pack("<384f", *vector)).hexdigest()
