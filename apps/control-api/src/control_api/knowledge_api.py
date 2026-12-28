"""Public in-process Knowledge read facade (DEC-09A), composed by trusted hosts.

No session issuance, new service credential, HTTP executor or authority from content.
All policy remains with existing Knowledge repositories and services.
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

from agent_contracts.document_qa import EvidenceItem, KnowledgeSourceDTO
from agent_contracts.knowledge_compaction import KnowledgeCompactionReceipt
from agent_contracts.knowledge_retrieval import SearchRequest
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityPort,
    SessionAuthorityUnavailable,
    SessionBinding,
)
from platform_common.knowledge_read import KnowledgeCompactionSource, KnowledgeReadError
from platform_common.knowledge_types import RetrievalUnavailable
from platform_common.object_contracts import RunDataError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError
from control_api.modules.knowledge.models.publication import IndexObjectsPort
from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
from control_api.modules.knowledge.repositories.retrieval import AgentBinding, RetrievalRepository
from control_api.modules.knowledge.services.retrieval import RetrievalService, descriptor

if TYPE_CHECKING:
    from agent_runtime.knowledge_api import ModelGateway

logger = logging.getLogger(__name__)


class KnowledgeReader:
    async def lock_compaction_sources(
        self,
        session: AsyncSession,
        *,
        tenant: UUID,
        workspace: UUID,
        user: UUID,
        version: UUID,
        environment: str,
        sources: list[KnowledgeCompactionSource],
    ) -> None:
        """Recheck pinned metadata in the caller's fenced transaction, without I/O."""
        if not 1 <= len(sources) <= 5:
            raise KnowledgeReadError(True)
        actor = Actor(tenant, workspace, user)
        role = await session.scalar(
            text(
                "SELECT role FROM iam.memberships WHERE tenant_id=:tenant_id "
                "AND workspace_id=:workspace_id AND user_id=:user_id AND status='active' FOR SHARE"
            ),
            actor.params(),
        )
        if role is None:
            raise KnowledgeReadError(True)
        for proof in sorted(sources, key=lambda item: (item.item.source.base_id, item.reference)):
            source = proof.item.source
            await self.repository._access(
                session, str(role), actor, source.base_id, AgentBinding(version, environment)
            )
            snapshot = await self.repository._snapshot(
                session, str(role), actor, source.document_version_id, reading=True
            )
            chunk = next(
                (row for row in snapshot.chunks if row["id"] == str(source.chunk_id)), None
            )
            receipt = (
                KnowledgeCompactionReceipt.model_validate(snapshot.compaction_annotations)
                if snapshot.compaction_annotations is not None
                else None
            )
            if (
                chunk is None
                or snapshot.deletion_epoch != proof.deletion_epoch
                or receipt != proof.receipt
                or descriptor(snapshot, chunk) != source.model_dump(mode="json")
                or chunk["content"] != proof.item.text
            ):
                raise KnowledgeReadError(True)
        now = await session.scalar(text("SELECT clock_timestamp()"))
        if any(proof.receipt and proof.receipt.annotations.valid_until <= now for proof in sources):
            raise KnowledgeReadError(True)

    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        objects: IndexObjectsPort,
        sessions: SessionAuthorityPort,
        gateway: "ModelGateway | None",
        url: str,
        key: str | None = None,
    ) -> None:
        self.repository = RetrievalRepository(KnowledgeRepository(factory))
        self.objects, self.sessions, self.gateway, self.url, self.key = (
            objects,
            sessions,
            gateway,
            url,
            key,
        )

    def _service(self, version: UUID | None, environment: str | None) -> RetrievalService:
        binding = AgentBinding(version, environment) if version and environment else None
        return RetrievalService(
            self.repository, self.objects, self.sessions, self.gateway, self.url, self.key, binding
        )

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
    ) -> list[EvidenceItem]:
        service = self._service(version, environment)
        actor = Actor(tenant, workspace, user, parent)
        try:
            hits = await service.search(
                actor,
                base,
                SearchRequest(query=query, top_k=5),
                query_id=query_id,
                run_identity=(run, job),
            )
            values = hits["hits"]
            if not isinstance(values, list):
                raise TypeError("Invalid retrieval response")
            result = []
            for value in values:
                if not isinstance(value, dict):
                    raise TypeError("Invalid hit")
                descriptor = KnowledgeSourceDTO.model_validate(value["source"])
                opened = await service.source(
                    actor, descriptor.document_version_id, descriptor.chunk_id
                )
                item = EvidenceItem.model_validate(
                    {"source": opened["source"], "text": opened["text"]}
                )
                if item.source != descriptor:
                    raise ValueError("Source identity changed")
                result.append(item)
            return result
        except KnowledgeError as exc:
            logger.warning("Knowledge execution search refused (%s, %s)", exc.code, exc.status)
            raise KnowledgeReadError(exc.status in (401, 403, 404)) from None
        except IngestAuthorityDenied:
            raise KnowledgeReadError(True) from None
        except (
            SQLAlchemyError,
            SessionAuthorityUnavailable,
            RetrievalUnavailable,
            RunDataError,
            OSError,
            TimeoutError,
            ValueError,
            TypeError,
        ) as exc:
            logger.warning("Knowledge execution search unavailable (%s)", type(exc).__name__)
            raise KnowledgeReadError(False) from None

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
    ) -> EvidenceItem:
        try:
            value = await self._service(version, environment).source(
                Actor(tenant, workspace, user, parent), source.document_version_id, source.chunk_id
            )
            item = EvidenceItem.model_validate({"source": value["source"], "text": value["text"]})
            if item.source != source:
                raise KnowledgeReadError(False)
            return item
        except KnowledgeError as exc:
            raise KnowledgeReadError(exc.status in (401, 403, 404)) from None
        except IngestAuthorityDenied:
            raise KnowledgeReadError(True) from None
        except (
            SQLAlchemyError,
            SessionAuthorityUnavailable,
            RetrievalUnavailable,
            RunDataError,
            OSError,
            TimeoutError,
            ValueError,
        ):
            raise KnowledgeReadError(False) from None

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
    ) -> KnowledgeCompactionSource:
        """Return current owner annotations with the exact authorized leaf source."""
        actor = Actor(tenant, workspace, user, parent)
        try:
            value, snapshot = await self._service(version, environment).source_snapshot(
                actor, source.document_version_id, source.chunk_id
            )
            item = EvidenceItem.model_validate({"source": value["source"], "text": value["text"]})
            if item.source != source:
                raise KnowledgeReadError(False)
            receipt = (
                KnowledgeCompactionReceipt.model_validate(snapshot.compaction_annotations)
                if snapshot.compaction_annotations is not None
                else None
            )
            if receipt is not None and (
                receipt.tenant_id != tenant
                or receipt.workspace_id != workspace
                or receipt.document_version_id != source.document_version_id
                or receipt.deletion_epoch != snapshot.deletion_epoch
            ):
                raise KnowledgeReadError(True)
            return KnowledgeCompactionSource(item, snapshot.deletion_epoch, receipt)
        except KnowledgeError as exc:
            raise KnowledgeReadError(exc.status in (401, 403, 404)) from None
        except IngestAuthorityDenied:
            raise KnowledgeReadError(True) from None
        except (
            SQLAlchemyError,
            SessionAuthorityUnavailable,
            RetrievalUnavailable,
            RunDataError,
            OSError,
            TimeoutError,
            ValueError,
            TypeError,
        ):
            raise KnowledgeReadError(False) from None
