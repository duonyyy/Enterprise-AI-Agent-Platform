"""Public Knowledge read port; every identity is supplied by a trusted host."""

from typing import Protocol
from uuid import UUID

from agent_contracts.document_qa import EvidenceItem, KnowledgeSourceDTO

from platform_common.ingest_authority import SessionBinding


class KnowledgeReadError(RuntimeError):
    def __init__(self, denied: bool) -> None:
        super().__init__("knowledge_access_denied" if denied else "knowledge_backend_unavailable")
        self.denied = denied


class KnowledgeReadPort(Protocol):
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
