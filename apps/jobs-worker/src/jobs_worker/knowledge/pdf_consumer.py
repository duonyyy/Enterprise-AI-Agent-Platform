"""PDF preparation under the shared processing-owner supervision."""

from __future__ import annotations

from threading import Event

from platform_common.execution import LeaseIdentity

from .chunking import ChunkOptions, plan_chunks
from .pdf_artifacts import native_artifact
from .pdf_sandbox import PDF_CONFIG_SHA256, PDF_LIMITS, PdfSandbox
from .processing_artifacts import build_artifacts
from .processing_consumer import ProcessingConsumer, drained_cpu
from .processing_profile import profile_matches_runtime
from .processing_repository import ProcessingRepository
from .processing_storage import ProcessingStorage
from .text_core import PreparationCancelled


class PdfProcessingConsumer(ProcessingConsumer[PdfSandbox]):
    def __init__(
        self,
        repository: ProcessingRepository,
        storage: ProcessingStorage,
        sandbox: PdfSandbox,
        *,
        profile_bytes: bytes,
        heartbeat_seconds: float = 5,
    ) -> None:
        if not 0 < heartbeat_seconds <= min(5, repository.lease_seconds / 3):
            raise ValueError("pdf_heartbeat_invalid")
        if storage.repository is not repository or storage.pdf is not sandbox:
            raise ValueError("pdf_processing_owner_mismatch")
        if not sandbox.has_durable_cleanup:
            raise ValueError("pdf_cleanup_journal_required")
        if not profile_matches_runtime(
            profile_bytes,
            profile_sha256=repository.profile_sha256,
            image_id=sandbox.image_id,
            parser_id="docling-pdfium-text",
            parser_version="2.155.0",
            config_sha256=PDF_CONFIG_SHA256,
        ):
            raise ValueError("pdf_profile_runtime_mismatch")
        super().__init__(
            repository, storage, sandbox, extensions=(".pdf",), heartbeat_seconds=heartbeat_seconds
        )
        self.sandbox = sandbox

    async def _prepare(self, lease: LeaseIdentity) -> None:
        original = await self.storage.read_original(lease)
        observed = await self.sandbox.extract(original, PDF_LIMITS)
        snapshot = await self.repository.barrier(lease)
        scope = {
            k: str(snapshot.row[k])
            for k in (
                "tenant_id",
                "workspace_id",
                "base_id",
                "document_id",
                "document_version_id",
            )
        }
        if observed.assessment.route != "text_covered" or observed.text is None:
            dependency_native = await drained_cpu(
                lambda: native_artifact(scope, self.repository.profile_sha256, observed)
            )
            missing = tuple(
                f"page:{p.number}"
                for p in observed.assessment.pages
                if p.kind not in ("text", "blank")
            )
            await self.storage.fail(
                lease,
                "empty_document"
                if observed.text is None and observed.assessment.route == "text_covered"
                else "unsupported_content",
                native=dependency_native,
                unit_ids=missing,
                missing_unit_count=len(missing),
            )
            return
        document = observed.text
        cancel_cpu = Event()

        def checkpoint() -> None:
            if cancel_cpu.is_set():
                raise PreparationCancelled("pdf_preparation_cancelled")

        def prepare() -> tuple[bytes, bytes, bytes | None]:
            chunks = plan_chunks(
                document,
                self.storage.counter,
                self.storage.graphemes,
                ChunkOptions(384, 48),
                checkpoint=checkpoint,
            )
            artifacts = build_artifacts(
                snapshot, lease, document, chunks, observed, checkpoint=checkpoint
            )
            return artifacts.normalized, artifacts.manifest, artifacts.native

        normalized, manifest, native = await drained_cpu(prepare, cancellation=cancel_cpu)
        await self.storage.activate(lease, normalized, manifest, native)
