"""Office capability, using C2's current authority and processing state owner."""

from threading import Event

from platform_common.execution import LeaseIdentity
from pydantic import JsonValue

from .office_artifacts import office_artifact
from .office_sandbox import OFFICE_CONFIG_SHA256, OfficeSandbox
from .processing_artifacts import ProcessingIntegrityError, build_artifacts
from .processing_consumer import ProcessingConsumer, drained_cpu
from .processing_profile import profile_matches_runtime
from .processing_repository import ProcessingRepository
from .processing_storage import ProcessingStorage
from .text_core import PreparationCancelled


class OfficeProcessingConsumer(ProcessingConsumer[OfficeSandbox]):
    def __init__(
        self,
        repository: ProcessingRepository,
        storage: ProcessingStorage,
        sandbox: OfficeSandbox,
        *,
        profile_bytes: bytes,
        heartbeat_seconds: float = 5,
    ) -> None:
        if storage.office_preparation is not sandbox or not sandbox.has_durable_cleanup:
            raise ValueError("office_processing_owner_mismatch")
        if not profile_matches_runtime(
            profile_bytes,
            profile_sha256=repository.profile_sha256,
            image_id=sandbox.image_id,
            parser_id="fixed-ooxml",
            parser_version="1.0",
            config_sha256=OFFICE_CONFIG_SHA256,
        ):
            raise ValueError("office_profile_runtime_mismatch")
        super().__init__(
            repository,
            storage,
            sandbox,
            extensions=(".docx", ".pptx"),
            heartbeat_seconds=heartbeat_seconds,
        )

    async def _prepare(self, lease: LeaseIdentity) -> None:
        original = await self.storage.read_original(lease)
        snapshot = await self.repository.barrier(lease)
        extension = snapshot.row["admission_plan"]["extension"]
        if extension not in self.extensions:
            raise ProcessingIntegrityError("processing_format_mismatch")
        result = await self.sandbox.prepare(original, "docx" if extension == ".docx" else "pptx")
        await self.repository.barrier(lease)
        office = result.native
        cancellation = Event()

        def checkpoint() -> None:
            if cancellation.is_set():
                raise PreparationCancelled("office_preparation_cancelled")

        if office.missing or office.document is None:
            scope: dict[str, JsonValue] = {
                k: str(snapshot.row[k])
                for k in (
                    "tenant_id",
                    "workspace_id",
                    "base_id",
                    "document_id",
                    "document_version_id",
                )
            }
            native = await drained_cpu(
                lambda: office_artifact(scope, self.repository.profile_sha256, office),
                cancellation=cancellation,
            )
            await self.storage.fail(
                lease,
                "unsupported_content" if office.missing else "empty_document",
                unit_ids=office.missing,
                missing_unit_count=len(office.missing),
                native=native,
            )
            return
        document = office.document
        artifacts = await drained_cpu(
            lambda: build_artifacts(
                snapshot, lease, document, result.chunks, checkpoint=checkpoint, office=office
            ),
            cancellation=cancellation,
        )
        await self.storage.activate(
            lease, artifacts.normalized, artifacts.manifest, artifacts.native
        )
