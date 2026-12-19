"""Bounded decoder for single-crop Tesseract TSV, not an OCR runner or IR.

The renderer/engine must run in the qualified sandbox. TSV page_num=1 is the
crop-local page, NOT the original PDF page. Source page/region comes from the
independent server-side raster request. Engine order/boxes/scores are retained
as observations, not ground truth, table cells or calibrated probabilities.

Format reference: https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html
"""

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal

from .ocr_raster import RasterRegion
from .pdf_coverage import NormalizedBox
from .text_core import Checkpoint, no_checkpoint

TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


class OcrTsvError(ValueError):
    """Codes only: never include the engine's text or diagnostics."""


@dataclass(frozen=True, slots=True)
class TsvLimits:
    max_bytes: int
    max_rows: int
    max_words: int
    max_word_codepoints: int

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value <= 0
            for value in (
                self.max_bytes,
                self.max_rows,
                self.max_words,
                self.max_word_codepoints,
            )
        ):
            raise OcrTsvError("ocr_tsv_limits_invalid")


@dataclass(frozen=True, slots=True)
class OcrWord:
    block: int
    paragraph: int
    line: int
    word: int
    text: str  # Raw recognized text; normalize only through shared C2 IR later.
    box: NormalizedBox
    # Tesseract word confidence on its raw 0..100 scale. -1 -> unavailable.
    # No threshold, averaging, correctness or probability claim is made here.
    raw_confidence: Decimal | None


@dataclass(frozen=True, slots=True)
class OcrObservation:
    region: RasterRegion
    tsv_sha256: str
    words: tuple[OcrWord, ...]
    tsv_size_bytes: int = 0  # Actual bounded engine bytes; 0 for older pure fixtures.
    raw_tsv: bytes = b""  # Exact bounded native evidence, never logged.
    # Empty words does NOT classify a blank region or satisfy required coverage.


@dataclass(frozen=True, slots=True)
class RegionAssessment:
    expected: int
    observed: int
    missing: tuple[tuple[int, int], ...]
    failed: tuple[tuple[int, int], ...]
    empty: tuple[tuple[int, int], ...]


def assess_ocr_regions(
    required: tuple[RasterRegion, ...],
    observations: tuple[OcrObservation, ...],
    failed: tuple[tuple[int, int], ...],
    *,
    max_regions: int,
    checkpoint: Checkpoint = no_checkpoint,
) -> RegionAssessment:
    """Compare exact independent required regions; no PDF/quality success state.

    An empty extracted region remains unresolved, never silently becomes blank.
    Native text-layer observations must not be submitted as OCR requirements.
    This core cannot establish classification or segmentation from PDF bytes.
    """
    checkpoint()
    if (
        type(max_regions) is not int
        or max_regions <= 0
        or not required
        or max(len(required), len(observations), len(failed)) > max_regions
    ):
        raise OcrTsvError("ocr_region_inventory_invalid")
    expected: dict[tuple[int, int], RasterRegion] = {}
    previous = (0, -1)
    for region in required:
        checkpoint()
        key = region.page.number, region.ordinal
        if key <= previous:
            raise OcrTsvError("ocr_region_inventory_order")
        expected[key] = region
        previous = key
    seen: set[tuple[int, int]] = set()
    empty: list[tuple[int, int]] = []
    previous = (0, -1)
    for observation in observations:
        checkpoint()
        key = observation.region.page.number, observation.region.ordinal
        if key <= previous or expected.get(key) != observation.region:
            raise OcrTsvError("ocr_region_output_mismatch")
        previous = key
        seen.add(key)
        if not observation.words:
            empty.append(key)
    if (
        tuple(sorted(set(failed))) != failed
        or set(failed) - expected.keys()
        or seen.intersection(failed)
    ):
        raise OcrTsvError("ocr_region_failure_mismatch")
    return RegionAssessment(
        len(required),
        len(seen),
        tuple(key for key in expected if key not in seen and key not in failed),
        failed,
        tuple(empty),
    )


