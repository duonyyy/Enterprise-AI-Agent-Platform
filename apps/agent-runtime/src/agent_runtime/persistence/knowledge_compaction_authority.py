"""Current Knowledge ownership at the fenced compaction storage boundary."""

from datetime import datetime
from typing import Protocol, cast
from uuid import UUID

from agent_contracts.compaction_spec import (
    CompactionRequest,
    CompactionValidationError,
    GroupAnnotation,
    SourceSpan,
)
from agent_contracts.document_qa import DocumentQAInput, KnowledgeContext
from platform_common.knowledge_read import KnowledgeCompactionSource, KnowledgeReadPort
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.knowledge import RunKnowledge
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.engines.langgraph.state import AgentRunState


class _LockedKnowledge(KnowledgeReadPort, Protocol):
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
    ) -> None: ...


def source_annotation(proof: KnowledgeCompactionSource) -> GroupAnnotation:
    source = proof.item.source
    selected = None
    if proof.receipt:
        selected = next(
            (
                chunk
                for chunk in proof.receipt.annotations.chunks
                if chunk.chunk_id == source.chunk_id
            ),
            None,
        )
    if selected is None:
        return GroupAnnotation(
            group_id=proof.reference, extraction_allowed=False, archive_ref=None, highlights=[]
        )
    if selected.content_sha256 != source.content_sha256:
        raise CompactionValidationError("source_invalid")
    if any(span.end > len(proof.item.text) for span in selected.ranges):
        raise CompactionValidationError("source_invalid")
    return GroupAnnotation(
        group_id=proof.reference,
        extraction_allowed=selected.extraction_allowed,
        archive_ref=proof.reference,
        highlights=[
            SourceSpan(
                segment_id=proof.reference,
                start=span.start,
                end=span.end,
                quote=proof.item.text[span.start : span.end],
            )
            for span in selected.ranges
        ],
    )


class KnowledgeCompactionAuthority:
    def __init__(self, knowledge: RunKnowledge, state: AgentRunState, principal: RuntimePrincipal):
        self.knowledge, self.state, self.principal = knowledge, state, principal

    async def check(
        self,
        request: CompactionRequest,
        *,
        masked: bool = False,
    ) -> list[KnowledgeCompactionSource]:
        proofs = await self.knowledge.compaction_sources(self.state, self.principal)
        leaves = [
            segment for segment in request.context.segments if segment.kind == "retrieved_data"
        ]
        if len(leaves) != len(proofs) or len({proof.reference for proof in proofs}) != len(proofs):
            raise CompactionValidationError("source_invalid")
        expected = []
        for segment, proof in zip(leaves, proofs, strict=True):
            if (
                segment.source_ref != proof.reference
                or segment.group_id != proof.reference
                or segment.segment_id != proof.reference
                or segment.source_revision != proof.revision
                or segment.retention != "optional"
                or (not masked and segment.content != proof.item.text)
            ):
                raise CompactionValidationError("source_invalid")
            annotation = source_annotation(proof)
            if masked:
                annotation = annotation.model_copy(
                    update={
                        "highlights": [
                            span.model_copy(update={"quote": " "}) for span in annotation.highlights
                        ]
                    }
                )
            expected.append(annotation)
        if request.annotations != expected:
            raise CompactionValidationError("source_invalid")
        return proofs

    async def lock(
        self,
        session: AsyncSession,
        proofs: list[KnowledgeCompactionSource],
    ) -> None:
        principal = self.principal
        context = KnowledgeContext.model_validate(self.state.get("knowledge_context"))
        if (
            DocumentQAInput.model_validate(self.state.get("inputs")).environment
            != context.environment
        ):
            raise CompactionValidationError("source_invalid")
        await cast(_LockedKnowledge, self.knowledge.reader).lock_compaction_sources(
            session,
            tenant=UUID(principal.tenant_id),
            workspace=UUID(principal.workspace_id),
            user=UUID(principal.user_id),
            version=UUID(self.state["agent_version_id"]),
            environment=context.environment,
            sources=proofs,
        )

    async def contents(self) -> dict[str, str]:
        return {
            proof.reference: proof.item.text
            for proof in await self.knowledge.compaction_sources(self.state, self.principal)
        }

    @staticmethod
    def expiry(proofs: list[KnowledgeCompactionSource], fallback: datetime) -> datetime:
        return min(
            [
                fallback,
                *(
                    proof.receipt.annotations.valid_until
                    for proof in proofs
                    if proof.receipt is not None
                ),
            ]
        )
