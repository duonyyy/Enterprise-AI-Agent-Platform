"""Internal PDF page observations and normalized source mapping, not a parser.

A future qualified sandbox adapter must inventory pages independently, inspect
blank/scan regions and prove reading order and coordinate conversion. These
functions validate its observations; they cannot establish facts about PDF bytes.
No serialized contract, processing success, authority or durable state is issued.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Literal

from .text_core import (
    Checkpoint,
    PreparedText,
    Span,
    TextLimits,
    no_checkpoint,
    validate_text,
)

PageKind = Literal["text", "blank", "scan", "mixed", "unknown", "unsupported"]
Extraction = Literal["extracted", "failed", "not_attempted"]


class PdfCoverageError(ValueError):
    """Allowlisted reason code only; no parser messages or document content."""


@dataclass(frozen=True, slots=True)
class PdfCoverageLimits:
    """Explicit local validation bounds, not a qualified production profile."""

    max_pages: int
    max_blocks: int

    def __post_init__(self) -> None:
        if self.max_pages <= 0 or self.max_blocks <= 0:
            raise PdfCoverageError("pdf_limits_invalid")


@dataclass(frozen=True, slots=True)
class PageFrame:
    """Display plane AFTER CropBox and page rotation, measured in PDF points.

    Supplied by the adapter's verified coordinate mapping, never inferred here.
    source_rotation records the PDF rotation; this core does not transform it.
    """

    width_points: float
    height_points: float
    source_rotation: int

    def __post_init__(self) -> None:
        if not all(
            math.isfinite(x) and x > 0 for x in (self.width_points, self.height_points)
        ) or self.source_rotation not in (0, 90, 180, 270):
            raise PdfCoverageError("pdf_frame_invalid")


@dataclass(frozen=True, slots=True)
class NormalizedBox:
    """Actual block enclosure, top-left origin, display plane normalized 0..1."""

    x0: float
    y0: float
    x1: float
    y1: float

    def __post_init__(self) -> None:
        if (
            not all(math.isfinite(x) for x in (self.x0, self.y0, self.x1, self.y1))
            or not 0 <= self.x0 < self.x1 <= 1
            or not 0 <= self.y0 < self.y1 <= 1
        ):
            raise PdfCoverageError("pdf_box_invalid")


@dataclass(frozen=True, slots=True)
class PageBlock:
    ordinal: int  # 0-based native reading order WITHIN this page.
    span: Span  # Half-open Unicode codepoints in the supplied normalized text.
    box: NormalizedBox | None = None


@dataclass(frozen=True, slots=True)
class PageObservation:
    number: int  # 1-based native PDF page order, including blank pages.
    kind: PageKind
    extraction: Extraction
    inspected: bool
    missing_units: int
    blocks: tuple[PageBlock, ...] = ()
    frame: PageFrame | None = None


@dataclass(frozen=True, slots=True)
class PageAssessment:
    expected_pages: int
    pages: tuple[PageObservation, ...]
    missing_pages: tuple[int, ...]
    failed_pages: tuple[int, ...]
    unresolved_pages: tuple[int, ...]
    ocr_pages: tuple[int, ...]
    unsupported_pages: tuple[int, ...]

    @property
    def route(self) -> Literal["text_covered", "needs_ocr", "incomplete"]:
        # Missing/failed pages take priority over any suggested OCR dependency.
        if (
            self.missing_pages
            or self.failed_pages
            or self.unresolved_pages
            or self.unsupported_pages
        ):
            return "incomplete"
        return "needs_ocr" if self.ocr_pages else "text_covered"


def assess_pdf_pages(
    expected_pages: int,
    pages: tuple[PageObservation, ...],
    *,
    limits: PdfCoverageLimits,
    checkpoint: Checkpoint = no_checkpoint,
) -> PageAssessment:
    """Compare against an independent structural inventory, never len(output).

    Empty text is NOT evidence of a blank page. Inspection/classification must
    come from the qualified adapter; no OCR is performed or guessed here.
    """
    checkpoint()
    if not 1 <= expected_pages <= limits.max_pages or len(pages) > expected_pages:
        raise PdfCoverageError("pdf_page_limit_or_count")
    seen: set[int] = set()
    failed: list[int] = []
    unresolved: list[int] = []
    ocr: list[int] = []
    unsupported: list[int] = []
    previous = 0
    block_count = 0
    for page in pages:
        checkpoint()
        if not previous < page.number <= expected_pages:
            raise PdfCoverageError("pdf_page_order")
        previous = page.number
        seen.add(page.number)
        if (
            page.kind not in ("text", "blank", "scan", "mixed", "unknown", "unsupported")
            or page.extraction not in ("extracted", "failed", "not_attempted")
            or page.missing_units < 0
        ):
            raise PdfCoverageError("pdf_page_observation_invalid")
        if page.kind in ("blank", "scan") and page.blocks:
            raise PdfCoverageError("pdf_page_kind_conflict")
        block_count += len(page.blocks)
        if block_count > limits.max_blocks:
            raise PdfCoverageError("pdf_block_limit")
        for ordinal, block in enumerate(page.blocks):
            checkpoint()
            if block.ordinal != ordinal:
                raise PdfCoverageError("pdf_block_order")
            if block.box is not None and page.frame is None:
                raise PdfCoverageError("pdf_box_frame_missing")
        if page.extraction == "failed":
            failed.append(page.number)
        if page.kind == "unsupported":
            unsupported.append(page.number)
        if (
            not page.inspected
            or page.kind == "unknown"
            or (page.kind == "text" and (not page.blocks or page.extraction != "extracted"))
            or (page.missing_units > 0 and page.kind not in ("scan", "mixed"))
        ):
            unresolved.append(page.number)
        if page.kind in ("scan", "mixed"):
            ocr.append(page.number)
    return PageAssessment(
        expected_pages,
        pages,
        tuple(n for n in range(1, expected_pages + 1) if n not in seen),
        tuple(failed),
        tuple(unresolved),
        tuple(ocr),
        tuple(unsupported),
    )


@dataclass(frozen=True, slots=True)
class PageSlice:
    page_number: int
    block_ordinal: int
    span: Span
    text_sha256: str
    # Only the complete block can retain its actual enclosure. A clipped span
    # has no character geometry, so no box is fabricated for it.
    box: NormalizedBox | None
    frame: PageFrame | None


@dataclass(frozen=True, slots=True)
class PdfTextMap:
    """Validated in-memory text binding. Not an artifact or credential."""

    text_sha256: str
    text_length: int
    pages: tuple[PageObservation, ...]

    def locate(
        self,
        document: PreparedText,
        span: Span,
        *,
        checkpoint: Checkpoint = no_checkpoint,
    ) -> tuple[PageSlice, ...]:
        checkpoint()
        if len(document.text) != self.text_length or document.text_sha256 != self.text_sha256:
            raise PdfCoverageError("pdf_text_binding_mismatch")
        if span.end > self.text_length:
            raise PdfCoverageError("pdf_span_out_of_range")
        result: list[PageSlice] = []
        position = span.start
        for page in self.pages:
            checkpoint()
            for block in page.blocks:
                checkpoint()
                start, end = max(span.start, block.span.start), min(span.end, block.span.end)
                if start >= end:
                    continue
                if start != position:
                    raise PdfCoverageError("pdf_source_coverage")
                clipped = Span(start, end)
                result.append(
                    PageSlice(
                        page.number,
                        block.ordinal,
                        clipped,
                        hashlib.sha256(document.text[start:end].encode("utf-8")).hexdigest(),
                        block.box if clipped == block.span else None,
                        page.frame,
                    )
                )
                position = end
        if position != span.end:
            raise PdfCoverageError("pdf_source_coverage")
        return tuple(result)


def bind_pdf_text(
    document: PreparedText,
    assessment: PageAssessment,
    *,
    limits: PdfCoverageLimits,
    text_limits: TextLimits,
    checkpoint: Checkpoint = no_checkpoint,
) -> PdfTextMap:
    """Bind complete observations to existing C2 text, without editing it.

    Validating page order is not proof of reading order inside real PDF bytes.
    No synthetic separators, deduplication of repeated headers or bbox guessing.
    Page fragments and C2 semantic blocks are separate partitions: a paragraph
    (and therefore a chunk) can continue across a native page boundary.
    """
    checkpoint()
    # Re-assess instead of trusting a manually constructed assessment/route.
    if not assessment.pages:
        raise PdfCoverageError("pdf_pages_incomplete")
    checked = assess_pdf_pages(
        assessment.expected_pages, assessment.pages, limits=limits, checkpoint=checkpoint
    )
    if assessment.route != "text_covered" or checked != assessment:
        raise PdfCoverageError("pdf_pages_incomplete")
    validate_text(document, limits=text_limits)
    position = 0
    for page in assessment.pages:
        checkpoint()
        for block in page.blocks:
            checkpoint()
            if (
                block.span.start != position
                or block.span.end > len(document.text)
                or not document.text[block.span.start : block.span.end].strip()
            ):
                raise PdfCoverageError("pdf_source_coverage")
            position = block.span.end
    if position != len(document.text):
        raise PdfCoverageError("pdf_source_coverage")
    return PdfTextMap(document.text_sha256, len(document.text), assessment.pages)
