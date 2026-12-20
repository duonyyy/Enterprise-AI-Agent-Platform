"""Independent word/source oracles; actual engine bridge is in runtime suite."""

import hashlib
from dataclasses import replace
from decimal import Decimal

import pytest
from jobs_worker.knowledge.bilingual_ocr import has_vietnamese_marks
from jobs_worker.knowledge.ocr_raster import RasterPage, RasterRegion
from jobs_worker.knowledge.ocr_text import OcrTextError, prepare_ocr_text
from jobs_worker.knowledge.ocr_tsv import OcrObservation, OcrTsvError, OcrWord
from jobs_worker.knowledge.pdf_coverage import NormalizedBox
from jobs_worker.knowledge.text_core import PreparationCancelled, Span, TextLimits

REGION = RasterRegion(RasterPage(7, 1000, 2000), 0, 100, 400, 200, 100)
BOX = NormalizedBox(0.11, 0.21, 0.15, 0.225)
LIMITS = TextLimits(1000, 1000, 20)


def observation(text="e\u0301", second="👩‍💻"):
    return OcrObservation(
        REGION,
        "a" * 64,
        (
            OcrWord(1, 1, 1, 1, text, BOX, Decimal(90)),
            OcrWord(1, 1, 1, 2, second, BOX, None),
        ),
    )


def prepare(observations, regions=(REGION,), **kwargs):
    return prepare_ocr_text(
        regions,
        observations,
        limits=kwargs.get("limits", LIMITS),
        max_regions=10,
        max_words=kwargs.get("max_words", 20),
        checkpoint=kwargs.get("checkpoint", lambda: None),
    )


def test_normalized_unicode_codepoints_and_synthetic_space_have_distinct_sources():
    raw = observation()
    mapped = prepare((raw,))
    assert mapped.document.text == "é 👩‍💻"
    assert [p.span for p in mapped.pieces] == [Span(0, 1), Span(1, 2), Span(2, 5)]
    slices = mapped.locate(Span(0, 5))
    assert [p.box for p in slices] == [BOX, None, BOX]
    assert slices[0].source.word.text == "e\u0301"
    assert slices[0].source.region.page.number == 7
    assert slices[0].source.raw_tsv_sha256 == "a" * 64
    assert slices[1].source is None
    assert slices[0].text_sha256 == hashlib.sha256("é".encode()).hexdigest()


def test_partial_word_never_claims_whole_word_geometry():
    mapped = prepare((observation("ABCDE", "Z"),))
    (fragment,) = mapped.locate(Span(1, 3))
    assert fragment.box is None and fragment.source.word.text == "ABCDE"
    assert fragment.text_sha256 == hashlib.sha256(b"BC").hexdigest()
    with pytest.raises(OcrTextError, match="ocr_text_span_out_of_range"):
        mapped.locate(Span(0, 100))


def test_real_page_and_line_breaks_get_no_invented_native_geometry():
    first = observation("ABC", "DEF")
    first = replace(first, words=(first.words[0], replace(first.words[1], line=2, word=1)))
    other_region = replace(REGION, page=RasterPage(9, 1000, 2000))
    second = replace(observation("GHI", "JKL"), region=other_region)
    mapped = prepare((first, second), (REGION, other_region))
    assert mapped.document.text == "ABC\nDEF\nGHI JKL"
    slices = mapped.locate(Span(0, len(mapped.document.text)))
    assert [p.source.region.page.number for p in slices if p.source] == [7, 7, 9, 9]
    assert all(p.box is None for p in slices if p.source is None)
    assert (
        "".join(mapped.document.text[p.span.start : p.span.end] for p in slices)
        == mapped.document.text
    )


@pytest.mark.parametrize("mode", ["missing", "empty", "wrong_page", "duplicate", "wrong_region"])
def test_incomplete_required_inventory_cannot_become_complete_text(mode):
    raw = observation()
    records = {
        "missing": (),
        "empty": (replace(raw, words=()),),
        "wrong_page": (replace(raw, region=replace(REGION, page=RasterPage(8, 1000, 2000))),),
        "duplicate": (raw, raw),
        "wrong_region": (replace(raw, region=replace(REGION, left=101)),),
    }[mode]
    with pytest.raises((OcrTextError, OcrTsvError)):
        prepare(records)


@pytest.mark.parametrize("limit_name,exact", [("max_bytes", 12), ("max_codepoints", 5)])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_normalized_text_bounds_without_truncation(limit_name, exact, delta):
    # é=2 bytes, space=1, woman+ZWJ+laptop=11 bytes => 14 bytes total.
    if limit_name == "max_bytes":
        exact = 14
    limits = replace(LIMITS, **{limit_name: exact + delta})
    if delta < 0:
        with pytest.raises(OcrTextError, match="ocr_text_limit"):
            prepare((observation(),), limits=limits)
    else:
        assert prepare((observation(),), limits=limits).document.text == "é 👩‍💻"


def test_word_bound_and_cancellation_propagate():
    with pytest.raises(OcrTextError, match="ocr_text_word_limit"):
        prepare((observation(),), max_words=1)

    def cancelled():
        raise PreparationCancelled("cancelled")

    with pytest.raises(PreparationCancelled):
        prepare((observation(),), checkpoint=cancelled)


@pytest.mark.parametrize(
    "text,expected",
    [("Khối", True), ("Khối", True), ("Đ", True), ("Weight", False), ("25 kg", False)],
)
def test_script_signal_is_nfc_equivalent_without_using_gold_or_confidence(text, expected):
    assert has_vietnamese_marks(observation(text, "TEST")) is expected
