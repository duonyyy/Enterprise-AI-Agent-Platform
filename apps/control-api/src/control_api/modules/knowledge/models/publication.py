"""Publication snapshot/ports. No framework or database dependencies."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from agent_contracts.knowledge_indexing import IndexArtifact, IndexPlan, IndexProof, Publication
from platform_common.ingest_authority import SessionEvidence

from .contracts import Actor, Payload


@dataclass(frozen=True, slots=True)
class SourcePointer:
    key: str
    sha256: str
    size_bytes: int

    def payload(self) -> Payload:
        return {"key": self.key, "sha256": self.sha256, "size_bytes": self.size_bytes}


@dataclass(frozen=True, slots=True)
class PublicationSnapshot:
    actor: Actor
    base_id: UUID
    document_id: UUID
    version_id: UUID
    revision: int
    plan: IndexPlan
    proof: IndexProof
    artifact_ref: str
    artifact_sha256: str
    artifact_size_bytes: int
    chunks: tuple[Payload, ...]
    manifest: SourcePointer
    original: SourcePointer
    normalized: SourcePointer


class PublicationPort(Protocol):
    async def inspect(self, actor: Actor, version: UUID) -> PublicationSnapshot: ...
    async def publish(
        self, snapshot: PublicationSnapshot, expected: int, evidence: SessionEvidence
    ) -> Publication: ...


class IndexObjectsPort(Protocol):
    async def get(self, key: str, sha256: str, size: int) -> bytes: ...


class IndexVerifierPort(Protocol):
    async def verify(self, artifact: IndexArtifact, chunks: tuple[Payload, ...]) -> None: ...
