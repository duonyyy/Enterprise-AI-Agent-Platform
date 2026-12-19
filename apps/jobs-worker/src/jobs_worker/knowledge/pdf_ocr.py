"""Native PDF and actual OCR observations to one lossless normalized view.

No renderer/engine/DB here. Unknown layout is an incomplete result; raw words
and TSV remain evidence, never corrected from labels or engine confidence.
"""

from __future__ import annotations

import base64
import hashlib
import unicodedata
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, field
from statistics import median
from typing import Protocol, cast

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import validate_processing
from pydantic import JsonValue

from .bilingual_ocr import RoutedOcrResult
from .ocr_raster import RasterRegion
from .ocr_text import WordSource
from .ocr_tsv import assess_ocr_regions
from .pdf_artifacts import box_value, frame_value, native_artifact
from .pdf_coverage import NormalizedBox, PageBlock, PageFrame
from .pdf_native import NativePdf
from .text_core import Checkpoint, PreparedText, Span, decode_text, no_checkpoint

Payload = dict[str, JsonValue]


class PdfOcrError(ValueError):
    """Safe code only."""


@dataclass(frozen=True, slots=True)
class PdfOcrPiece:
    span: Span
    page: int | None
    frame: PageFrame | None
    block_ordinal: int | None = None
    word: WordSource | None = None
    box: NormalizedBox | None = None


@dataclass(frozen=True, slots=True)
class PreparedPdfOcr:
    pdf: NativePdf
    document: PreparedText | None
    observations: tuple[RoutedOcrResult, ...]
    pieces: tuple[PdfOcrPiece, ...]
    _ends: tuple[int, ...] = field(init=False, repr=False)
    _text_sha256: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_ends", tuple(p.span.end for p in self.pieces))
        object.__setattr__(self, "_text_sha256", self.document.text_sha256 if self.document else "")

    def locators(self, span: Span) -> list[JsonValue]:
        if self.document is None or span.end > len(self.document.text):
            raise PdfOcrError("ocr_span_invalid")
        result: list[JsonValue] = []
        position = span.start
        text_hash = self._text_sha256
        for index in range(bisect_right(self._ends, span.start), len(self.pieces)):
            piece = self.pieces[index]
            if piece.span.start >= span.end:
                break
            start, end = max(span.start, piece.span.start), min(span.end, piece.span.end)
            if start >= end:
                continue
            if start != position:
                raise PdfOcrError("ocr_source_coverage")
            position = end
            if piece.page is None:  # Synthetic separator, no invented native source.
                continue
            value: Payload = {
                "kind": "pdf_ocr_span" if piece.word else "pdf_page_span",
                "artifact_sha256": text_hash,
                "page": piece.page,
                "start": start,
                "end": end,
                "text_sha256": hashlib.sha256(self.document.text[start:end].encode()).hexdigest(),
                "frame": frame_value(piece.frame),
            }
            if piece.word:
                source = piece.word
                value.update(
                    region_ordinal=source.region.ordinal,
                    block=source.word.block,
                    paragraph=source.word.paragraph,
                    line=source.word.line,
                    word=source.word.word,
                    raw_tsv_sha256=source.raw_tsv_sha256,
                )
            else:
                value["block_ordinal"] = piece.block_ordinal
            if piece.box and (start, end) == (piece.span.start, piece.span.end):
                value["box"] = box_value(piece.box)
            validate_processing("PdfOcrLocator" if piece.word else "PdfLocator", value)
            result.append(cast(JsonValue, value))
        if position != span.end:
            raise PdfOcrError("ocr_source_coverage")
        return result


class PdfOcrPreparationPort(Protocol):
    async def prepare(self, original: bytes) -> PreparedPdfOcr: ...


def _check_order(trace: RoutedOcrResult) -> None:
    """Conservative single-column word/line envelope, no guessed table cells."""
    words = trace.observation.words
    if not words:
        raise PdfOcrError("ocr_required_region_empty")
    previous = None
    bottom = 0.0
    line_bottom = 0.0
    character_width = median((w.box.x1 - w.box.x0) / max(len(w.text), 1) for w in words)
    last_right = 0.0
    for word in words:
        identity = word.block, word.paragraph, word.line
        if identity != previous:
            if previous is not None:
                bottom = line_bottom
            if word.box.y0 < bottom:
                raise PdfOcrError("ocr_layout_unsupported")
            previous, line_bottom, last_right = identity, word.box.y1, word.box.x1
        else:
            if word.box.x0 < last_right or word.box.x0 - last_right > max(
                8 * character_width, 0.12
            ):
                raise PdfOcrError("ocr_layout_unsupported")
            line_bottom = max(line_bottom, word.box.y1)
            last_right = word.box.x1


