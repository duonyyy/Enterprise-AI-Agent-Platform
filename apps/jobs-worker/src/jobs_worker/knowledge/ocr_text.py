"""OCR words → shared normalized text with explicit synthetic separator spans.

Internal preparation only, not a durable/schema artifact or PDF reading-order
qualification. Caller supplies independently inventoried, ordered OCR regions.
Native text and table/column merges remain with the qualified PDF adapter.
"""

import hashlib
import unicodedata
from dataclasses import dataclass

from .ocr_raster import RasterRegion
from .ocr_tsv import OcrObservation, OcrWord, assess_ocr_regions
from .pdf_coverage import NormalizedBox
from .text_core import Checkpoint, PreparedText, Span, TextLimits, decode_text, no_checkpoint


class OcrTextError(ValueError):
    """Safe code, never raw OCR content/engine diagnostics."""


@dataclass(frozen=True, slots=True)
class WordSource:
    region: RasterRegion
    word: OcrWord
    raw_tsv_sha256: str


@dataclass(frozen=True, slots=True)
class OcrTextPiece:
    span: Span
    source: WordSource | None  # None = generated separator, no native geometry.


@dataclass(frozen=True, slots=True)
class OcrSourceSlice:
    span: Span
    text_sha256: str
    source: WordSource | None
    box: NormalizedBox | None


@dataclass(frozen=True, slots=True)
class PreparedOcrText:
    document: PreparedText
    pieces: tuple[OcrTextPiece, ...]

    def locate(
        self, span: Span, *, checkpoint: Checkpoint = no_checkpoint
    ) -> tuple[OcrSourceSlice, ...]:
        checkpoint()
        if span.end > len(self.document.text):
            raise OcrTextError("ocr_text_span_out_of_range")
        result: list[OcrSourceSlice] = []
        position = span.start
        for piece in self.pieces:
            checkpoint()
            start, end = max(span.start, piece.span.start), min(span.end, piece.span.end)
            if start >= end:
                continue
            if start != position:
                raise OcrTextError("ocr_text_source_coverage")
            clipped = Span(start, end)
            result.append(
                OcrSourceSlice(
                    clipped,
                    hashlib.sha256(self.document.text[start:end].encode()).hexdigest(),
                    piece.source,
                    piece.source.word.box
                    if piece.source is not None and clipped == piece.span
                    else None,
                )
            )
            position = end
        if position != span.end:
            raise OcrTextError("ocr_text_source_coverage")
        return tuple(result)


def prepare_ocr_text(
    required_regions: tuple[RasterRegion, ...],
    observations: tuple[OcrObservation, ...],
    *,
    limits: TextLimits,
    max_regions: int,
    max_words: int,
    checkpoint: Checkpoint = no_checkpoint,
) -> PreparedOcrText:
    """All required regions and words or failure; no native bbox for separators.

    Preserve recognized punctuation/case/accents and raw word evidence. NFC/LF
    applies to normalized view only; source word text and TSV hash stay intact.
    Reported engine order is retained, never sorted using guessed x/y positions.
    """
    checkpoint()
    assessment = assess_ocr_regions(
        required_regions, observations, (), max_regions=max_regions, checkpoint=checkpoint
    )
    if assessment.missing or assessment.failed or assessment.empty:
        raise OcrTextError("ocr_required_regions_incomplete")
    if type(max_words) is not int or max_words <= 0:
        raise OcrTextError("ocr_text_word_limit")
    if sum(len(o.words) for o in observations) > max_words:
        raise OcrTextError("ocr_text_word_limit")
    parts: list[str] = []
    pieces: list[OcrTextPiece] = []
    position = size_bytes = 0

    def append(value: str, source: WordSource | None) -> None:
        nonlocal position, size_bytes
        end = position + len(value)
        size_bytes += len(value.encode())
        if end > limits.max_codepoints or size_bytes > limits.max_bytes:
            raise OcrTextError("ocr_text_limit")
        parts.append(value)
        pieces.append(OcrTextPiece(Span(position, end), source))
        position = end

    for region_index, observation in enumerate(observations):
        checkpoint()
        if region_index:
            append("\n", None)
        previous: tuple[int, int, int] | None = None
        for word in observation.words:
            checkpoint()
            identity = word.block, word.paragraph, word.line
            if previous is not None:
                append(" " if previous == identity else "\n", None)
            normalized = unicodedata.normalize(
                "NFC", word.text.replace("\r\n", "\n").replace("\r", "\n")
            )
            if not normalized.strip() or normalized.startswith("\ufeff"):
                raise OcrTextError("ocr_text_word_invalid")
            append(normalized, WordSource(observation.region, word, observation.tsv_sha256))
            previous = identity
    text = "".join(parts)
    document = decode_text(text.encode(), limits=limits, checkpoint=checkpoint)
    if document.text != text:
        raise OcrTextError("ocr_text_normalization_boundary")
    return PreparedOcrText(document, tuple(pieces))
