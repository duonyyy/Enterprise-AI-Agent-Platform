"""A single, session-bound successor for an accepted v2 ingest."""

import hashlib
from dataclasses import dataclass
from uuid import UUID, uuid5

from control_api.modules.knowledge.dto.validation import canonical, validate
from control_api.modules.knowledge.models.contracts import (
    Actor,
    KnowledgeError,
    ObjectPort,
    Payload,
)
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from control_api.modules.knowledge.models.publication import SourcePointer
from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.object_contracts import RunDataNotFoundError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class RetryInput:
    document: UUID
    base: UUID
    version: UUID
    initial: UUID
    epoch: int
    profile: str
    plan_digest: str
    extension: str
    original: SourcePointer
    intake: SourcePointer
    payload: SourcePointer


class RetryService:
    def __init__(self, repository: KnowledgeRepository, objects: ObjectPort) -> None:
        self.repo = repository
        self.objects = objects

    async def _inspect(
        self,
        session: AsyncSession,
        role: str,
        actor: Actor,
        version: UUID,
        key: str,
        request_hash: str,
        expected: int,
        reason: str,
    ) -> RetryInput | UUID:
        params = {**actor.params(), "version": version, "key": key}
        document = (
            await session.execute(
                text("""
            SELECT document_id FROM knowledge.document_versions
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version
        """),
                params,
            )
        ).scalar_one_or_none()
        if document is None:
            raise KnowledgeError("not_found", 404)
        doc, actions = await self.repo.locked_document(session, actor, role, document)
        row = (
            (
                await session.execute(
                    text("""
            SELECT * FROM knowledge.document_versions
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .one()
        )
        if doc["deleted_at"] is not None:
            raise KnowledgeError("not_found", 404)
        if "write" not in actions or (
            row["uploader_id"] != actor.user_id and "manage" not in actions
        ):
            raise KnowledgeError("forbidden", 403)
        successor = (
            (
                await session.execute(
                    text("""
            SELECT id,retry_actor_id,retry_key,retry_request_sha256 FROM knowledge.ingestion_jobs
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_version_id=:version
              AND predecessor_job_id IS NOT NULL FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        if successor is not None:
            if successor["retry_key"] != key:
                raise KnowledgeError("unsafe_retry", 409)
            if successor["retry_actor_id"] != actor.user_id:
                raise KnowledgeError("not_found", 404)
            if successor["retry_request_sha256"] != request_hash:
                raise KnowledgeError("idempotency_hash_conflict", 409)
            return successor["id"]
        self.repo.cas(doc, expected)
        if (
            row["intake_contract_version"] != "2.0"
            or row["receipt_phase"] != "accepted"
            or row["status"] != "failed"
            or row["knowledge_write_token"] is not None
            or row["knowledge_write_unconfirmed"]
        ):
            raise KnowledgeError("unsafe_retry", 409)
        params["initial"] = row["initial_ingestion_job_id"]
        intake_job = (
            (
                await session.execute(
                    text("""
            SELECT status,error_code,runtime_job_id FROM knowledge.ingestion_jobs
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:initial FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .one()
        )
        if intake_job["status"] != "failed":
            raise KnowledgeError("unsafe_retry", 409)
        params["runtime"] = intake_job["runtime_job_id"]
        old = (
            (
                await session.execute(
                    text("""
            SELECT status,closed_reason,payload_ref,ingest_payload_sha256,ingest_payload_size_bytes,
                   ingest_authority_expires_at
            FROM runtime.jobs WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:runtime FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .one()
        )
        allowed = {
            "retry_failed": {"backend_unavailable", "dependency_unavailable"},
            "reauthorize_expired": {"authority_expired"},
        }[reason]
        if (
            old["status"] != "dead"
            or old["closed_reason"] == "outcome_unknown"
            or intake_job["error_code"] not in allowed
        ):
            raise KnowledgeError("unsafe_retry", 409)
        # A different job ID must not reset accounting of a dispatched batch.
        # A reservation of uncertain settlement also blocks retry.
        dispatched = (
            await session.execute(
                text("""
            SELECT EXISTS (
                SELECT 1 FROM ops.model_reservations r
                JOIN knowledge.ingestion_jobs i
                  ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(r.tenant_id,r.workspace_id,r.job_id)
                LEFT JOIN ops.model_attempts a
                  ON (a.tenant_id,a.workspace_id,a.reservation_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:tenant_id AND r.workspace_id=:workspace_id
                  AND i.document_version_id=:version
                  AND (r.status IN ('dispatched','settled','unknown') OR a.dispatched_at IS NOT NULL)
            ) OR EXISTS (
                SELECT 1 FROM runtime.jobs r JOIN knowledge.ingestion_jobs i
                  ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:tenant_id AND r.workspace_id=:workspace_id
                  AND i.document_version_id=:version
                  AND (r.knowledge_write_token IS NOT NULL OR r.knowledge_write_unconfirmed)
            ) OR EXISTS (
                SELECT 1 FROM knowledge.ingestion_jobs i
                WHERE i.tenant_id=:tenant_id AND i.workspace_id=:workspace_id
                AND i.document_version_id=:version AND i.status IN ('queued','running')
            )
        """),
                params,
            )
        ).scalar_one()
        if dispatched:
            raise KnowledgeError("unsafe_retry", 409)
        return RetryInput(
            doc["id"],
            doc["base_id"],
            version,
            row["initial_ingestion_job_id"],
            doc["deletion_epoch"],
            row["processing_profile_sha256"],
            row["profile_sha256"],
            row["admission_plan"]["extension"],
            SourcePointer(
                row["object_key"], str(row["checksum_sha256"]).strip(), row["file_size_bytes"]
            ),
            SourcePointer(row["intake_ref"], row["intake_sha256"], row["intake_size_bytes"]),
            SourcePointer(
                old["payload_ref"], old["ingest_payload_sha256"], old["ingest_payload_size_bytes"]
            ),
        )

    def _admission(self, snapshot: RetryInput) -> ProcessingAdmission:
        for admission in (
            self.repo.processing,
            self.repo.office_processing,
            self.repo.pdf_processing,
        ):
            if (
                admission
                and snapshot.extension in admission.extensions
                and (hashlib.sha256(admission.profile_bytes).hexdigest() == snapshot.profile)
            ):
                return admission
        raise KnowledgeError("backend_unavailable", 503)

    async def retry(
        self, actor: Actor, version: UUID, expected: int, key: str, reason: str
    ) -> Payload:
        if actor.session is None:
            raise KnowledgeError("unauthenticated", 401)
        request_hash = hashlib.sha256(
            canonical(
                {
                    "schema_version": "1.0",
                    "action": "retry_ingest",
                    "version_id": str(version),
                    "expected_revision": expected,
                    "reason": reason,
                }
            )
        ).hexdigest()
        async with self.repo.transaction(actor) as (session, role):
            snapshot = await self._inspect(
                session, role, actor, version, key, request_hash, expected, reason
            )
        if isinstance(snapshot, UUID):
            return await self.repo.job(actor, snapshot)

        admission = self._admission(snapshot)
        try:
            for source in (snapshot.original, snapshot.intake, snapshot.payload):
                await self.objects.get(source.key, source.sha256, source.size_bytes)
        except RunDataNotFoundError as error:
            raise KnowledgeError("unsafe_retry", 409) from error
        parent = await admission.sessions.verify(actor.session)
        ingestion_id = uuid5(version, "retry-ingestion")
        runtime_id = uuid5(version, "retry-runtime")
        aad: Payload = {
            "purpose": "knowledge_parse_chunk",
            "revision": "1.0",
            "key_id": admission.key_id,
            "tenant_id": str(actor.tenant_id),
            "workspace_id": str(actor.workspace_id),
            "base_id": str(snapshot.base),
            "document_id": str(snapshot.document),
            "document_version_id": str(version),
            "runtime_job_id": str(runtime_id),
            "ingestion_job_id": str(ingestion_id),
            "user_id": str(actor.user_id),
            "deletion_epoch": snapshot.epoch,
            "original_sha256": snapshot.original.sha256,
            "intake_sha256": snapshot.intake.sha256,
            "payload_sha256": snapshot.payload.sha256,
            "admission_plan_sha256": snapshot.plan_digest,
            "processing_profile_sha256": snapshot.profile,
        }
        async with self.repo.transaction(actor) as (session, role):
            current = await self._inspect(
                session, role, actor, version, key, request_hash, expected, reason
            )
            if isinstance(current, UUID):
                ingestion_id = current
            else:
                if current != snapshot:
                    raise KnowledgeError("stale_version", 409)
                now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
                envelope = admission.cipher.issue(aad, parent, now=now)
                params = {
                    **actor.params(),
                    "version": version,
                    "document": snapshot.document,
                    "ingestion": ingestion_id,
                    "runtime": runtime_id,
                    "initial": snapshot.initial,
                    "key": key,
                    "hash": request_hash,
                    "expected": expected,
                    "payload": snapshot.payload.key,
                    "payload_hash": snapshot.payload.sha256,
                    "payload_size": snapshot.payload.size_bytes,
                    "ciphertext": envelope.ciphertext,
                    "key_id": envelope.key_id,
                    "issued": envelope.issued_at,
                    "expiry": envelope.expires_at,
                }
                await session.execute(
                    text("""
                    INSERT INTO runtime.jobs(tenant_id,workspace_id,id,job_type,payload_ref,max_attempts,
                      ingest_authority_ciphertext,ingest_authority_key_id,ingest_authority_issued_at,
                      ingest_authority_expires_at,ingest_payload_sha256,ingest_payload_size_bytes)
                    VALUES(:tenant_id,:workspace_id,:runtime,'ingest',:payload,3,:ciphertext,:key_id,:issued,
                      :expiry,:payload_hash,:payload_size)
                """),
                    params,
                )
                await session.execute(
                    text("""
                    INSERT INTO knowledge.ingestion_jobs(tenant_id,workspace_id,id,document_version_id,
                        runtime_job_id,predecessor_job_id,retry_actor_id,retry_key,retry_request_sha256,
                        retry_expected_revision)
                    VALUES(:tenant_id,:workspace_id,:ingestion,:version,:runtime,:initial,:user_id,:key,:hash,:expected)
                """),
                    params,
                )
                await session.execute(
                    text("""
                    UPDATE knowledge.document_versions SET status='draft',active_ingestion_job_id=:ingestion
                    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version
                """),
                    params,
                )
                await session.execute(
                    text("""
                    UPDATE knowledge.documents SET revision=revision+1
                    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:document
                """),
                    params,
                )
                await self.repo.audit(session, actor, "knowledge.ingest.retried", version)
                event: Payload = {
                    "schema_version": "1.0",
                    "tenant_id": str(actor.tenant_id),
                    "workspace_id": str(actor.workspace_id),
                    "document_version_id": str(version),
                    "ingestion_job_id": str(ingestion_id),
                    "revision": expected + 1,
                }
                validate("KnowledgeRetryEvent", event)
                await PostgresOutboxEventBus(self.repo.factory).publish_in_transaction(
                    session,
                    "knowledge.ingest.retried",
                    f"{actor.tenant_id}:{actor.workspace_id}",
                    event,
                    aggregate_type="knowledge.document",
                    aggregate_id=snapshot.document,
                    event_type="knowledge.ingest.retried.v1",
                )
                parent.require_fresh()
        return await self.repo.job(actor, ingestion_id)
