"""Public Knowledge read port; every identity is supplied by a trusted host."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from agent_contracts.document_qa import EvidenceItem, KnowledgeSourceDTO
from agent_contracts.knowledge_compaction import KnowledgeCompactionReceipt
from agent_contracts.manifest import canonicalize_json

from platform_common.ingest_authority import SessionBinding


class KnowledgeReadError(RuntimeError):
    def __init__(self, denied: bool) -> None:
        super().__init__("knowledge_access_denied" if denied else "knowledge_backend_unavailable")
        self.denied = denied


@dataclass(frozen=True, slots=True)
class KnowledgeCompactionSource:
    item: EvidenceItem
    deletion_epoch: int
    receipt: KnowledgeCompactionReceipt | None

    @property
    def reference(self) -> str:
        source = self.item.source
        return f"knowledge:{source.document_version_id}:{source.chunk_id}"

    @property
    def revision(self) -> str:
        return sha256(
            canonicalize_json(
                {
                    "source": self.item.source.model_dump(mode="json"),
                    "deletion_epoch": self.deletion_epoch,
                    "receipt": self.receipt.model_dump(mode="json") if self.receipt else None,
                }
            )
        ).hexdigest()


class KnowledgeReadPort(Protocol):
    async def compaction_source(
        self,
        *,
        tenant: UUID,
        workspace: UUID,
        user: UUID,
        parent: SessionBinding,
        source: KnowledgeSourceDTO,
        version: UUID,
        environment: str,
    ) -> KnowledgeCompactionSource: ...
    async def search(
        self,
        *,
        tenant: UUID,
        workspace: UUID,
        user: UUID,
        parent: SessionBinding,
        version: UUID,
        environment: str,
        base: UUID,
        query: str,
        query_id: UUID,
        run: UUID,
        job: UUID,
    ) -> list[EvidenceItem]: ...
    async def source(
        self,
        *,
        tenant: UUID,
        workspace: UUID,
        user: UUID,
        parent: SessionBinding,
        source: KnowledgeSourceDTO,
        version: UUID | None = None,
        environment: str | None = None,
    ) -> EvidenceItem: ...