def _integer(value: str) -> int:
    if re.fullmatch(r"[0-9]{1,10}", value) is None:
        raise OcrTsvError("ocr_tsv_integer_invalid")
    return int(value)


def _confidence(value: str) -> Decimal | None:
    if value == "-1":
        return None
    if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,6})?", value) is None:
        raise OcrTsvError("ocr_tsv_confidence_invalid")
    score = Decimal(value)
    if score > 100:
        raise OcrTsvError("ocr_tsv_confidence_invalid")
    return score


def decode_tesseract_tsv(
    content: bytes,
    region: RasterRegion,
    *,
    limits: TsvLimits,
    checkpoint: Checkpoint = no_checkpoint,
) -> OcrObservation:
    """Strict bounded single-raster TSV subset; unsupported output fails closed.

    No word joining/whitespace reconstruction, table inference or region merge
    is done here. Those require qualified reading-order and native IR contracts.
    """
    checkpoint()
    if not content or len(content) > limits.max_bytes:
        raise OcrTsvError("ocr_tsv_bytes_limit_or_empty")
    # Bound splitting before allocating row/column objects. Include the header.
    rows = content.count(b"\n") + int(not content.endswith(b"\n"))
    if rows > limits.max_rows:
        raise OcrTsvError("ocr_tsv_row_limit")
    try:
        text = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise OcrTsvError("ocr_tsv_invalid_utf8") from None
    text = text.replace("\r\n", "\n")
    if any(ord(c) < 32 and c not in ("\n", "\t") for c in text):
        raise OcrTsvError("ocr_tsv_control_character")
    lines = text.removesuffix("\n").split("\n")
    if lines[0] != TSV_HEADER or len(lines) < 2:
        raise OcrTsvError("ocr_tsv_header_or_page_missing")
    words: list[OcrWord] = []
    current = [0, 0, 0, 0]  # Block, paragraph, line, word within this crop.
    page_seen = False
    for row in lines[1:]:
        checkpoint()
        fields = row.split("\t")
        if len(fields) != 12:
            raise OcrTsvError("ocr_tsv_columns_invalid")
        level, page, block, paragraph, line, word, left, top, width, height = (
            _integer(value) for value in fields[:10]
        )
        if page != 1 or level not in (1, 2, 3, 4, 5):
            raise OcrTsvError("ocr_tsv_page_or_level_invalid")
        if level == 1:
            if (
                page_seen
                or any((block, paragraph, line, word, left, top))
                or (width, height) != (region.width, region.height)
                or fields[10] != "-1"
                or fields[11]
            ):
                raise OcrTsvError("ocr_tsv_page_mismatch")
            page_seen = True
            continue
        if not page_seen:
            raise OcrTsvError("ocr_tsv_page_missing")
        identity = [block, paragraph, line, word]
        depth = level - 2
        if (
            identity[:depth] != current[:depth]
            or any(n <= 0 for n in identity[:depth])
            or identity[depth] != current[depth] + 1
            or any(identity[depth + 1 :])
        ):
            raise OcrTsvError("ocr_tsv_hierarchy_or_order")
        current = identity
        box = region.map_box(left, top, width, height)
        if level != 5:
            if fields[10] != "-1" or fields[11]:
                raise OcrTsvError("ocr_tsv_structural_row_invalid")
            continue
        score = _confidence(fields[10])
        recognized = fields[11]
        if not recognized.strip() or len(recognized) > limits.max_word_codepoints:
            raise OcrTsvError("ocr_tsv_word_empty_or_limit")
        if len(words) >= limits.max_words:
            raise OcrTsvError("ocr_tsv_word_limit")
        words.append(OcrWord(block, paragraph, line, word, recognized, box, score))
    return OcrObservation(
        region, hashlib.sha256(content).hexdigest(), tuple(words), len(content), content
    )
