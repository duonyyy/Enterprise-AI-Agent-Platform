"""Bounded offline OCR scoring primitives, not a quality acceptance decision.

Scoring revision: nfc-lf-codepoint-whitespace-v1. CER compares NFC/LF codepoints
including whitespace/case/accents/punctuation. WER uses Python str.split Unicode
whitespace tokens; case/accents/punctuation remain significant. No deaccenting,
casefolding, spelling correction or engine-confidence proxy is performed.
Gold labels and acceptance thresholds must be fixed before OCR qualification.
"""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from .text_core import Checkpoint, no_checkpoint

SCORING_REVISION = "nfc-lf-codepoint-whitespace-v1"


class OcrQualityError(ValueError):
    """Safe reason codes, no hypothesis/reference content in errors."""


@dataclass(frozen=True, slots=True)
class ScoringLimits:
    max_codepoints: int
    max_edit_cells: int

    def __post_init__(self) -> None:
        if any(type(n) is not int or n <= 0 for n in (self.max_codepoints, self.max_edit_cells)):
            raise OcrQualityError("ocr_scoring_limits_invalid")


@dataclass(frozen=True, slots=True)
class ErrorRate:
    edits: int
    reference_units: int
    hypothesis_units: int

    def __post_init__(self) -> None:
        if any(
            type(n) is not int or n < 0
            for n in (self.edits, self.reference_units, self.hypothesis_units)
        ):
            raise OcrQualityError("ocr_scoring_rate_invalid")

    @property
    def rate(self) -> Fraction | None:
        # An empty reference has an undefined rate, including empty/empty.
        # Insertions are still counted; never turn a blank into 100% accuracy.
        return Fraction(self.edits, self.reference_units) if self.reference_units else None


@dataclass(frozen=True, slots=True)
class TextScore:
    character: ErrorRate
    word: ErrorRate
    scoring_revision: str = SCORING_REVISION


def _normalize(value: str, limits: ScoringLimits) -> str:
    if len(value) > limits.max_codepoints:
        raise OcrQualityError("ocr_scoring_text_limit")
    if "\x00" in value or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise OcrQualityError("ocr_scoring_codepoint_invalid")
    normalized = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
    if len(normalized) > limits.max_codepoints:
        raise OcrQualityError("ocr_scoring_text_limit")
    return normalized


def _distance(reference: Sequence[str], hypothesis: Sequence[str], checkpoint: Checkpoint) -> int:
    # O(min(n,m)) memory, exact unit-cost Levenshtein, not approximate/clipped.
    if len(reference) < len(hypothesis):
        reference, hypothesis = hypothesis, reference
    previous = list(range(len(hypothesis) + 1))
    for row, left in enumerate(reference, 1):
        checkpoint()
        current = [row]
        for column, right in enumerate(hypothesis, 1):
            if column % 256 == 0:
                checkpoint()
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + int(left != right),
                )
            )
        previous = current
    return previous[-1]


def score_text(
    reference: str,
    hypothesis: str,
    *,
    limits: ScoringLimits,
    checkpoint: Checkpoint = no_checkpoint,
) -> TextScore:
    """Counts and exact rational rates; caller decides no production threshold.

    Work is explicitly bounded before any edit matrix is computed. This is a
    synchronous pure evaluator: offload from the event loop in a future runner.
    """
    checkpoint()
    reference = _normalize(reference, limits)
    hypothesis = _normalize(hypothesis, limits)
    ref_words, hyp_words = reference.split(), hypothesis.split()
    cells = (len(reference) + 1) * (len(hypothesis) + 1)
    cells += (len(ref_words) + 1) * (len(hyp_words) + 1)
    if cells > limits.max_edit_cells:
        raise OcrQualityError("ocr_scoring_work_limit")
    return TextScore(
        ErrorRate(_distance(reference, hypothesis, checkpoint), len(reference), len(hypothesis)),
        ErrorRate(_distance(ref_words, hyp_words, checkpoint), len(ref_words), len(hyp_words)),
    )


def aggregate_rates(rates: tuple[ErrorRate, ...]) -> ErrorRate:
    """Micro-average numerator/denominator, never mean of per-page percentages."""
    if not rates or any(
        type(n) is not int or n < 0
        for rate in rates
        for n in (rate.edits, rate.reference_units, rate.hypothesis_units)
    ):
        raise OcrQualityError("ocr_scoring_aggregate_invalid")
    return ErrorRate(
        sum(r.edits for r in rates),
        sum(r.reference_units for r in rates),
        sum(r.hypothesis_units for r in rates),
    )


def exact_critical_fields(
    reference: tuple[tuple[str, str], ...],
    hypothesis: tuple[tuple[str, str], ...],
    *,
    limits: ScoringLimits,
) -> tuple[str, ...]:
    """Return IDs of missing/mismatched gold fields, without returning values.

    Values are human-labelled/extracted observations, never auto-guessed by this
    evaluator. IDs/denominator are fixed by the reference; extra/duplicate fields
    reject evaluation rather than improve a score. Empty gold is not a pass.
    """
    if not reference or len(reference) + len(hypothesis) > limits.max_codepoints:
        raise OcrQualityError("ocr_scoring_fields_invalid")
    ref, hyp = dict(reference), dict(hypothesis)
    if (
        len(ref) != len(reference)
        or len(hyp) != len(hypothesis)
        or any(not name or len(name) > 128 for name in ref.keys() | hyp.keys())
        or hyp.keys() - ref.keys()
        or any(not value for value in ref.values())
        or sum(len(name) + len(value) for name, value in reference + hypothesis)
        > limits.max_codepoints
    ):
        raise OcrQualityError("ocr_scoring_fields_invalid")
    return tuple(
        name
        for name, value in reference
        if name not in hyp or _normalize(value, limits) != _normalize(hyp[name], limits)
    )
