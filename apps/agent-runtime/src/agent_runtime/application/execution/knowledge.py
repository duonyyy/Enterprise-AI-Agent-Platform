"""Bounded document_qa_v1 context, with current authority at every release boundary."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import cast
from uuid import UUID, uuid5

from agent_contracts.document_qa import (
    DocumentQAInput,
    EvidenceItem,
    KnowledgeContext,
    KnowledgeSourceDTO,
)
from agent_contracts.manifest import canonicalize_json
from platform_common.ingest_authority import SessionBinding
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.knowledge_read import (
    KnowledgeCompactionSource,
    KnowledgeReadError,
    KnowledgeReadPort,
)
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.run_data import ObjectStorePort
from agent_runtime.auth import RuntimePrincipal, get_parent_session_verifier
from agent_runtime.engines.langgraph.context import ExecutionCapabilityError
from agent_runtime.engines.langgraph.state import AgentRunState
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.settings import RuntimeSettings


class _Objects:
    def __init__(self, objects: ObjectStorePort, bucket: str) -> None:
        self.objects, self.bucket = objects, bucket

    async def get(self, key: str, sha256: str, size: int) -> bytes:
        return await self.objects.get_verified_object(
            bucket=self.bucket,
            key=key,
            expected_sha256=sha256,
            expected_size_bytes=size,
            max_bytes=size,
        )


@asynccontextmanager
async def knowledge_resources(
    settings: RuntimeSettings,
    factory: Callable[[], AsyncSession],
    objects: ObjectStorePort,
    gateway: ModelGateway | None,
) -> AsyncIterator[RunKnowledge | None]:
    if not settings.run_knowledge_enabled:
        yield None
        return
    from control_api.knowledge_api import KnowledgeReader  # approved public facade only

    sessions = RedisIngestSessionAuthority(settings.redis_url)
    try:
        reader = KnowledgeReader(
            factory,
            _Objects(objects, settings.s3_bucket),
            sessions,
            gateway,
            settings.knowledge_qdrant_url,
            settings.knowledge_qdrant_api_key or None,
        )
        yield RunKnowledge(reader, settings)
    finally:
        await sessions.aclose()


class RunKnowledge:
    def __init__(self, reader: KnowledgeReadPort, settings: RuntimeSettings) -> None:
        self.reader, self.settings = reader, settings

    async def compaction_sources(
        self,
        state: AgentRunState,
        principal: RuntimePrincipal,
    ) -> list[KnowledgeCompactionSource]:
        context = KnowledgeContext.model_validate(state.get("knowledge_context"))
        proofs = []
        for item in context.items:
            proof = await self.reader.compaction_source(
                tenant=UUID(principal.tenant_id),
                workspace=UUID(principal.workspace_id),
                user=UUID(principal.user_id),
                parent=await self._parent(principal),
                source=item.source,
                version=UUID(state["agent_version_id"]),
                environment=context.environment,
            )
            if proof.item != item:
                raise KnowledgeReadError(False)
            proofs.append(proof)
        return proofs

    async def _parent(self, principal: RuntimePrincipal) -> SessionBinding:
        if principal.session_id is None:
            raise KnowledgeReadError(True)
        status, value = await asyncio.to_thread(
            get_parent_session_verifier(self.settings).verify_parent_session,
            principal.session_id,
            principal.user_id,
        )
        if status != "OK" or not isinstance(value, dict):
            raise KnowledgeReadError(True)
        issuer, subject, rotation = (
            value.get("issuer"),
            value.get("subject"),
            value.get("rotation_version"),
        )
        if not isinstance(issuer, str) or not isinstance(subject, str) or type(rotation) is not int:
            raise KnowledgeReadError(True)
        return SessionBinding(
            principal.session_id, UUID(principal.user_id), issuer, subject, rotation
        )

    async def prepare(
        self,
        state: AgentRunState,
        principal: RuntimePrincipal,
        gateway: ModelGateway,
        check: Callable[[], Awaitable[None]],
    ) -> dict[str, object]:
        request = DocumentQAInput.model_validate(state.get("inputs"))
        if not request.question.strip() or len(request.question.encode("utf8")) > 8192:
            raise ExecutionCapabilityError("invalid_execution_input", "Invalid document question")
        references = state.get("spec", {}).get("knowledgeRefs")
        if not isinstance(references, list) or not 1 <= len(references) <= 5:
            raise ExecutionCapabilityError(
                "context_budget_exceeded", "At most five bound bases are supported"
            )
        candidates: list[list[EvidenceItem]] = []
        async with asyncio.timeout(60):
            for reference in sorted(references):
                await check()
                parent = await self._parent(principal)
                candidates.append(
                    await self.reader.search(
                        tenant=UUID(principal.tenant_id),
                        workspace=UUID(principal.workspace_id),
                        user=UUID(principal.user_id),
                        parent=parent,
                        version=UUID(state["agent_version_id"]),
                        environment=request.environment,
                        base=UUID(reference),
                        query=request.question,
                        query_id=uuid5(UUID(state["run_id"]), f"document_qa_v1:query:{reference}"),
                        run=UUID(state["run_id"]),
                        job=UUID(state["job_id"]),
                    )
                )
            if not any(candidates):
                raise ExecutionCapabilityError(
                    "knowledge_evidence_unavailable", "No authorized published evidence"
                )
            selected: list[EvidenceItem] = []
            for ordinal in range(5):
                for batch in candidates:
                    if ordinal >= len(batch) or len(selected) == 5:
                        continue
                    proposal = [*selected, batch[ordinal]]
                    rendered = render_evidence(proposal)
                    if UUID(state["model_config_id"]) in gateway.remote_count_routes:
                        await self.recheck(
                            principal,
                            KnowledgeContext(environment=request.environment, items=proposal),
                            UUID(state["agent_version_id"]),
                            check,
                        )
                    if (
                        len(rendered.encode("utf8")) <= 65536
                        and await gateway.measure_evidence_tokens(
                            UUID(state["model_config_id"]),
                            rendered,
                            principal=principal,
                            run_id=UUID(state["run_id"]),
                            job_id=UUID(state["job_id"]),
                        )
                        <= 4096
                    ):
                        selected = proposal
            if not selected:
                raise ExecutionCapabilityError(
                    "context_budget_exceeded", "Evidence exceeds bounded context"
                )
            context = KnowledgeContext(environment=request.environment, items=selected)
            await self.recheck(principal, context, UUID(state["agent_version_id"]), check)
        return cast(dict[str, object], context.model_dump(mode="json"))

    async def recheck(
        self,
        principal: RuntimePrincipal,
        context: KnowledgeContext,
        version: UUID | None,
        check: Callable[[], Awaitable[None]],
    ) -> None:
        async with asyncio.timeout(60):
            for item in context.items:
                await check()
                current = await self.reader.source(
                    tenant=UUID(principal.tenant_id),
                    workspace=UUID(principal.workspace_id),
                    user=UUID(principal.user_id),
                    parent=await self._parent(principal),
                    source=item.source,
                    version=version,
                    environment=context.environment if version else None,
                )
                if current != item:
                    raise KnowledgeReadError(False)
            await check()

    async def recheck_sources(
        self,
        principal: RuntimePrincipal,
        sources: list[KnowledgeSourceDTO],
        check: Callable[[], Awaitable[None]],
    ) -> None:
        async with asyncio.timeout(60):
            for source in sources:
                await check()
                await self.reader.source(
                    tenant=UUID(principal.tenant_id),
                    workspace=UUID(principal.workspace_id),
                    user=UUID(principal.user_id),
                    parent=await self._parent(principal),
                    source=source,
                )
            await check()


def render_evidence(items: list[EvidenceItem]) -> str:
    payload: list[JsonValue] = [item.model_dump(mode="json") for item in items]
    return canonicalize_json({"untrusted_document_evidence": payload}).decode("utf8")


def evidence_provenance(state: AgentRunState, context: KnowledgeContext) -> dict[str, object]:
    return {
        "agent_version_id": state["agent_version_id"],
        "environment": context.environment,
        "graph_revision": "document_qa_v1",
        "context_sha256": hashlib.sha256(
            canonicalize_json(context.model_dump(mode="json"))
        ).hexdigest(),
    }
