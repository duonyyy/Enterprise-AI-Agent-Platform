"""Read/manage publication, with all remote reads outside the final transaction."""

import hashlib
import time
from datetime import timedelta
from uuid import UUID

from agent_contracts.knowledge_compaction import (
    KnowledgeCompactionAnnotations,
    KnowledgeCompactionReceipt,
)
from agent_contracts.knowledge_indexing import (
    DocumentPublishedEvent,
    IndexPlan,
    IndexProof,
    Publication,
)
from agent_contracts.manifest import canonicalize_json
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError, Payload
from control_api.modules.knowledge.models.publication import (
    PublicationSnapshot,
    RestoreSnapshot,
    SourcePointer,
)
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.ingest_authority import SessionEvidence
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .repository import KnowledgeRepository


class PublicationRepository:
    def __init__(self, repository: KnowledgeRepository) -> None:
        self.repository = repository

    async def _snapshot(
        self,
        session: AsyncSession,
        role: str,
        actor: Actor,
        version: UUID,
        *,
        reading: bool = False,
        restoring: bool = False,
    ) -> PublicationSnapshot:
        repo = self.repository
        selector = (
            (
                await session.execute(
                    text("""SELECT document_id,base_id FROM knowledge.document_versions
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version"""),
                    {**actor.params(), "version": version},
                )
            )
            .mappings()
            .one_or_none()
        )
        if selector is None:
            raise KnowledgeError("not_found", 404)
        _, actions = await repo.base(session, actor, role, selector["base_id"], read_lock=reading)
        if reading and "read" not in actions:
            raise KnowledgeError("not_found", 404)
        if restoring and "manage" not in actions:
            raise KnowledgeError("forbidden", 403)
        if not (reading or restoring) and not {"read", "manage"} <= actions:
            raise KnowledgeError("forbidden", 403)
        lock_clause = " FOR SHARE" if reading else " FOR UPDATE"
        document = (
            (
                await session.execute(
                    text(
                        """SELECT revision,deleted_at,base_id,publication_suspended,deletion_epoch FROM knowledge.documents
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"""
                        + lock_clause
                    ),
                    {**actor.params(), "id": selector["document_id"]},
                )
            )
            .mappings()
            .one_or_none()
        )
        row = (
            (
                await session.execute(
                    text(
                        """SELECT * FROM knowledge.document_versions
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"""
                        + lock_clause
                    ),
                    {**actor.params(), "id": version},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            document is None
            or (document["deleted_at"] is not None and not restoring)
            or row is None
        ):
            raise KnowledgeError("not_found", 404)
        if row["base_id"] != document["base_id"] or row["document_id"] != selector["document_id"]:
            raise KnowledgeError("not_found", 404)
        if reading and (
            document["publication_suspended"]
            or row["status"] not in ("published", "superseded")
            or row["published_at"] is None
        ):
            raise KnowledgeError("not_found", 404)
        review_states = (
            ("ready", "published", "superseded") if restoring else ("ready", "published")
        )
        if (not reading and row["status"] not in review_states) or row["index_proof"] is None:
            raise KnowledgeError("version_not_ready", 409)
        plan = IndexPlan.model_validate(row["index_plan"])
        proof = IndexProof.model_validate(row["index_proof"])
        if (
            plan.sha256 != row["index_plan_sha256"]
            or proof.sha256 != row["index_verified_sha256"]
            or proof.plan_sha256 != plan.sha256
            or plan.manifest_sha256 != row["parse_manifest_sha256"]
        ):
            raise KnowledgeError("index_integrity", 409)
        model = (
            await session.execute(
                text("""SELECT id FROM catalog.model_configs
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id
            AND status='active' AND provider='local' AND provider_model_id=:model FOR SHARE"""),
                {**actor.params(), "id": plan.model_config_id, "model": plan.model},
            )
        ).scalar_one_or_none()
        if model is None:
            raise KnowledgeError("dependency_unavailable", 503 if reading else 409)
        rows = (
            (
                await session.execute(
                    text("""SELECT c.id,c.ordinal,c.content,c.metadata,r.point_id,
            r.content_sha256,r.vector_sha256,r.collection_name,r.embedding_model,r.embedding_revision,r.state
            FROM knowledge.chunks c LEFT JOIN knowledge.vector_refs r
            ON (r.tenant_id,r.workspace_id,r.chunk_id)=(c.tenant_id,c.workspace_id,c.id)
            WHERE c.tenant_id=:tenant_id AND c.workspace_id=:workspace_id AND c.document_version_id=:version
            ORDER BY c.ordinal LIMIT 10001"""),
                    {**actor.params(), "version": version},
                )
            )
            .mappings()
            .all()
        )
        if len(rows) != len(proof.points):
            raise KnowledgeError("index_integrity", 409)
        for chunk_row, point in zip(rows, proof.points, strict=True):
            if (
                chunk_row["id"],
                chunk_row["point_id"],
                chunk_row["content_sha256"],
                chunk_row["vector_sha256"],
                chunk_row["collection_name"],
                chunk_row["embedding_model"],
                chunk_row["embedding_revision"],
                chunk_row["state"],
            ) != (
                point.chunk_id,
                point.point_id,
                point.content_sha256,
                point.vector_sha256,
                plan.collection,
                plan.model,
                plan.revision,
                "indexed",
            ):
                raise KnowledgeError("index_integrity", 409)
        return PublicationSnapshot(
            actor,
            selector["base_id"],
            selector["document_id"],
            version,
            document["revision"],
            plan,
            proof,
            row["index_artifact_ref"],
            row["index_artifact_sha256"],
            row["index_artifact_size_bytes"],
            tuple(
                {
                    "id": str(row["id"]),
                    "ordinal": row["ordinal"],
                    "content": row["content"],
                    "metadata": row["metadata"],
                }
                for row in rows
            ),
            SourcePointer(
                row["parse_manifest_ref"],
                row["parse_manifest_sha256"],
                row["parse_manifest_size_bytes"],
            ),
            SourcePointer(
                row["object_key"], str(row["checksum_sha256"]).strip(), row["file_size_bytes"]
            ),
            SourcePointer(
                row["normalized_ref"],
                row["normalized_artifact_sha256"],
                row["normalized_size_bytes"],
            ),
            document["deletion_epoch"],
            row.get("compaction_annotations"),
            row["published_at"],
        )

    async def inspect(self, actor: Actor, version: UUID) -> PublicationSnapshot:
        async with self.repository.transaction(actor) as (session, role):
            return await self._snapshot(session, role, actor, version)

    async def _restore_snapshot(
        self, session: AsyncSession, role: str, actor: Actor, document: UUID, expected: int
    ) -> RestoreSnapshot:
        row, actions = await self.repository.locked_document(session, actor, role, document)
        if "manage" not in actions:
            raise KnowledgeError("forbidden", 403)
        self.repository.cas(row, expected)
        now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if row["purge_claim_id"] is not None:
            raise KnowledgeError("purge_in_progress", 409)
        if row["deleted_at"] is None or now >= row["deleted_at"] + timedelta(hours=720):
            raise KnowledgeError("restore_unavailable", 409)
        params = {**actor.params(), "document": document}
        # Current intake/index writers cannot start once the document is tombstoned.
        # A previously dispatched writer without a terminal proof keeps restore closed.
        ambiguous = (
            await session.execute(
                text("""
            SELECT EXISTS (
                SELECT 1 FROM knowledge.document_versions v
                LEFT JOIN knowledge.ingestion_jobs j ON
                    (j.tenant_id,j.workspace_id,j.document_version_id)
                    =(v.tenant_id,v.workspace_id,v.id)
                LEFT JOIN runtime.jobs r ON (r.tenant_id,r.workspace_id,r.id)
                    =(j.tenant_id,j.workspace_id,j.runtime_job_id)
                WHERE v.tenant_id=:tenant_id AND v.workspace_id=:workspace_id AND v.document_id=:document
                    AND (v.receipt_phase IN ('reserved','unknown')
                      OR v.knowledge_write_token IS NOT NULL OR v.knowledge_write_unconfirmed
                      OR r.knowledge_write_token IS NOT NULL OR r.knowledge_write_unconfirmed
                      OR j.status IN ('queued','running')
                      OR r.closed_reason='outcome_unknown')
            ) OR EXISTS (
                SELECT 1 FROM runtime.jobs m
                WHERE m.tenant_id=:tenant_id AND m.workspace_id=:workspace_id
                  AND m.knowledge_document_id=:document
                  AND (m.knowledge_write_token IS NOT NULL OR m.knowledge_write_unconfirmed
                       OR m.status IN ('queued','leased'))
            )
        """),
                params,
            )
        ).scalar_one()
        if ambiguous:
            raise KnowledgeError("restore_not_ready", 409)
        indexed: list[PublicationSnapshot] = []
        sources: list[SourcePointer] = []
        params["after"] = None
        while True:
            versions = (
                (
                    await session.execute(
                        text("""
                SELECT id,status,receipt_phase,object_key,checksum_sha256,file_size_bytes,
                       intake_ref,intake_sha256,intake_size_bytes
                FROM knowledge.document_versions
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_id=:document
                  AND (receipt_phase='accepted' OR receipt_phase IS NULL)
                  AND (CAST(:after AS uuid) IS NULL OR id>:after)
                ORDER BY id LIMIT 20 FOR UPDATE
            """),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            for version in versions:
                if version["status"] in ("ready", "published", "superseded"):
                    if version["receipt_phase"] is None:
                        raise KnowledgeError("restore_not_ready", 409)
                    indexed.append(
                        await self._snapshot(session, role, actor, version["id"], restoring=True)
                    )
                elif version["receipt_phase"] == "accepted":
                    sources.extend(
                        (
                            SourcePointer(
                                version["object_key"],
                                str(version["checksum_sha256"]).strip(),
                                version["file_size_bytes"],
                            ),
                            SourcePointer(
                                version["intake_ref"],
                                version["intake_sha256"],
                                version["intake_size_bytes"],
                            ),
                        )
                    )
            if len(versions) < 20:
                break
            params["after"] = versions[-1]["id"]
        return RestoreSnapshot(
            document, expected, int(row["deletion_epoch"]), tuple(indexed), tuple(sources)
        )

    async def inspect_restore(self, actor: Actor, document: UUID, expected: int) -> RestoreSnapshot:
        async with self.repository.transaction(actor) as (session, role):
            return await self._restore_snapshot(session, role, actor, document, expected)

    async def restore(
        self,
        actor: Actor,
        snapshot: RestoreSnapshot,
        evidence: SessionEvidence,
        verified_at: float,
    ) -> Payload:
        async with self.repository.transaction(actor) as (session, role):
            current = await self._restore_snapshot(
                session, role, actor, snapshot.document_id, snapshot.revision
            )
            evidence.require_fresh()
            if actor.session != evidence.binding:
                raise KnowledgeError("forbidden", 403)
            if time.monotonic() - verified_at > 5:
                raise KnowledgeError("backend_unavailable", 503)
            if current != snapshot:
                raise KnowledgeError("stale_version", 409)
            params = {**actor.params(), "id": snapshot.document_id}
            restored = (
                (
                    await session.execute(
                        text("""
                UPDATE knowledge.documents SET deleted_at=NULL,revision=revision+1,
                  deletion_epoch=deletion_epoch+1,
                  publication_suspended=publication_suspended OR EXISTS (
                    SELECT 1 FROM knowledge.document_versions v
                    WHERE v.tenant_id=:tenant_id AND v.workspace_id=:workspace_id
                      AND v.document_id=:id AND v.status='published'
                  )
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id
                  AND clock_timestamp() < deleted_at + interval '720 hours'
                RETURNING *
            """),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if restored is None:
                raise KnowledgeError("restore_unavailable", 409)
            await self.repository.record_lifecycle(session, actor, restored, "restored")
            return self.repository.lifecycle_view(
                restored, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            )

    async def publish(
        self,
        snapshot: PublicationSnapshot,
        expected: int,
        evidence: SessionEvidence,
        annotations: KnowledgeCompactionAnnotations | None = None,
    ) -> Publication:
        actor = snapshot.actor
        repo = self.repository
        async with repo.transaction(actor) as (session, role):
            current = await self._snapshot(session, role, actor, snapshot.version_id)
            evidence.require_fresh()
            if actor.session != evidence.binding:
                raise KnowledgeError("forbidden", 403)
            if current.revision != expected:
                raise KnowledgeError("revision_stale", 412)
            if current != snapshot:
                raise KnowledgeError("stale_version", 409)
            if expected >= 9223372036854775807:
                raise KnowledgeError("version_not_ready", 409)
            p = {
                **actor.params(),
                "document": snapshot.document_id,
                "version": snapshot.version_id,
                "annotations": None,
            }
            if annotations is not None:
                if current.published_at is not None:
                    raise KnowledgeError("version_not_ready", 409)
                now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
                if annotations.valid_until <= now:
                    raise KnowledgeError("invalid_request", 422)
                chunks = {str(chunk["id"]): chunk for chunk in current.chunks}
                for annotation in annotations.chunks:
                    chunk = chunks.get(str(annotation.chunk_id))
                    if chunk is None:
                        raise KnowledgeError("invalid_request", 422)
                    content = str(chunk["content"])
                    if hashlib.sha256(
                        content.encode("utf8")
                    ).hexdigest() != annotation.content_sha256 or any(
                        span.end > len(content) for span in annotation.ranges
                    ):
                        raise KnowledgeError("invalid_request", 422)
                receipt = KnowledgeCompactionReceipt(
                    schema_version="1.0",
                    annotation_revision=1,
                    tenant_id=actor.tenant_id,
                    workspace_id=actor.workspace_id,
                    document_version_id=snapshot.version_id,
                    issuing_user_id=actor.user_id,
                    issued_at=now,
                    deletion_epoch=current.deletion_epoch,
                    annotations=annotations,
                )
                p["annotations"] = canonicalize_json(receipt.model_dump(mode="json")).decode()
            # All versions of this document are serialized by its row lock.
            await session.execute(
                text("""UPDATE knowledge.document_versions SET status='superseded'
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_id=:document
                AND status='published' AND id<>:version"""),
                p,
            )
            await session.execute(
                text("""UPDATE knowledge.document_versions SET status='published',
                compaction_annotations=COALESCE(CAST(:annotations AS jsonb),compaction_annotations),
                published_at=COALESCE(published_at,clock_timestamp()) WHERE tenant_id=:tenant_id
                AND workspace_id=:workspace_id AND id=:version"""),
                p,
            )
            await session.execute(
                text("""UPDATE knowledge.documents SET revision=revision+1,publication_suspended=false
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:document"""),
                p,
            )
            await repo.audit(session, actor, "knowledge.document.published", snapshot.version_id)
            await PostgresOutboxEventBus(repo.factory).publish_in_transaction(
                session,
                "knowledge.document.published",
                f"{actor.tenant_id}:{actor.workspace_id}",
                DocumentPublishedEvent(
                    tenant_id=actor.tenant_id,
                    workspace_id=actor.workspace_id,
                    document_id=snapshot.document_id,
                    document_version_id=snapshot.version_id,
                    revision=expected + 1,
                ).model_dump(mode="json"),
                aggregate_type="knowledge.document",
                aggregate_id=snapshot.document_id,
                event_type="knowledge.document.published.v1",
            )
            evidence.require_fresh()
        return Publication(
            document_id=snapshot.document_id,
            document_version_id=snapshot.version_id,
            revision=expected + 1,
        )
