"""Scoring algorithm oracles; synthetic hypotheses are NOT measured OCR quality."""

from dataclasses import replace
from fractions import Fraction
from itertools import product

import pytest
from jobs_worker.knowledge.ocr_quality import (
    SCORING_REVISION,
    ErrorRate,
    OcrQualityError,
    ScoringLimits,
    aggregate_rates,
    exact_critical_fields,
    score_text,
)
from jobs_worker.knowledge.text_core import PreparationCancelled

LIMITS = ScoringLimits(1000, 1_100_000)


@pytest.mark.parametrize(
    "reference,hypothesis,cer,wer,characters,words",
    [
        ("abc", "abc", 0, 0, 3, 1),
        ("abc", "axc", 1, 1, 3, 1),
        ("abc", "ab", 1, 1, 3, 1),
        ("abc", "abcd", 1, 1, 3, 1),
        ("a", "abcd", 3, 1, 1, 1),  # Rates can exceed 1, never clip.
        ("one two", "two one", 6, 2, 7, 2),
        ("A  B", "A B", 1, 0, 4, 2),
        ("é\r\nZ", "e\u0301\nZ", 0, 0, 3, 2),
        ("đỏ", "do", 2, 1, 2, 1),
        ("USD 100.00", "USD 100,00", 1, 1, 10, 2),
        ("", "", 0, 0, 0, 0),
        ("", "abc", 3, 1, 0, 0),
        ("abc", "", 3, 1, 3, 1),
        ("a\u200bb", "ab", 1, 1, 3, 1),
    ],
)
def test_exact_counts_and_reference_denominators(
    reference, hypothesis, cer, wer, characters, words
):
    score = score_text(reference, hypothesis, limits=LIMITS)
    assert score.scoring_revision == SCORING_REVISION
    assert score.character.edits == cer and score.character.reference_units == characters
    assert score.word.edits == wer and score.word.reference_units == words
    assert score.character.rate == (Fraction(cer, characters) if characters else None)
    assert score.word.rate == (Fraction(wer, words) if words else None)


def test_micro_aggregation_retains_blank_insertions_and_never_averages_rates():
    result = aggregate_rates((ErrorRate(1, 2, 2), ErrorRate(1, 100, 100), ErrorRate(3, 0, 3)))
    assert result == ErrorRate(5, 102, 105)
    assert result.rate == Fraction(5, 102)
    assert aggregate_rates((ErrorRate(0, 0, 0),)).rate is None
    with pytest.raises(OcrQualityError):
        aggregate_rates(())


def test_exhaustive_short_strings_match_independent_recursive_edit_oracle():
    def oracle(left, right):
        if not left:
            return len(right)
        if not right:
            return len(left)
        if left[0] == right[0]:
            return oracle(left[1:], right[1:])
        return 1 + min(
            oracle(left[1:], right), oracle(left, right[1:]), oracle(left[1:], right[1:])
        )

    strings = [""] + ["".join(items) for n in range(1, 4) for items in product("aé", repeat=n)]
    for reference, hypothesis in product(strings, repeat=2):
        assert score_text(reference, hypothesis, limits=LIMITS).character.edits == oracle(
            reference, hypothesis
        )


@pytest.mark.parametrize("codepoint", [0, 0xD800, 0xDFFF])
def test_invalid_codepoints_safe_failure_without_reference_content(codepoint):
    with pytest.raises(OcrQualityError, match="^ocr_scoring_codepoint_invalid$"):
        score_text("PRIVATE", chr(codepoint), limits=LIMITS)


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_scoring_work_limit_is_precomputed_not_truncated(delta):
    # CER matrix 4*4, WER matrix 2*2: exactly 20 cells.
    limits = replace(LIMITS, max_edit_cells=20 + delta)
    if delta < 0:
        with pytest.raises(OcrQualityError, match="ocr_scoring_work_limit"):
            score_text("abc", "axc", limits=limits)
    else:
        assert score_text("abc", "axc", limits=limits).character.edits == 1


def test_text_limit_and_cancellation_inside_distance():
    with pytest.raises(OcrQualityError, match="ocr_scoring_text_limit"):
        score_text("abcdef", "abc", limits=replace(LIMITS, max_codepoints=5))
    calls = 0

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise PreparationCancelled("test_cancelled")

    with pytest.raises(PreparationCancelled):
        score_text("abc", "xyz", limits=LIMITS, checkpoint=checkpoint)
    assert calls == 3


def test_critical_fields_are_exact_after_nfc_lf_and_missing_ids_are_reported():
    reference = (("amount", "1.000,50 VND"), ("date", "15/12/2026"), ("name", "é"))
    hypothesis = (("amount", "1,000.50 VND"), ("name", "e\u0301"))
    assert exact_critical_fields(reference, hypothesis, limits=LIMITS) == ("amount", "date")
    assert exact_critical_fields(reference, reference, limits=LIMITS) == ()


@pytest.mark.parametrize(
    "reference,hypothesis",
    [
        ((), ()),
        ((("a", "x"), ("a", "y")), (("a", "x"),)),
        ((("a", "x"),), (("a", "x"), ("a", "x"))),
        ((("a", "x"),), (("b", "x"),)),
        ((("", "x"),), ()),
        ((("a", ""),), ()),
    ],
)
def test_bad_critical_field_inventory_cannot_improve_score(reference, hypothesis):
    with pytest.raises(OcrQualityError, match="ocr_scoring_fields_invalid"):
        exact_critical_fields(reference, hypothesis, limits=LIMITS)
