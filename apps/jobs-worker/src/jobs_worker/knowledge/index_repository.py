"""08-D SQL owner, reusing the 08-C grant/domain/lease lock order."""

from __future__ import annotations

import hashlib
from typing import cast
from uuid import UUID

from agent_contracts.knowledge_indexing import IndexArtifact, IndexPlan, IndexReadyEvent
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import LeaseIdentity
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope
from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .processing_artifacts import ProcessingIntegrityError
from .processing_repository import SELECT_SNAPSHOT, ProcessingRepository, ProcessingSnapshot

INDEX_SNAPSHOT = SELECT_SNAPSHOT.replace(
    " j.*,",
    " v.index_plan,v.index_plan_sha256,v.index_proof,v.index_verified_sha256,"
    "v.index_artifact_ref,v.index_artifact_sha256,v.index_artifact_size_bytes,j.*,",
)


class IndexRepository(ProcessingRepository):
    async def _snapshot(self, s: AsyncSession, job: UUID) -> ProcessingSnapshot:
        row = (await s.execute(text(INDEX_SNAPSHOT), self.params(job))).mappings().one_or_none()
        if row is None:
            raise ProcessingIntegrityError("index_job_unavailable")
        return ProcessingSnapshot(row)

    async def pin(self, lease: LeaseIdentity, model_id: UUID, collection: str) -> IndexPlan:
        before, parent = await self.authorize(UUID(lease.job_id))
        async with self.transaction() as session:
            r = (await self._lock_domain(session, before, parent)).row
            await self._fence(session, lease)
            plan = IndexPlan(
                model_config_id=model_id,
                collection=collection,
                manifest_sha256=str(r["parse_manifest_sha256"]),
            )
            if r["index_plan"] is not None:
                if (
                    IndexPlan.model_validate(r["index_plan"]) != plan
                    or r["index_plan_sha256"] != plan.sha256
                ):
                    raise ProcessingIntegrityError("index_plan_changed")
                return plan
            await session.execute(
                text("""UPDATE knowledge.document_versions
                SET index_plan=CAST(:plan AS jsonb),index_plan_sha256=:hash
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version"""),
                {
                    **self.params(UUID(lease.job_id)),
                    "version": r["document_version_id"],
                    "plan": plan.model_dump_json(),
                    "hash": plan.sha256,
                },
            )
            parent.require_fresh()
            return plan

    async def chunks(self, lease: LeaseIdentity) -> tuple[dict[str, JsonValue], ...]:
        snapshot = await self.barrier(lease)
        async with self.transaction() as session:
            rows = (
                (
                    await session.execute(
                        text("""SELECT id,ordinal,content,token_count,metadata
                FROM knowledge.chunks WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                AND document_version_id=:version ORDER BY ordinal LIMIT 10001"""),
                        {
                            **self.params(UUID(lease.job_id)),
                            "version": snapshot.row["document_version_id"],
                        },
                    )
                )
                .mappings()
                .all()
            )
        if not 1 <= len(rows) <= 10000:
            raise ProcessingIntegrityError("index_chunk_bounds")
        return tuple(
            {
                "id": str(row["id"]),
                "ordinal": row["ordinal"],
                "content": row["content"],
                "token_count": row["token_count"],
                "metadata": cast(JsonValue, row["metadata"]),
            }
            for row in rows
        )

    async def activate(
        self,
        lease: LeaseIdentity,
        artifact: IndexArtifact,
        artifact_key: str,
        artifact_bytes: bytes,
    ) -> None:
        proof = artifact.proof()
        before, parent = await self.authorize(UUID(lease.job_id))
        async with self.transaction() as session:
            r = (await self._lock_domain(session, before, parent)).row
            await self._fence(session, lease)
            if r["index_plan_sha256"] != artifact.plan.sha256 or str(
                r["document_version_id"]
            ) != str(artifact.document_version_id):
                raise ProcessingIntegrityError("index_activation_binding")
            # Canonical source/profile binding was checked before computation.
            # Lock and compare the exact SQL source set once more before activation.
            rows = (
                (
                    await session.execute(
                        text("""SELECT id,content FROM knowledge.chunks
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_version_id=:version
                ORDER BY ordinal FOR SHARE"""),
                        {
                            **self.params(UUID(lease.job_id)),
                            "version": artifact.document_version_id,
                        },
                    )
                )
                .mappings()
                .all()
            )
            if [
                (str(row["id"]), hashlib.sha256(str(row["content"]).encode()).hexdigest())
                for row in rows
            ] != [(str(v.point.chunk_id), v.point.content_sha256) for v in artifact.vectors]:
                raise ProcessingIntegrityError("index_members_changed")
            if (
                artifact.tenant_id,
                artifact.workspace_id,
                artifact.base_id,
                artifact.document_id,
                artifact.document_version_id,
            ) != (
                self.tenant_id,
                self.workspace_id,
                r["base_id"],
                r["document_id"],
                r["document_version_id"],
            ):
                raise ProcessingIntegrityError("index_activation_scope_mismatch")
            for row, point in zip(rows, proof.points, strict=True):
                source = KnowledgeChunk(
                    RetrievalScope(self.tenant_id, self.workspace_id),
                    artifact.base_id,
                    artifact.document_id,
                    artifact.document_version_id,
                    point.chunk_id,
                    str(row["content"]),
                )
                if source.point_id != str(point.point_id):
                    raise ProcessingIntegrityError("index_point_identity_mismatch")
            for point in proof.points:
                await session.execute(
                    text("""INSERT INTO knowledge.vector_refs
                  (tenant_id,workspace_id,chunk_id,collection_name,point_id,embedding_model,
                   embedding_revision,content_sha256,vector_sha256,state,indexed_at)
                  VALUES(:tenant_id,:workspace_id,:chunk,:collection,:point,:model,:revision,:content,:vector,'indexed',clock_timestamp())
                  ON CONFLICT(tenant_id,workspace_id,chunk_id,embedding_model) DO UPDATE SET
                  state=EXCLUDED.state,indexed_at=EXCLUDED.indexed_at
                  WHERE knowledge.vector_refs.point_id=EXCLUDED.point_id
                    AND knowledge.vector_refs.collection_name=EXCLUDED.collection_name
                    AND knowledge.vector_refs.embedding_revision=EXCLUDED.embedding_revision
                    AND knowledge.vector_refs.content_sha256=EXCLUDED.content_sha256
                    AND knowledge.vector_refs.vector_sha256=EXCLUDED.vector_sha256"""),
                    {
                        **self.params(UUID(lease.job_id)),
                        "chunk": point.chunk_id,
                        "point": point.point_id,
                        "collection": artifact.plan.collection,
                        "model": artifact.plan.model,
                        "revision": artifact.plan.revision,
                        "content": point.content_sha256,
                        "vector": point.vector_sha256,
                    },
                )
            await self._fence(session, lease)
            parent.require_fresh()
            await session.execute(
                text("""UPDATE knowledge.document_versions SET status='ready',
                index_proof=CAST(:proof AS jsonb),index_verified_sha256=:hash,index_verified_at=clock_timestamp(),
                index_artifact_ref=:ref,index_artifact_sha256=:artifact_hash,index_artifact_size_bytes=:size
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version"""),
                {
                    **self.params(UUID(lease.job_id)),
                    "version": artifact.document_version_id,
                    "proof": proof.model_dump_json(),
                    "hash": proof.sha256,
                    "ref": artifact_key,
                    "artifact_hash": hashlib.sha256(artifact_bytes).hexdigest(),
                    "size": len(artifact_bytes),
                },
            )
            await session.execute(
                text("""UPDATE knowledge.ingestion_jobs SET status='succeeded',
                error_code=NULL,finished_at=clock_timestamp() WHERE tenant_id=:tenant_id
                AND workspace_id=:workspace_id AND id=:id"""),
                {**self.params(UUID(lease.job_id)), "id": r["ingestion_job_id"]},
            )
            await session.execute(
                text("""UPDATE runtime.jobs SET status='done',leased_by=NULL,
                leased_until=NULL,lease_token=NULL WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"""),
                self.params(UUID(lease.job_id)),
            )

            await session.execute(
                text("""INSERT INTO governance.audit_events
                (tenant_id,workspace_id,actor_subject,action,resource_type,resource_id,outcome)
                VALUES(:tenant_id,:workspace_id,:actor,'knowledge.index.ready','knowledge.document_version',:version,'succeeded')"""),
                {
                    **self.params(UUID(lease.job_id)),
                    "actor": str(r["user_id"]),
                    "version": str(artifact.document_version_id),
                },
            )
            await PostgresOutboxEventBus(self.factory).publish_in_transaction(
                session,
                "knowledge.index.ready",
                f"{self.tenant_id}:{self.workspace_id}",
                IndexReadyEvent(
                    tenant_id=self.tenant_id,
                    workspace_id=self.workspace_id,
                    document_version_id=artifact.document_version_id,
                    proof_sha256=proof.sha256,
                ).model_dump(mode="json"),
                aggregate_type="knowledge.document_version",
                aggregate_id=artifact.document_version_id,
                event_type="knowledge.index.ready.v1",
            )
            parent.require_fresh()

    async def confirm(self, job: UUID, artifact: IndexArtifact) -> bool:
        # Lost COMMIT ACK: fresh connection observes only the exact committed proof.
        snapshot = await self.inspect(job)
        r = snapshot.row
        return bool(
            r["version_status"] in ("ready", "published", "superseded")
            and r["status"] == "done"
            and r["ingestion_status"] == "succeeded"
            and r["index_verified_sha256"] == artifact.proof().sha256
            and r["index_plan_sha256"] == artifact.plan.sha256
        )

    async def fail_index(self, lease: LeaseIdentity, code: str) -> None:
        if code not in {
            "integrity_mismatch",
            "authority_denied",
            "outcome_unknown",
            "attempts_exhausted",
        }:
            raise ValueError("index_error_code_invalid")
        before = await self.inspect(UUID(lease.job_id))
        async with self.transaction() as session:
            r = (await self._lock_domain(session, before, None, permissions=False)).row
            await self._fence(session, lease)
            if r["version_status"] != "ingesting":
                raise ProcessingIntegrityError("index_already_activated")
            await session.execute(
                text("""UPDATE knowledge.ingestion_jobs SET status='failed',
                error_code=:code,finished_at=clock_timestamp() WHERE tenant_id=:tenant_id
                AND workspace_id=:workspace_id AND id=:id"""),
                {**self.params(UUID(lease.job_id)), "id": r["ingestion_job_id"], "code": code},
            )
            await session.execute(
                text("""UPDATE knowledge.document_versions SET status='failed'
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"""),
                {**self.params(UUID(lease.job_id)), "id": r["document_version_id"]},
            )
            await session.execute(
                text("""UPDATE runtime.jobs SET status='dead',closed_reason=:reason,
                leased_by=NULL,leased_until=NULL,lease_token=NULL WHERE tenant_id=:tenant_id
                AND workspace_id=:workspace_id AND id=:job_id"""),
                {
                    **self.params(UUID(lease.job_id)),
                    "reason": code
                    if code in {"authority_denied", "outcome_unknown", "attempts_exhausted"}
                    else "execution_failed",
                },
            )
