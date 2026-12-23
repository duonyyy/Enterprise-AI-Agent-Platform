"""Authorize and admit immutable rebuild intents, then project their receipts."""

import hashlib
from collections.abc import Mapping
from datetime import timedelta
from uuid import UUID, uuid4

from control_api.modules.knowledge.dto.validation import canonical, validate
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError, Payload
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from control_api.modules.knowledge.repositories.repository import KnowledgeRepository, timestamp
from platform_common.knowledge_maintenance import rebuild_binding
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def maintenance_view(row: Mapping[str, object]) -> Payload:
    result: Payload = {
        "operation_id": str(row["id"]),
        "document_id": str(row["knowledge_document_id"]),
        "document_version_id": str(row["knowledge_version_id"]),
        "status": str(row["status"]),
        "attempt": int(str(row["attempt"])),
        "error_code": str(row["knowledge_error_code"]) if row["knowledge_error_code"] else None,
        "created_at": timestamp(row["created_at"]),
        "completed_at": timestamp(row["knowledge_completed_at"]),
    }
    validate("KnowledgeMaintenanceOperation", result)
    return result


class MaintenanceService:
    def __init__(self, repository: KnowledgeRepository) -> None:
        self.repository = repository

    def _matching_issuer(self, digest: str) -> ProcessingAdmission:
        for issuer in (
            self.repository.processing,
            self.repository.pdf_processing,
            self.repository.office_processing,
        ):
            if issuer and hashlib.sha256(issuer.profile_bytes).hexdigest() == digest:
                return issuer
        raise KnowledgeError("backend_unavailable", 503)

    async def rebuild(self, actor: Actor, version: UUID, expected: int, key: str) -> Payload:
        if actor.session is None:
            raise KnowledgeError("unauthenticated", 401)
        repo = self.repository
        params = {**actor.params(), "version": version, "key": key}
        request_hash = hashlib.sha256(
            canonical(
                {
                    "schema_version": "1.0",
                    "operation": "rebuild",
                    "version": str(version),
                    "revision": expected,
                }
            )
        ).hexdigest()
        async with repo.transaction(actor) as (session, role):
            version_scope = (
                (
                    await session.execute(
                        text("""
                SELECT document_id, processing_profile_sha256 FROM knowledge.document_versions
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version
            """),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if version_scope is None:
                raise KnowledgeError("not_found", 404)
            _, actions = await repo.locked_document(
                session, actor, role, version_scope["document_id"]
            )
            if not {"read", "manage"} <= actions:
                raise KnowledgeError("forbidden", 403)
            receipt = await self._replay(session, params, actor, request_hash)
            if receipt is not None:
                return receipt
            issuer = self._matching_issuer(version_scope["processing_profile_sha256"])
        parent = await issuer.sessions.verify(actor.session)
        async with repo.transaction(actor) as (session, role):
            doc, actions = await repo.locked_document(
                session, actor, role, version_scope["document_id"]
            )
            if not {"read", "manage"} <= actions:
                raise KnowledgeError("forbidden", 403)
            receipt = await self._replay(session, params, actor, request_hash)
            if receipt is not None:
                return receipt
            repo.cas(doc, expected)
            now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if doc["purge_claim_id"] is not None:
                raise KnowledgeError("purge_in_progress", 409)
            if doc["deleted_at"] is not None and now >= doc["deleted_at"] + timedelta(hours=720):
                raise KnowledgeError("restore_unavailable", 409)
            candidate = (
                (
                    await session.execute(
                        text("""
                SELECT status, intake_contract_version, index_artifact_ref, index_artifact_sha256,
                       processing_profile_sha256,knowledge_write_tracked
                FROM knowledge.document_versions
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version FOR UPDATE
            """),
                        params,
                    )
                )
                .mappings()
                .one()
            )
            if (
                candidate["intake_contract_version"] != "2.0"
                or candidate["status"] not in ("ready", "published", "superseded")
                or candidate["index_artifact_ref"] is None
            ):
                raise KnowledgeError("version_not_ready", 409)
            if candidate["processing_profile_sha256"] != version_scope["processing_profile_sha256"]:
                raise KnowledgeError("stale_version", 409)
            if not candidate["knowledge_write_tracked"]:
                raise KnowledgeError("backend_unavailable", 503)
            row = {
                **actor.params(),
                "id": uuid4(),
                "knowledge_document_id": doc["id"],
                "knowledge_version_id": version,
                "knowledge_expected_revision": expected,
                "knowledge_expected_epoch": doc["deletion_epoch"],
                "knowledge_requester_id": actor.user_id,
                "knowledge_key_id": issuer.key_id,
                "payload_ref": candidate["index_artifact_ref"],
                "knowledge_content_sha256": candidate["index_artifact_sha256"],
                "knowledge_request_sha256": request_hash,
                "key": key,
                "now": now,
            }
            grant = issuer.cipher.seal_rebuild(rebuild_binding(row), parent, now=now)
            inserted = (
                (
                    await session.execute(
                        text("""
                INSERT INTO runtime.jobs(tenant_id,workspace_id,id,job_type,payload_ref,created_at,max_attempts,
                    knowledge_operation_kind,knowledge_document_id,knowledge_version_id,
                    knowledge_expected_revision,knowledge_expected_epoch,knowledge_requester_id,
                    knowledge_key_id,knowledge_content_sha256,knowledge_request_key,knowledge_request_sha256,
                    knowledge_authority,knowledge_expires_at)
                VALUES(:tenant_id,:workspace_id,:id,'reconcile',:payload_ref,:now,3,'rebuild',
                    :knowledge_document_id,:knowledge_version_id,:knowledge_expected_revision,
                    :knowledge_expected_epoch,:knowledge_requester_id,:knowledge_key_id,
                    :knowledge_content_sha256,:key,:knowledge_request_sha256,:authority,:expires)
                ON CONFLICT DO NOTHING
                RETURNING *
            """),
                        {**row, "authority": grant.ciphertext, "expires": grant.expires_at},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if inserted is None:
                raise KnowledgeError("receipt_in_progress", 409)
            await repo.audit(session, actor, "knowledge.index.rebuild.requested", inserted["id"])
            parent.require_fresh()
            return maintenance_view(inserted)

    @staticmethod
    async def _replay(
        session: AsyncSession, params: dict[str, object], actor: Actor, digest: str
    ) -> Payload | None:
        row = (
            (
                await session.execute(
                    text("""
            SELECT * FROM runtime.jobs
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND knowledge_operation_kind='rebuild'
              AND knowledge_version_id=:version AND knowledge_request_key=:key
        """),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        if row["knowledge_requester_id"] != actor.user_id:
            raise KnowledgeError("not_found", 404)
        if row["knowledge_request_sha256"] != digest:
            raise KnowledgeError("idempotency_hash_conflict", 409)
        return maintenance_view(row)

    async def operation(self, actor: Actor, operation: UUID) -> Payload:
        repo = self.repository
        async with repo.transaction(actor) as (session, role):
            row = (
                (
                    await session.execute(
                        text("""
                SELECT * FROM runtime.jobs WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                  AND id=:id AND knowledge_operation_kind='rebuild'
            """),
                        {**actor.params(), "id": operation},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise KnowledgeError("not_found", 404)
            _, actions = await repo.locked_document(
                session, actor, role, row["knowledge_document_id"]
            )
            if not {"read", "manage"} <= actions:
                raise KnowledgeError("forbidden", 403)
            return maintenance_view(row)
