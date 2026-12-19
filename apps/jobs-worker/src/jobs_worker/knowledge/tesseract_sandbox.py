"""Fixed raster-only OCR adapter; no worker registration or PDF renderer.

Deployment must supply a separately qualified immutable image ID. No document
can select an image/executable/argv/mount/network/credential. This adapter never
pulls/builds an image. It owns only randomly named, ownership-labelled containers.
"""

from __future__ import annotations

import asyncio
import re
import struct
import threading
from pathlib import Path

from platform_common.parser_sandbox import ParserLimits

from .container_journal import ContainerJournal
from .native_container import OwnedContainerTransport
from .ocr_raster import RasterRegion
from .ocr_tsv import OcrObservation, TsvLimits, decode_tesseract_tsv
from .text_core import PreparationCancelled

_MAX_INPUT = 32 * 1_048_576
_MAX_OUTPUT = 32 * 1_048_576
_MAX_MEMORY = 3072 * 1_048_576
_MAX_TEMP = 1024 * 1_048_576
_MAX_PAGE_PIXELS = 20_000_000
_MAX_DIMENSION = 20_000
_PAGE_TIMEOUT_SECONDS = 30
_OWNER_LABEL = "eap.c5.owner"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class OcrSandboxError(RuntimeError):
    """Safe code only; no Docker/engine diagnostics, content or credentials."""


class TesseractRasterSandbox(OwnedContainerTransport):
    """Bounded async Docker CLI adapter with container-tree cleanup.

    Image CMD is fixed stdin→stdout TSV, vie+eng/OEM1/PSM3. Input is a rendered
    PNG crop; no standalone image admission/product support is implied. Image
    qualification, full-file render/pixel/concurrency budgets and current lease/
    authority remain mandatory at the owning processing use case.
    """

    def __init__(
        self,
        docker_executable: Path,
        *,
        image_id: str,
        context: str,
        journal_path: Path | None = None,
    ) -> None:
        if (
            not docker_executable.is_absolute()
            or not docker_executable.is_file()
            or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None
            or context not in ("default", "desktop-linux")
        ):
            raise OcrSandboxError("ocr_sandbox_configuration_invalid")
        super().__init__(
            docker_executable,
            context=context,
            image_id=image_id,
            owner_label=_OWNER_LABEL,
            error=OcrSandboxError,
            reason_prefix="ocr",
            journal=ContainerJournal(journal_path, image_id=image_id, name_prefix="eap-c5")
            if journal_path
            else None,
        )
        # Compose one adapter instance per worker process. Workspace-wide OCR
        # concurrency belongs to the durable scheduler, not an in-memory gate.
        self._semaphore = asyncio.Semaphore(1)

    @property
    def has_durable_cleanup(self) -> bool:
        return self._journal is not None

    async def check_ready(self) -> bool:
        if self._quarantined:
            return False
        try:
            async with asyncio.timeout(10):
                status, identity = await self._command(
                    ("image", "inspect", "--format", "{{.Id}}", self._image_id)
                )
                return status == 0 and identity.decode("ascii").strip() == self._image_id
        except (TimeoutError, UnicodeDecodeError, OcrSandboxError):
            return False

    async def recognize(
        self, png: bytes, region: RasterRegion, *, limits: ParserLimits
    ) -> OcrObservation:
        async with self._semaphore:
            return await self._recognize(png, region, limits=limits)

    async def _recognize(
        self, png: bytes, region: RasterRegion, *, limits: ParserLimits
    ) -> OcrObservation:
        if (
            not 33 <= len(png) <= _MAX_INPUT
            or not png.startswith(_PNG_SIGNATURE)
            or png[8:16] != b"\x00\x00\x00\x0dIHDR"
            or struct.unpack(">II", png[16:24]) != (region.width, region.height)
            or region.page.width * region.page.height > _MAX_PAGE_PIXELS
            or max(region.page.width, region.page.height) > _MAX_DIMENSION
        ):
            raise OcrSandboxError("ocr_raster_input_invalid")
        if (
            any(
                type(value) is not int
                for value in (
                    limits.wall_time_seconds,
                    limits.cpu_seconds,
                    limits.memory_bytes,
                    limits.temp_bytes,
                    limits.output_bytes,
                    limits.pids,
                )
            )
            or limits.wall_time_seconds > _PAGE_TIMEOUT_SECONDS
            or limits.cpu_seconds > _PAGE_TIMEOUT_SECONDS
            or limits.memory_bytes > _MAX_MEMORY
            or limits.temp_bytes > _MAX_TEMP
            or limits.output_bytes > _MAX_OUTPUT
            or limits.pids > 32
        ):
            raise OcrSandboxError("ocr_sandbox_limits_invalid")
        cancelled = threading.Event()

        def checkpoint() -> None:
            if cancelled.is_set():
                raise PreparationCancelled("ocr_cancelled")

        try:
            async with asyncio.timeout(limits.wall_time_seconds):
                output = await self.run_fixed(
                    png, limits, name_prefix="eap-c5", reason_prefix="ocr"
                )
                task = asyncio.create_task(
                    asyncio.to_thread(
                        decode_tesseract_tsv,
                        output,
                        region,
                        limits=TsvLimits(limits.output_bytes, 100000, 50000, 10000),
                        checkpoint=checkpoint,
                    )
                )
                interrupted = False
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        cancelled.set()
                        interrupted = True
                    except PreparationCancelled:
                        if not interrupted:
                            raise
                if interrupted:
                    # Retrieve the cooperative cancellation outcome; no thread
                    # remains active when the semaphore is released.
                    await asyncio.gather(task, return_exceptions=True)
                    raise asyncio.CancelledError
                return task.result()
        except TimeoutError:
            raise OcrSandboxError("ocr_timeout") from None
        finally:
            cancelled.set()
