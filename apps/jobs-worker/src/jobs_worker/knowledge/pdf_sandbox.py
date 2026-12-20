"""Fixed PDF sandbox adapter and strict decoding of untrusted observations."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import struct
from pathlib import Path
from typing import Annotated, Literal

from platform_common.parser_sandbox import ParserLimits
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .container_journal import ContainerJournal
from .native_container import OwnedContainerTransport
from .ocr_raster import OcrRasterError, RasterBudget, RasterLimits, RasterPage, RasterRegion
from .pdf_coverage import (
    NormalizedBox,
    PageBlock,
    PageFrame,
    PageObservation,
    PdfCoverageError,
    PdfCoverageLimits,
    assess_pdf_pages,
    bind_pdf_text,
)
from .pdf_native import NativePdf, RenderedPdfRegion
from .text_core import Span, TextLimits, TextPreparationError, decode_text

PDF_LIMITS = ParserLimits(180, 180, 2048 * 1048576, 512 * 1048576, 32 * 1048576, 32)
PDF_CONFIG_SHA256 = "7d0a65e3e0605599f21cc7e47ae1861f257eabf83a3a8e402f283581671b40d7"
_MAX_INPUT = 25 * 1048576
_HASH = re.compile(r"[0-9a-f]{64}")
_REASONS = frozenset(
    {
        "pdf_structure_invalid",
        "pdf_encrypted",
        "pdf_traversal_limit",
        "pdf_reference_missing",
        "pdf_object_limit",
        "pdf_active_or_external_content",
        "pdf_image_pixel_limit",
        "pdf_stream_limit",
        "pdf_decoded_limit",
        "pdf_page_tree_invalid",
        "pdf_page_limit",
        "pdf_coordinate_unsupported",
        "pdf_geometry_unsupported",
        "pdf_graphics_unsupported",
        "pdf_font_unsupported",
        "pdf_hidden_or_stroked_text",
        "pdf_page_count_mismatch",
        "pdf_page_missing",
        "pdf_text_layer_invalid",
        "pdf_text_limit",
        "pdf_text_coverage_mismatch",
        "pdf_reading_order_unsupported",
        "pdf_overlapping_layers_unsupported",
        "pdf_raster_limit",
        "pdf_file_pixel_limit",
        "pdf_render_geometry_mismatch",
        "pdf_blank_unproven",
        "pdf_output_limit",
        "pdf_input_limit",
        "pdf_parser_warning",
    }
)
_Positive = Annotated[int, Field(gt=0, strict=True)]
_Nonnegative = Annotated[int, Field(ge=0, strict=True)]


class PdfSandboxError(RuntimeError):
    """Safe reason only, no binary bytes, native diagnostics or document text."""


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _Cell(_Wire):
    text: Annotated[str, Field(min_length=1, max_length=2000000)]
    box: tuple[float, float, float, float]


class _Region(_Wire):
    ordinal: _Nonnegative
    page_pixels: tuple[_Positive, _Positive]
    crop: tuple[_Nonnegative, _Nonnegative, _Positive, _Positive]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    png: Annotated[str, Field(min_length=44, max_length=32 * 1048576)]


class _Page(_Wire):
    number: _Positive
    frame: tuple[float, float, Annotated[int, Field(strict=True)]]
    kind: Literal["text", "blank", "scan", "mixed", "unsupported"]
    reason: str | None
    cells: Annotated[tuple[_Cell, ...], Field(max_length=50000)]
    regions: Annotated[tuple[_Region, ...], Field(max_length=50000)]


class _Document(_Wire):
    revision: Annotated[int, Field(strict=True, ge=1, le=1)]
    original_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    expected_pages: Annotated[int, Field(strict=True, ge=1, le=200)]
    pages: Annotated[tuple[_Page, ...], Field(min_length=1, max_length=200)]


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PdfSandboxError("pdf_output_invalid")
        result[key] = value
    return result


def decode_pdf_observations(output: bytes, *, original_sha256: str) -> NativePdf:
    try:
        return _decode_pdf_observations(output, original_sha256=original_sha256)
    except (PdfCoverageError, OcrRasterError, TextPreparationError):
        raise PdfSandboxError("pdf_output_invalid") from None


def _decode_pdf_observations(output: bytes, *, original_sha256: str) -> NativePdf:
    """Validate exact page coverage, scope digest and measured crop identities.

    This validates observations from the pinned image; it cannot qualify an
    arbitrary producer. No host PDF/PNG library is imported or executed here.
    """
    if not output or len(output) > PDF_LIMITS.output_bytes or not _HASH.fullmatch(original_sha256):
        raise PdfSandboxError("pdf_output_invalid")
    try:
        record: object = json.loads(output, object_pairs_hook=_pairs)
        if isinstance(record, dict) and set(record) == {"error"}:
            code = record["error"]
            if isinstance(code, str) and code in _REASONS:
                raise PdfSandboxError(code)
            raise PdfSandboxError("pdf_output_invalid")
        # JSON mode accepts arrays as tuples but still enforces strict scalars.
        wire = _Document.model_validate_json(output)
    except (ValueError, UnicodeDecodeError, ValidationError, RecursionError):
        raise PdfSandboxError("pdf_output_invalid") from None
    if wire.original_sha256 != original_sha256 or tuple(p.number for p in wire.pages) != tuple(
        range(1, wire.expected_pages + 1)
    ):
        raise PdfSandboxError("pdf_output_binding_mismatch")
    pages: list[PageObservation] = []
    parts: list[str] = []
    regions: list[RenderedPdfRegion] = []
    reasons: list[tuple[int, str]] = []
    position = 0
    budget = RasterBudget(RasterLimits(200, 20000, 20000000, 1000000000, 50000))
    rendered_pages: list[int] = []
    for page in wire.pages:
        width, height, rotation = page.frame
        frame = PageFrame(width, height, rotation)
        if page.kind == "unsupported":
            if page.reason not in _REASONS or page.cells or page.regions:
                raise PdfSandboxError("pdf_output_invalid")
            assert page.reason is not None
            reasons.append((page.number, page.reason))
        elif page.reason is not None or page.kind != (
            "mixed"
            if page.cells and page.regions
            else "scan"
            if page.regions
            else "text"
            if page.cells
            else "blank"
        ):
            raise PdfSandboxError("pdf_output_invalid")
        blocks: list[PageBlock] = []
        for ordinal, cell in enumerate(page.cells):
            box = NormalizedBox(
                cell.box[0] / width, cell.box[1] / height, cell.box[2] / width, cell.box[3] / height
            )
            end = position + len(cell.text)
            if end > 2000000:
                raise PdfSandboxError("pdf_output_invalid")
            blocks.append(PageBlock(ordinal, Span(position, end), box))
            parts.append(cell.text)
            position = end
        raster_page: RasterPage | None = None
        for region in page.regions:
            current = RasterPage(page.number, *region.page_pixels)
            if raster_page is None:
                if (current.width, current.height) != (
                    round(width * 300 / 72),
                    round(height * 300 / 72),
                ):
                    raise PdfSandboxError("pdf_output_invalid")
                budget.observe_page(current)
                rendered_pages.append(page.number)
                raster_page = current
            elif raster_page != current:
                raise PdfSandboxError("pdf_output_invalid")
            native = RasterRegion(current, region.ordinal, *region.crop)
            budget.observe_region(native)
            try:
                png = base64.b64decode(region.png, validate=True)
            except (ValueError, binascii.Error):
                raise PdfSandboxError("pdf_output_invalid") from None
            if (
                len(png) < 33
                or png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
                or struct.unpack(">II", png[16:24]) != (native.width, native.height)
                or hashlib.sha256(png).hexdigest() != region.sha256
            ):
                raise PdfSandboxError("pdf_output_invalid")
            regions.append(RenderedPdfRegion(native, region.sha256, png))
        pages.append(
            PageObservation(
                page.number,
                page.kind,
                "extracted" if blocks else "not_attempted",
                True,
                len(page.regions) if page.regions else int(page.kind == "unsupported"),
                tuple(blocks),
                frame,
            )
        )
    if rendered_pages:
        budget.finish(tuple(rendered_pages))
    limits = PdfCoverageLimits(200, 50000)
    assessment = assess_pdf_pages(wire.expected_pages, tuple(pages), limits=limits)
    text = decode_text("".join(parts).encode()) if parts else None
    # Per-cell NFC must equal document NFC; reject boundary-dependent rewrites.
    if text is not None and text.text != "".join(parts):
        raise PdfSandboxError("pdf_text_layer_invalid")
    mapping = (
        bind_pdf_text(text, assessment, limits=limits, text_limits=TextLimits())
        if text is not None and assessment.route == "text_covered"
        else None
    )
    return NativePdf(original_sha256, assessment, text, mapping, tuple(regions), tuple(reasons))


class PdfSandbox(OwnedContainerTransport):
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
            raise PdfSandboxError("pdf_sandbox_configuration_invalid")
        super().__init__(
            docker_executable,
            context=context,
            image_id=image_id,
            owner_label="eap.c4.owner",
            error=PdfSandboxError,
            reason_prefix="pdf",
            journal=ContainerJournal(journal_path, image_id=image_id) if journal_path else None,
        )
        self._semaphore = asyncio.Semaphore(1)

    @property
    def has_durable_cleanup(self) -> bool:
        return self._journal is not None

    @property
    def image_id(self) -> str:
        return self._image_id

    async def check_ready(self) -> bool:
        """Pinned local image/daemon readiness before consuming a queue attempt."""
        if self._quarantined:
            return False
        try:
            async with asyncio.timeout(10):
                status, identity = await self._command(
                    ("image", "inspect", "--format", "{{.Id}}", self._image_id)
                )
                return status == 0 and identity.decode("ascii").strip() == self._image_id
        except (TimeoutError, UnicodeDecodeError, PdfSandboxError):
            return False

    async def extract(self, original: bytes, limits: ParserLimits = PDF_LIMITS) -> NativePdf:
        if not 8 <= len(original) <= _MAX_INPUT or not original.startswith(b"%PDF-"):
            raise PdfSandboxError("pdf_input_limit")
        if any(
            type(getattr(limits, name)) is not int
            or not 0 < getattr(limits, name) <= getattr(PDF_LIMITS, name)
            for name in (
                "wall_time_seconds",
                "cpu_seconds",
                "memory_bytes",
                "temp_bytes",
                "output_bytes",
                "pids",
            )
        ):
            raise PdfSandboxError("pdf_sandbox_limits_invalid")
        async with self._semaphore:
            output = await self.run_fixed(
                original, limits, name_prefix="eap-c4", reason_prefix="pdf"
            )
            # Bounded CPU decode runs outside the event loop. Drain before freeing
            # the process-local slot, even if cancellation arrives repeatedly.
            task = asyncio.create_task(
                asyncio.to_thread(
                    decode_pdf_observations,
                    output,
                    original_sha256=hashlib.sha256(original).hexdigest(),
                )
            )
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except PdfSandboxError:
                    if not cancelled:
                        raise
            if cancelled:
                await asyncio.gather(task, return_exceptions=True)
                raise asyncio.CancelledError
            return task.result()
