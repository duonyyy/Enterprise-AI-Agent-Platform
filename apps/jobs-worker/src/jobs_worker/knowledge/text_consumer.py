"""Qualified TXT/MD capability; current grants and SQL remain the C2 owner."""

from __future__ import annotations

from threading import Event

from platform_common.execution import LeaseIdentity

from .processing_artifacts import ProcessingIntegrityError, build_artifacts
from .processing_consumer import ProcessingConsumer, drained_cpu
from .processing_profile import profile_matches_runtime
from .processing_repository import ProcessingRepository
from .processing_storage import ProcessingStorage
from .text_core import PreparationCancelled
from .text_sandbox import TEXT_CONFIG_SHA256, TextSandbox


class TextProcessingConsumer(ProcessingConsumer[TextSandbox]):
    def __init__(
        self,
        repository: ProcessingRepository,
        storage: ProcessingStorage,
        sandbox: TextSandbox,
        *,
        profile_bytes: bytes,
        heartbeat_seconds: float = 5,
    ) -> None:
        if storage.text_preparation is not sandbox or not sandbox.has_durable_cleanup:
            raise ValueError("text_processing_owner_mismatch")
        if not profile_matches_runtime(
            profile_bytes,
            profile_sha256=repository.profile_sha256,
            image_id=sandbox.image_id,
            parser_id="fixed-text-markdown",
            parser_version="1.0",
            config_sha256=TEXT_CONFIG_SHA256,
        ):
            raise ValueError("text_profile_runtime_mismatch")
        super().__init__(
            repository,
            storage,
            sandbox,
            extensions=(".txt", ".md"),
            heartbeat_seconds=heartbeat_seconds,
        )
        self.sandbox = sandbox

    async def _prepare(self, lease: LeaseIdentity) -> None:
        original = await self.storage.read_original(lease)
        snapshot = await self.repository.barrier(lease)
        extension = snapshot.row["admission_plan"]["extension"]
        if extension not in self.extensions:
            raise ProcessingIntegrityError("processing_format_mismatch")
        result = await self.sandbox.prepare(original, "md" if extension == ".md" else "txt")
        await self.repository.barrier(lease)
        cancellation = Event()

        def checkpoint() -> None:
            if cancellation.is_set():
                raise PreparationCancelled("text_preparation_cancelled")

        artifacts = await drained_cpu(
            lambda: build_artifacts(
                snapshot, lease, result.document, result.chunks, checkpoint=checkpoint
            ),
            cancellation=cancellation,
        )
        await self.storage.activate(lease, artifacts.normalized, artifacts.manifest)