def prepare_pdf_ocr(
    pdf: NativePdf, traces: tuple[RoutedOcrResult, ...], *, checkpoint: Checkpoint = no_checkpoint
) -> PreparedPdfOcr:
    checkpoint()
    if pdf.assessment.route == "incomplete" or len(pdf.assessment.pages) > 100:
        raise PdfOcrError("ocr_pdf_incomplete")
    required = tuple(r.region for r in pdf.required_regions)
    if required:
        assessment = assess_ocr_regions(
            required, tuple(t.observation for t in traces), (), max_regions=50000
        )
        if assessment.missing or assessment.failed or assessment.empty:
            raise PdfOcrError("ocr_required_regions_incomplete")
    elif traces:
        raise PdfOcrError("ocr_region_output_mismatch")
    if sum(len(t.observation.words) for t in traces) > 100000:
        raise PdfOcrError("ocr_word_limit")
    by_region = {
        (t.observation.region.page.number, t.observation.region.ordinal): t for t in traces
    }
    parts: list[str] = []
    pieces: list[PdfOcrPiece] = []
    position = size = 0

    def append(
        value: str,
        page: int | None,
        frame: PageFrame | None,
        block: int | None = None,
        word: WordSource | None = None,
        box: NormalizedBox | None = None,
    ) -> None:
        nonlocal position, size
        end = position + len(value)
        size += len(value.encode())
        if end > 2000000 or size > 5 * 1048576 or len(pieces) >= 250000:
            raise PdfOcrError("ocr_text_limit")
        parts.append(value)
        pieces.append(PdfOcrPiece(Span(position, end), page, frame, block, word, box))
        position = end

    for page in pdf.assessment.pages:
        checkpoint()
        # Every native block and every independently required region participates.
        entries: list[tuple[float, float, int, PageBlock | None, RasterRegion | None]] = []
        for native_block in page.blocks:
            if native_block.box is None or pdf.text is None:
                raise PdfOcrError("ocr_native_mapping_absent")
            entries.append(
                (native_block.box.y0, native_block.box.y1, native_block.ordinal, native_block, None)
            )
        for rendered in pdf.required_regions:
            region = rendered.region
            if region.page.number == page.number:
                entries.append(
                    (
                        region.top / region.page.height,
                        (region.top + region.height) / region.page.height,
                        region.ordinal,
                        None,
                        region,
                    )
                )
        entries.sort(key=lambda entry: (entry[0], entry[2]))
        previous_bottom = 0.0
        for top, bottom, _, block, item_region in entries:
            checkpoint()
            if top < previous_bottom:
                raise PdfOcrError("ocr_layout_unsupported")
            previous_bottom = bottom
            if parts:
                append("\n", None, None)
            if block is not None:
                assert pdf.text is not None
                append(
                    pdf.text.text[block.span.start : block.span.end],
                    page.number,
                    page.frame,
                    block=block.ordinal,
                    box=block.box,
                )
                continue
            assert item_region is not None
            trace = by_region[page.number, item_region.ordinal]
            _check_order(trace)
            previous_line = None
            for word in trace.observation.words:
                checkpoint()
                line = word.block, word.paragraph, word.line
                if previous_line is not None:
                    append(" " if line == previous_line else "\n", None, None)
                value = unicodedata.normalize(
                    "NFC", word.text.replace("\r\n", "\n").replace("\r", "\n")
                )
                if not value.strip() or value.startswith("\ufeff"):
                    raise PdfOcrError("ocr_word_invalid")
                append(
                    value,
                    page.number,
                    page.frame,
                    word=WordSource(item_region, word, trace.observation.tsv_sha256),
                    box=word.box,
                )
                previous_line = line
    if not parts:
        raise PdfOcrError("ocr_empty_document")
    text = "".join(parts)
    document = decode_text(text.encode(), checkpoint=checkpoint)
    if document.text != text:
        raise PdfOcrError("ocr_normalization_boundary")
    return PreparedPdfOcr(pdf, document, traces, tuple(pieces))


def ocr_artifact(
    scope: Mapping[str, JsonValue], profile_hash: str, result: PreparedPdfOcr
) -> bytes:
    import json

    regions: list[JsonValue] = []
    for trace in result.observations:
        observation = trace.observation
        if (
            hashlib.sha256(observation.raw_tsv).hexdigest() != observation.tsv_sha256
            or hashlib.sha256(trace.probe_tsv).hexdigest() != trace.probe_tsv_sha256
        ):
            raise PdfOcrError("ocr_raw_binding_mismatch")
        regions.append(
            {
                "page": observation.region.page.number,
                "ordinal": observation.region.ordinal,
                "raw_tsv_sha256": observation.tsv_sha256,
                "raw_tsv_base64": base64.b64encode(observation.raw_tsv).decode("ascii"),
                "probe_tsv_sha256": trace.probe_tsv_sha256,
                "probe_tsv_base64": base64.b64encode(trace.probe_tsv).decode("ascii"),
                "selected_image_sha256": trace.selected_image_id.removeprefix("sha256:"),
                "language_order": trace.language_order,
                "words": [
                    {
                        "block": w.block,
                        "paragraph": w.paragraph,
                        "line": w.line,
                        "word": w.word,
                        "text": w.text,
                        "box": box_value(w.box),
                        "confidence": str(w.raw_confidence)
                        if w.raw_confidence is not None
                        else None,
                    }
                    for w in observation.words
                ],
            }
        )
    value: Payload = {
        "schema_version": "1.0",
        **scope,
        "format": "pdf",
        "processing_profile_sha256": profile_hash,
        "original_sha256": result.pdf.original_sha256,
        "pdf": json.loads(native_artifact(scope, profile_hash, result.pdf)),
        "complete": result.document is not None,
        "text_sha256": result.document.text_sha256 if result.document else None,
        "regions": regions,
        "pieces": [
            {
                "start": p.span.start,
                "end": p.span.end,
                "locator": result.locators(p.span)[0] if p.page is not None else None,
            }
            for p in result.pieces
        ],
    }
    validate_processing("PdfOcrNativeArtifact", value)
    return canonical_intake(value)
