"""Owner-provided extraction ranges. Validation supplies no authority."""

from datetime import datetime, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from agent_contracts.manifest import canonicalize_json


class ExtractionRange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    start: int = Field(strict=True, ge=0, le=32767)
    end: int = Field(strict=True, ge=1, le=32768)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start >= self.end:
            raise ValueError("Extraction range must be nonempty")
        return self


class ChunkExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    chunk_id: UUID
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    extraction_allowed: StrictBool
    ranges: tuple[ExtractionRange, ...] = Field(min_length=1, max_length=128)


class KnowledgeCompactionAnnotations(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    schema_version: Literal["1.0"]
    valid_until: datetime
    chunks: tuple[ChunkExtraction, ...] = Field(min_length=1, max_length=10000)

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.valid_until.utcoffset() != timedelta(0):
            raise ValueError("Annotation validity must use UTC")
        if len({chunk.chunk_id for chunk in self.chunks}) != len(self.chunks):
            raise ValueError("Annotation chunk IDs must be unique")
        if sum(len(chunk.ranges) for chunk in self.chunks) > 512:
            raise ValueError("Too many extraction ranges")
        if len(canonicalize_json(self.model_dump(mode="json"))) > 245760:
            raise ValueError("Annotation input exceeds reserved receipt capacity")
        return self


class KnowledgeCompactionReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    schema_version: Literal["1.0"]
    annotation_revision: Literal[1]
    tenant_id: UUID
    workspace_id: UUID
    document_version_id: UUID
    issuing_user_id: UUID
    issued_at: datetime
    deletion_epoch: int = Field(strict=True, ge=0)
    annotations: KnowledgeCompactionAnnotations

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if (
            self.issued_at.utcoffset() != timedelta(0)
            or self.issued_at >= self.annotations.valid_until
        ):
            raise ValueError("Invalid annotation issue time")
        if len(canonicalize_json(self.model_dump(mode="json"))) > 262144:
            raise ValueError("Annotation receipt exceeds limit")
        return self
