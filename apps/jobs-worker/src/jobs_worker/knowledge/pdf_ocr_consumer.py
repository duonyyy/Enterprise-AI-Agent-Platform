"""Actual PDF/OCR under the same authority/lease/storage owner as C2–C4."""

from __future__ import annotations

import asyncio
from threading import Event

from platform_common.execution import LeaseIdentity

from .chunking import ChunkOptions, plan_chunks
from .ocr_best_assets import TESSDATA_BEST_PINS
from .pdf_ocr import ocr_artifact
from .pdf_ocr_sandbox import PdfOcrSandbox
from .processing_artifacts import build_artifacts
from .processing_consumer import ProcessingConsumer, drained_cpu
from .processing_profile import profile_matches_runtime
from .processing_repository import ProcessingRepository
from .processing_storage import ProcessingStorage
from .tesseract_sandbox import OcrSandboxError
from .text_core import PreparationCancelled


class PdfOcrProcessingConsumer(ProcessingConsumer[PdfOcrSandbox]):
    def __init__(
        self,
        repository: ProcessingRepository,
        storage: ProcessingStorage,
        sandbox: PdfOcrSandbox,
        *,
        profile_bytes: bytes,
        heartbeat_seconds: float = 5,
    ) -> None:
        if (
            not profile_matches_runtime(
                profile_bytes,
                profile_sha256=repository.profile_sha256,
                image_id=sandbox.image_id,
                parser_id="docling-pdfium-ocr",
                parser_version="2.155.0",
                config_sha256=sandbox.config_sha256,
                ocr={
                    "engine": "tesseract",
                    "version": "5.5.5",
                    "languages": ["eng", "vie"],
                    "eng_sha256": TESSDATA_BEST_PINS[0].sha256,
                    "vie_sha256": TESSDATA_BEST_PINS[1].sha256,
                },
            )
            or storage.pdf_ocr_preparation is not sandbox
        ):
            raise ValueError("ocr_profile_runtime_mismatch")
        super().__init__(
            repository, storage, sandbox, extensions=(".pdf",), heartbeat_seconds=heartbeat_seconds
        )

    async def _prepare(self, lease: LeaseIdentity) -> None:
        try:
            # This includes the independent activation replay. It cannot renew
            # the current session/authority and remains below900s job ceiling.
            async with asyncio.timeout(600):
                await self._prepare_bounded(lease)
        except TimeoutError:
            raise OcrSandboxError("ocr_timeout") from None

    async def _prepare_bounded(self, lease: LeaseIdentity) -> None:
        original = await self.storage.read_original(lease)
        observed = await self.sandbox.prepare(original)
        snapshot = await self.repository.barrier(lease)
        scope = {
            k: str(snapshot.row[k])
            for k in ("tenant_id", "workspace_id", "base_id", "document_id", "document_version_id")
        }
        if observed.document is None:
            failure_native = await drained_cpu(
                lambda: ocr_artifact(scope, self.repository.profile_sha256, observed)
            )
            missing = tuple(
                f"page:{r.region.page.number}:region:{r.region.ordinal}"
                for r in observed.pdf.required_regions
            )
            if not missing:
                missing = tuple(
                    f"page:{p.number}"
                    for p in observed.pdf.assessment.pages
                    if p.kind not in ("text", "blank")
                )
            await self.storage.fail(
                lease,
                "unsupported_content",
                native=failure_native,
                unit_ids=missing,
                missing_unit_count=len(missing),
            )
            return
        document = observed.document
        cancelled = Event()

        def checkpoint() -> None:
            if cancelled.is_set():
                raise PreparationCancelled("ocr_preparation_cancelled")

        def prepare() -> tuple[bytes, bytes, bytes | None]:
            chunks = plan_chunks(
                document,
                self.storage.counter,
                self.storage.graphemes,
                ChunkOptions(384, 48),
                checkpoint=checkpoint,
            )
            artifacts = build_artifacts(
                snapshot, lease, document, chunks, pdf_ocr=observed, checkpoint=checkpoint
            )
            return artifacts.normalized, artifacts.manifest, artifacts.native

        normalized, manifest, native = await drained_cpu(prepare, cancellation=cancelled)
        await self.storage.activate(lease, normalized, manifest, native)
