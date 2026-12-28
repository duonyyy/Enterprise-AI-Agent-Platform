"""Short RLS transactions. Only immutable publication identities cross network calls."""

from dataclasses import dataclass
from uuid import UUID

from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError
from control_api.modules.knowledge.models.publication import PublicationSnapshot
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .publication import PublicationRepository


@dataclass(frozen=True, slots=True)
class Pin:
    document: UUID
    version: UUID
    model: UUID
    plan: str
    manifest: str
    proof: str
    artifact: str
    chunks: int
    deletion_epoch: int

    def check(self, s: PublicationSnapshot) -> None:
        if self != Pin(
            s.document_id,
            s.version_id,
            s.plan.model_config_id,
            s.plan.sha256,
            s.manifest.sha256,
            s.proof.sha256,
            s.artifact_sha256,
            len(s.chunks),
            s.deletion_epoch,
        ):
            raise KnowledgeError("index_integrity", 409)


@dataclass(frozen=True, slots=True)
class AgentBinding:
    """Optional additional restriction supplied by a trusted runtime caller only."""

    version: UUID
    environment: str


class RetrievalRepository(PublicationRepository):
    async def _access(
        self,
        session: AsyncSession,
        role: str,
        actor: Actor,
        base: UUID,
        binding: AgentBinding | None,
    ) -> None:
        await self.repository.base(session, actor, role, base, "read", read_lock=True)
        if binding is not None:
            allowed = await session.scalar(
                text("""
                SELECT 1 FROM catalog.agent_knowledge_bindings b
                JOIN catalog.agent_publications p USING (tenant_id,workspace_id,agent_version_id)
                JOIN catalog.agent_versions v ON (v.tenant_id,v.workspace_id,v.agent_id,v.id)=
                    (p.tenant_id,p.workspace_id,p.agent_id,p.agent_version_id)
                JOIN catalog.agents a ON (a.tenant_id,a.workspace_id,a.id)=(p.tenant_id,p.workspace_id,p.agent_id)
                WHERE v.bindings_sealed_at IS NOT NULL AND a.archived_at IS NULL
                  AND b.tenant_id=:tenant_id AND b.workspace_id=:workspace_id AND b.base_id=:base
                  AND b.agent_version_id=:agent AND p.environment=:environment
                  AND b.retrieval_policy='{}'::jsonb FOR SHARE OF p,a
                """),
                {
                    **actor.params(),
                    "base": base,
                    "agent": binding.version,
                    "environment": binding.environment,
                },
            )
            if not allowed:
                raise KnowledgeError("not_found", 404)

    async def pins(
        self,
        actor: Actor,
        base: UUID,
        binding: AgentBinding | None,
        existing: tuple[Pin, ...] | None = None,
    ) -> tuple[Pin, ...]:
        async with self.repository.transaction(actor, repeatable=True) as (session, role):
            await self._access(session, role, actor, base, binding)
            # A published version can become superseded while a query is running.
            # Recheck those exact versions, never substitute a newer one.
            rows = (
                await session.execute(
                    text("""
                SELECT v.document_id,v.id,CAST(v.index_plan->>'model_config_id' AS uuid),
                    v.index_plan_sha256,v.parse_manifest_sha256,v.index_verified_sha256,
                    v.index_artifact_sha256,jsonb_array_length(v.index_proof->'points'),d.deletion_epoch
                FROM knowledge.document_versions v JOIN knowledge.documents d
                ON (d.tenant_id,d.workspace_id,d.base_id,d.id)=(v.tenant_id,v.workspace_id,v.base_id,v.document_id)
                WHERE v.tenant_id=:tenant_id AND v.workspace_id=:workspace_id AND v.base_id=:base
                  AND d.deleted_at IS NULL AND NOT d.publication_suspended AND v.published_at IS NOT NULL
                  AND ((:fresh AND v.status='published') OR
                      (v.id=ANY(CAST(:versions AS uuid[])) AND v.status IN ('published','superseded')))
                ORDER BY v.document_id,v.id LIMIT 1025
                """),
                    {
                        **actor.params(),
                        "base": base,
                        "fresh": existing is None,
                        "versions": [pin.version for pin in existing or ()],
                    },
                )
            ).all()
            pins = tuple(Pin(*row) for row in rows)
            if existing is not None and pins != existing:
                raise KnowledgeError("not_found", 404)
            if (
                any(None in row for row in rows)
                or len({item.document for item in pins}) != len(pins)
                or len({item.model for item in pins}) > 1
                or any(item.chunks < 1 for item in pins)
            ):
                raise KnowledgeError("index_integrity", 409)
            if len(pins) > 1024 or sum(item.chunks for item in pins) > 10000:
                raise KnowledgeError("retrieval_capacity_exceeded", 503)
            return pins

    async def read(
        self, actor: Actor, version: UUID, binding: AgentBinding | None
    ) -> PublicationSnapshot:
        async with self.repository.transaction(actor) as (session, role):
            if binding is not None:
                base = await session.scalar(
                    text("""SELECT base_id FROM knowledge.document_versions
                    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version"""),
                    {**actor.params(), "version": version},
                )
                if base is None:
                    raise KnowledgeError("not_found", 404)
                await self._access(session, role, actor, base, binding)
            return await self._snapshot(session, role, actor, version, reading=True)
