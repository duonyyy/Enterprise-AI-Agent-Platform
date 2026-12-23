"""Immutable attempt objects -> verified readback -> current fenced SQL pointer."""

from __future__ import annotations

import asyncio
from threading import Event
from typing import Protocol, cast
from uuid import UUID

from agent_contracts.knowledge_intake import (
    IntakeBinding,
    canonical_intake,
    validate_intake_binding,
)
from agent_contracts.knowledge_processing import parse_processing, validate_processing
from platform_common.execution import LeaseIdentity
from platform_common.object_store import S3SigV4ObjectStore
from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .chunking import GraphemeSegmenter, TokenCounter
from .office_execution import OfficePreparationPort
from .pdf_native import PdfExtractionPort
from .pdf_ocr import PdfOcrPreparationPort
from .pdf_sandbox import PDF_LIMITS
from .processing_artifacts import (
    ParseArtifacts,
    ProcessingIntegrityError,
    attempt_prefix,
    digest,
    pointer,
    validate_artifacts,
)
from .processing_repository import ProcessingRepository
from .text_core import PreparationCancelled
from .text_execution import TextPreparationPort


class ProcessingObjectPort(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...
    async def get(self, key: str, sha256: str, size: int) -> bytes: ...


class ProcessingCommitUnconfirmed(RuntimeError):
    """No success without an exact fresh authoritative result after lost ACK."""


class ProcessingObjects:
    def __init__(self, store: S3SigV4ObjectStore) -> None:
        self.store = store

    async def put(self, key: str, data: bytes) -> None:
        if not data or len(data) > 33554432:
            raise ProcessingIntegrityError("processing_artifact_limit")
        await self.store.put_immutable_object(
            bucket=self.store.default_bucket,
            key=key,
            data=data,
            content_type="application/json",
            expected_sha256=digest(data),
        )

    async def get(self, key: str, sha256: str, size: int) -> bytes:
        if not 1 <= size <= 33554432:
            raise ProcessingIntegrityError("processing_artifact_limit")
        return await self.store.get_verified_object(
            bucket=self.store.default_bucket,
            key=key,
            expected_sha256=sha256,
            expected_size_bytes=size,
            max_bytes=size,
        )


class ProcessingStorage:
    def __init__(
        self,
        repository: ProcessingRepository,
        objects: ProcessingObjectPort,
        counter: TokenCounter,
        graphemes: GraphemeSegmenter,
        pdf: PdfExtractionPort | None = None,
        text_preparation: TextPreparationPort | None = None,
        office_preparation: OfficePreparationPort | None = None,
        pdf_ocr_preparation: PdfOcrPreparationPort | None = None,
    ) -> None:
        self.repository, self.objects = repository, objects
        self.counter, self.graphemes = counter, graphemes
        self.pdf = pdf
        self.text_preparation = text_preparation
        self.office_preparation = office_preparation
        self.pdf_ocr_preparation = pdf_ocr_preparation
        self._validation_slot = asyncio.Semaphore(1)

    async def read_original(self, lease: LeaseIdentity) -> bytes:
        snapshot = await self.repository.barrier(lease)
        r = snapshot.row
        payload = await self.objects.get(
            str(r["payload_ref"]),
            str(r["ingest_payload_sha256"]),
            int(r["ingest_payload_size_bytes"]),
        )
        intake = await self.objects.get(
            str(r["intake_ref"]), str(r["intake_sha256"]), int(r["intake_size_bytes"])
        )
        validate_intake_binding(
            parse_processing("IngestionPayloadV2", payload, limit_bytes=33554432),
            parse_processing("IntakeArtifactV2", intake, limit_bytes=33554432),
            IntakeBinding(
                UUID(str(r["tenant_id"])),
                UUID(str(r["workspace_id"])),
                UUID(str(r["base_id"])),
                UUID(str(r["document_id"])),
                UUID(str(r["document_version_id"])),
                UUID(str(r["intake_runtime_job_id"])),
                UUID(str(r["initial_ingestion_job_id"])),
                UUID(str(r["uploader_id"])),
                str(r["checksum_sha256"]).strip(),
                str(r["profile_sha256"]),
                str(r["intake_sha256"]),
                int(r["intake_size_bytes"]),
            ),
        )
        if r["object_key"] != snapshot.prefix + "/original/" + str(r["checksum_sha256"]).strip():
            raise ProcessingIntegrityError("original_key_invalid")
        await self.repository.barrier(lease)  # immediately before original read
        original = await self.objects.get(
            str(r["object_key"]), str(r["checksum_sha256"]).strip(), int(r["file_size_bytes"])
        )
        await self.repository.barrier(lease)  # observed revoke after read prevents further use
        return original

    async def activate(
        self, lease: LeaseIdentity, normalized: bytes, manifest: bytes, native: bytes | None = None
    ) -> None:
        before = await self.repository.barrier(lease)
        original = await self.read_original(lease)
        observed = None
        prepared_text = None
        office = None
        pdf_ocr = None
        if before.row["admission_plan"]["extension"] in (".docx", ".pptx"):
            if self.office_preparation is None or native is None:
                raise ProcessingIntegrityError("office_backend_unavailable")
            extension = before.row["admission_plan"]["extension"]
            replay_office = await self.office_preparation.prepare(
                original, "docx" if extension == ".docx" else "pptx"
            )
            office = replay_office.native
            await self.repository.barrier(lease)
        elif before.row["admission_plan"]["extension"] == ".pdf":
            if native is None:
                raise ProcessingIntegrityError("pdf_backend_unavailable")
            # Replay actual original in the pinned sandbox. Schema-valid caller
            # observations cannot vouch for missing pages or invented geometry.
            if before.row["processing_profile"]["ocr"] is not None:
                if self.pdf_ocr_preparation is None:
                    raise ProcessingIntegrityError("ocr_backend_unavailable")
                pdf_ocr = await self.pdf_ocr_preparation.prepare(original)
            else:
                if self.pdf is None:
                    raise ProcessingIntegrityError("pdf_backend_unavailable")
                observed = await self.pdf.extract(original, PDF_LIMITS)
            await self.repository.barrier(lease)
        elif self.text_preparation is not None:
            extension = before.row["admission_plan"]["extension"]
            if extension not in (".txt", ".md"):
                raise ProcessingIntegrityError("processing_format_mismatch")
            replay = await self.text_preparation.prepare(
                original, "md" if extension == ".md" else "txt"
            )
            prepared_text = replay.document
            await self.repository.barrier(lease)
        # Bounded CPU validation is off the event loop. Cancellation drains the
        # owned validation task before releasing its concurrency slot.
        async with self._validation_slot:
            cancel_cpu = Event()

            def checkpoint() -> None:
                if cancel_cpu.is_set():
                    raise PreparationCancelled("artifact_validation_cancelled")

            task = asyncio.create_task(
                asyncio.to_thread(
                    validate_artifacts,
                    before,
                    lease,
                    normalized,
                    manifest,
                    self.counter,
                    self.graphemes,
                    original,
                    observed,
                    native,
                    checkpoint=checkpoint,
                    prepared_text=prepared_text,
                    office=office,
                    pdf_ocr=pdf_ocr,
                )
            )
            cancelled = False
            while True:
                try:
                    checked = await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    # Repeated cancellation must not cancel the future while
                    # its native thread is still running or release the slot.
                    cancelled = True
                    cancel_cpu.set()
                    if task.cancelled():
                        raise
                except PreparationCancelled:
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
            if cancelled:
                raise asyncio.CancelledError
        prefix = attempt_prefix(before, lease)
        normalized_ref, manifest_ref = pointer(prefix, normalized), pointer(prefix, manifest)
        objects = [(normalized_ref, normalized), (manifest_ref, manifest)]
        if checked.native is not None:
            objects.insert(0, (pointer(prefix, checked.native), checked.native))
        for ref, data in objects:
            await self.repository.barrier(lease)
            async with self.repository.remote_write(lease, ref.key, ref.sha256, ref.size_bytes):
                await self.objects.put(ref.key, data)
            readback = await self.objects.get(ref.key, ref.sha256, ref.size_bytes)
            if readback != data:
                raise ProcessingIntegrityError("processing_readback_mismatch")
            await self.repository.barrier(lease)
        try:
            await self._activate_sql(
                lease, checked, normalized_ref.payload(), manifest_ref.payload()
            )
        except SQLAlchemyError:
            # A failed commit ACK is ambiguous. Re-read the full exact set using
            # a fresh transaction; a failed write is never promoted by count.
            try:
                confirmed = await self.confirm_activation(lease, checked)
            except SQLAlchemyError:
                raise ProcessingCommitUnconfirmed("parse_commit_unconfirmed") from None
            if not confirmed:
                raise ProcessingCommitUnconfirmed("parse_commit_unconfirmed") from None

    async def confirm_activation(self, lease: LeaseIdentity, expected: ParseArtifacts) -> bool:
        before, parent = await self.repository.authorize(UUID(lease.job_id))
        prefix = attempt_prefix(before, lease)
        normalized, manifest = (
            pointer(prefix, expected.normalized),
            pointer(prefix, expected.manifest),
        )
        if (
            await self.objects.get(normalized.key, normalized.sha256, normalized.size_bytes)
            != expected.normalized
            or await self.objects.get(manifest.key, manifest.sha256, manifest.size_bytes)
            != expected.manifest
        ):
            raise ProcessingIntegrityError("processing_readback_mismatch")
        if expected.native is not None:
            ref = pointer(prefix, expected.native)
            if await self.objects.get(ref.key, ref.sha256, ref.size_bytes) != expected.native:
                raise ProcessingIntegrityError("processing_readback_mismatch")
        # The object reads may have outlived evidence: refresh OUTSIDE locks.
        before, parent = await self.repository.authorize(UUID(lease.job_id))
        async with self.repository.transaction() as s:
            r = (await self.repository._lock_domain(s, before, parent)).row
            if (
                r["parse_manifest_ref"] != manifest.key
                or r["parse_manifest_sha256"] != manifest.sha256
                or r["parse_manifest_size_bytes"] != manifest.size_bytes
                or r["normalized_size_bytes"] != normalized.size_bytes
                or r["normalized_text_sha256"]
                != parse_processing(
                    "NormalizedArtifact", expected.normalized, limit_bytes=33554432
                )["text_sha256"]
                or r["parse_activated_at"] is None
                or r["normalized_ref"] != normalized.key
                or r["normalized_artifact_sha256"] != normalized.sha256
                or r["status"] != "queued"
                or r["attempt"] != lease.attempt
                or r["lease_token"] is not None
                or r["ingestion_status"] != "running"
            ):
                return False
            saved = (
                (
                    await s.execute(
                        text(
                            "SELECT id,ordinal,content,token_count,metadata FROM knowledge.chunks WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_version_id=:id ORDER BY ordinal"
                        ),
                        {
                            **self.repository.params(UUID(lease.job_id)),
                            "id": r["document_version_id"],
                        },
                    )
                )
                .mappings()
                .all()
            )
            actual = [
                (
                    str(c["id"]),
                    c["ordinal"],
                    c["content"],
                    c["token_count"],
                    canonical_intake(c["metadata"]),
                )
                for c in saved
            ]
            wanted = [
                (str(c.id), c.ordinal, c.content, c.token_count, canonical_intake(c.metadata))
                for c in expected.chunks
            ]
            parent.require_fresh()
            return actual == wanted

    async def _activate_sql(
        self,
        lease: LeaseIdentity,
        checked: ParseArtifacts,
        normalized_ref: dict[str, JsonValue],
        manifest_ref: dict[str, JsonValue],
    ) -> None:
        before, parent = await self.repository.authorize(UUID(lease.job_id))
        async with self.repository.transaction() as s:
            r = (await self.repository._lock_domain(s, before, parent)).row
            await self.repository._fence(s, lease)
            if r["parse_manifest_ref"] is not None:
                raise ProcessingIntegrityError("parse_already_activated")
            p = {
                **self.repository.params(UUID(lease.job_id)),
                "version_id": r["document_version_id"],
            }
            # Existing members with no activated manifest are an integrity error,
            # never silently accepted via ON CONFLICT or compared by count alone.
            existing = (
                await s.execute(
                    text(
                        "SELECT id FROM knowledge.chunks WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_version_id=:version_id LIMIT 1"
                    ),
                    p,
                )
            ).first()
            if existing is not None:
                raise ProcessingIntegrityError("unexpected_parse_members")
            await s.execute(
                text("""INSERT INTO knowledge.chunks(tenant_id,workspace_id,id,document_version_id,ordinal,content,metadata,token_count)
              VALUES(:tenant_id,:workspace_id,:id,:version_id,:ordinal,:content,CAST(:metadata AS jsonb),:tokens)"""),
                [
                    {
                        **p,
                        "id": c.id,
                        "ordinal": c.ordinal,
                        "content": c.content,
                        "metadata": canonical_intake(c.metadata).decode(),
                        "tokens": c.token_count,
                    }
                    for c in checked.chunks
                ],
            )
            await self.repository._fence(s, lease)
            parent.require_fresh()
            # Re-evaluate grant expiry using the DB clock after chunk writes.
            now = (await s.execute(text("SELECT clock_timestamp()"))).scalar_one()
            self.repository.cipher.open(before.envelope, before.aad(), now=now)
            normalized = parse_processing(
                "NormalizedArtifact", checked.normalized, limit_bytes=33554432
            )
            await s.execute(
                text("""UPDATE knowledge.document_versions SET
              normalized_ref=:normalized_ref,normalized_artifact_sha256=:normalized_hash,normalized_size_bytes=:normalized_size,
              normalized_text_sha256=:text_hash,parse_manifest_ref=:manifest_ref,parse_manifest_sha256=:manifest_hash,
              parse_manifest_size_bytes=:manifest_size,parse_activated_at=clock_timestamp()
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version_id"""),
                {
                    **p,
                    "normalized_ref": normalized_ref["key"],
                    "normalized_hash": normalized_ref["sha256"],
                    "normalized_size": normalized_ref["size_bytes"],
                    "text_hash": normalized["text_sha256"],
                    "manifest_ref": manifest_ref["key"],
                    "manifest_hash": manifest_ref["sha256"],
                    "manifest_size": manifest_ref["size_bytes"],
                },
            )
            await s.execute(
                text("""UPDATE runtime.jobs SET status='queued',leased_by=NULL,leased_until=NULL,lease_token=NULL
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"""),
                p,
            )
            parent.require_fresh()
            # ingestion stays running/version ingesting. No D index or success.

    async def fail(
        self,
        lease: LeaseIdentity,
        code: str,
        *,
        native: bytes | None = None,
        unit_ids: tuple[str, ...] = (),
        missing_unit_count: int = 0,
    ) -> None:
        snapshot = await self.repository.inspect(UUID(lease.job_id))
        r = snapshot.row
        value: dict[str, JsonValue] = {
            k: str(r[k])
            for k in (
                "tenant_id",
                "workspace_id",
                "base_id",
                "document_id",
                "document_version_id",
                "ingestion_job_id",
                "runtime_job_id",
            )
        }
        value.update(
            schema_version="1.0",
            stage="parse_chunk",
            error_code=code,
            attempt=lease.attempt,
            unit_ids=list(unit_ids),
            missing_unit_count=missing_unit_count,
        )
        if native is not None:
            is_office = r["admission_plan"]["extension"] in (".docx", ".pptx")
            is_ocr = (
                r["admission_plan"]["extension"] == ".pdf"
                and r["processing_profile"]["ocr"] is not None
            )
            parsed = parse_processing(
                "OfficeNativeArtifact"
                if is_office
                else "PdfOcrNativeArtifact"
                if is_ocr
                else "PdfNativeArtifact",
                native,
                limit_bytes=33554432,
            )
            expected = {
                k: str(r[k])
                for k in (
                    "tenant_id",
                    "workspace_id",
                    "base_id",
                    "document_id",
                    "document_version_id",
                )
            }
            if (
                any(parsed[k] != v for k, v in expected.items())
                or parsed["original_sha256"] != str(r["checksum_sha256"]).strip()
                or parsed["processing_profile_sha256"] != r["processing_profile_sha256"]
                or parsed["format"] != str(r["admission_plan"]["extension"]).removeprefix(".")
            ):
                raise ProcessingIntegrityError(
                    "office_error_binding" if is_office else "pdf_error_binding"
                )
            if is_office:
                coverage = cast(dict[str, JsonValue], parsed["coverage"])
                if (
                    coverage["complete"] is not False
                    or coverage["missing_units"] != list(unit_ids)
                    or missing_unit_count != len(unit_ids)
                ):
                    raise ProcessingIntegrityError("office_error_coverage_binding")
            if is_ocr and (
                parsed["complete"] is not False
                or parsed["pieces"]
                or parsed["text_sha256"] is not None
            ):
                raise ProcessingIntegrityError("ocr_error_coverage_binding")
            # This includes document evidence and therefore needs positive
            # current authority, unlike the content-free denial diagnostic.
            await self.repository.barrier(lease)
            native_ref = pointer(attempt_prefix(snapshot, lease), native)
            async with self.repository.remote_write(
                lease, native_ref.key, native_ref.sha256, native_ref.size_bytes, diagnostics=True
            ):
                await self.objects.put(native_ref.key, native)
            if (
                await self.objects.get(native_ref.key, native_ref.sha256, native_ref.size_bytes)
                != native
            ):
                raise ProcessingIntegrityError("processing_error_readback")
            await self.repository.barrier(lease)
            value[
                "office_native" if is_office else "pdf_ocr_native" if is_ocr else "pdf_native"
            ] = native_ref.payload()
        validate_processing("ProcessingError", value)
        raw = canonical_intake(value)
        ref = pointer(attempt_prefix(snapshot, lease), raw)
        # Safe denial diagnostics contain no source/session data. Lease, not a
        # positive content grant, permits recording the observed denial.
        async with self.repository.transaction() as s:
            await self.repository._fence(s, lease)
        async with self.repository.remote_write(
            lease, ref.key, ref.sha256, ref.size_bytes, diagnostics=True
        ):
            await self.objects.put(ref.key, raw)
        if await self.objects.get(ref.key, ref.sha256, ref.size_bytes) != raw:
            raise ProcessingIntegrityError("processing_error_readback")
        await self.repository.fail(
            lease, code=code, error_ref=ref.key, error_hash=ref.sha256, error_size=ref.size_bytes
        )
