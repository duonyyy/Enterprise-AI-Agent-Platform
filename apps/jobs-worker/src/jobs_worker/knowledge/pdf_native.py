"""Observed PDF page evidence, independent of parser SDK and durable state."""

from dataclasses import dataclass, field
from typing import Protocol

from platform_common.parser_sandbox import ParserLimits

from .ocr_raster import RasterRegion
from .pdf_coverage import PageAssessment, PdfTextMap
from .text_core import PreparedText


@dataclass(frozen=True, slots=True)
class RenderedPdfRegion:
    region: RasterRegion
    png_sha256: str
    png: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class NativePdf:
    """Partial evidence is inspectable; only text_covered can bind native text.

    Scan/mixed regions remain mandatory OCR dependencies. These bytes cannot
    authorize a job, activate a version or stand in for an OCR observation.
    """

    original_sha256: str
    assessment: PageAssessment
    text: PreparedText | None = field(repr=False)
    text_map: PdfTextMap | None
    required_regions: tuple[RenderedPdfRegion, ...] = field(repr=False)
    unsupported_reasons: tuple[tuple[int, str], ...]


class PdfExtractionPort(Protocol):
    async def extract(self, original: bytes, limits: ParserLimits) -> NativePdf: ...
