"""Immutable objects outside locks, then fenced SQL acceptance; never processing success."""

import hashlib
from uuid import UUID

from agent_contracts.knowledge_processing import validate_processing
from control_api.modules.knowledge.dto.validation import (
    canonical,
    inspect_bytes,
    metadata_plan,
    validate,
)
from control_api.modules.knowledge.models.contracts import (
    AcceptanceUnconfirmedError,
    Actor,
    KnowledgeError,
    KnowledgeRepositoryPort,
    ObjectPort,
    Payload,
    Reservation,
    SessionCheck,
)
from platform_common.object_contracts import (
    RunDataConflictError,
    RunDataIntegrityError,
    RunDataNotFoundError,
    RunDataStorageUnavailableError,
    RunDataValidationError,
)


class IntakeService:
    def __init__(self, repository: KnowledgeRepositoryPort, objects: ObjectPort) -> None:
        self.repository = repository
        self.objects = objects

    async def _put(
        self, actor: Actor, reservation: Reservation, key: str, value: bytes, mime: str
    ) -> None:
        async with self.repository.upload_write(
            actor,
            reservation,
            key,
            hashlib.sha256(value).hexdigest(),
            len(value),
        ):
            await self.objects.put(key, value, mime)

    async def upload(
        self,
        actor: Actor,
        base_id: UUID,
        document_id: UUID | None,
        key: str,
        metadata: Payload,
        data: bytes,
        session_check: SessionCheck,
    ) -> Payload:
        plan = metadata_plan(metadata)
        identity: Payload = {
            "contract_version": "1.0",
            "action": "upload_version" if document_id else "upload_document",
            "base_id": str(base_id),
            "document_id": str(document_id) if document_id else None,
            "title": metadata["title"],
            "filename": metadata["filename"],
            "source_uri": metadata.get("source_uri"),
            "extension": plan["extension"],
            "declared_mime": metadata["declared_mime"],
            "size_bytes": metadata["size_bytes"],
            "checksum_sha256": metadata["checksum_sha256"],
        }
        request_hash = hashlib.sha256(canonical(identity)).hexdigest()
        r = await self.repository.reserve(
            actor,
            base_id,
            document_id,
            key,
            request_hash,
            metadata,
            plan,
            hashlib.sha256(canonical(plan)).hexdigest(),
        )
        try:
            mime = inspect_bytes(data, metadata)
        except KnowledgeError as exc:
            if r.acquired:
                await self.repository.mark_problem(actor, r, exc.code, False)
            raise
        if not r.acquired:
            return r.receipt
        try:
            if r.reconcile:
                try:
                    original = await self.objects.get(
                        r.original_key, str(metadata["checksum_sha256"]), len(data)
                    )
                    inspect_bytes(original, metadata)
                except RunDataNotFoundError:
                    # Exact key absence, same immutable identity. Late original PUT is harmless.
                    await self._put(actor, r, r.original_key, data, mime)
            else:
                await self._put(actor, r, r.original_key, data, mime)
            intake = canonical(r.snapshot)
            intake_hash = hashlib.sha256(intake).hexdigest()
            prefix = r.original_key.split("/original/", 1)[0]
            intake_key = prefix + "/intake/" + intake_hash + ".json"
            await self._put(actor, r, intake_key, intake, "application/json")
            payload: Payload = {
                k: r.snapshot[k]
                for k in (
                    "schema_version",
                    "tenant_id",
                    "workspace_id",
                    "base_id",
                    "document_id",
                    "document_version_id",
                    "runtime_job_id",
                    "ingestion_job_id",
                    "uploader_id",
                    "profile_sha256",
                    "authority_ref",
                )
            }
            payload.update(
                intake={"key": intake_key, "sha256": intake_hash, "size_bytes": len(intake)},
                original_sha256=metadata["checksum_sha256"],
            )
            if payload["schema_version"] == "2.0":
                validate_processing("IngestionPayloadV2", payload)
            else:
                validate("IngestionPayload", payload)
            payload_bytes = canonical(payload)
            payload_hash = hashlib.sha256(payload_bytes).hexdigest()
            payload_key = prefix + "/job/" + payload_hash + ".json"
            await self._put(actor, r, payload_key, payload_bytes, "application/json")
            if payload["schema_version"] == "2.0":
                # Confirm the full v2 set before issuing authority. Keep the
                # existing flag-off/v1 I/O path unchanged.
                await self.objects.get(r.original_key, str(metadata["checksum_sha256"]), len(data))
                await self.objects.get(intake_key, intake_hash, len(intake))
                await self.objects.get(payload_key, payload_hash, len(payload_bytes))
        except (RunDataStorageUnavailableError, RunDataNotFoundError) as exc:
            await self.repository.mark_problem(actor, r, "backend_unavailable", True)
            raise KnowledgeError("backend_unavailable", 503) from exc
        except (RunDataConflictError, RunDataIntegrityError, RunDataValidationError) as exc:
            await self.repository.mark_problem(actor, r, "corrupt_document", False)
            raise KnowledgeError("corrupt_document", 422) from exc
        # Recheck active parent session after network; DB current membership/grants locked in finalize.
        await session_check()
        try:
            return await self.repository.finalize(
                actor, r, mime, intake_key, intake_hash, len(intake), payload_key
            )
        except AcceptanceUnconfirmedError:
            # Only acceptance has an ambiguous commit. A reserve/object failure cannot
            # be converted into success by looking up an unrelated operational receipt.
            await session_check()
            return await self.repository.recover_acceptance(actor, r, key, request_hash)
