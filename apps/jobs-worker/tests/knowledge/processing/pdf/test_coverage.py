"""Synthetic observations, NOT actual PDF parsing, blank detection or sandbox proof."""

import hashlib
from dataclasses import replace

import pytest
from jobs_worker.knowledge.pdf_coverage import (
    NormalizedBox,
    PageBlock,
    PageFrame,
    PageObservation,
    PdfCoverageError,
    PdfCoverageLimits,
    assess_pdf_pages,
    bind_pdf_text,
)
from jobs_worker.knowledge.text_core import (
    PreparationCancelled,
    Span,
    TextLimits,
    decode_text,
)

LIMITS = PdfCoverageLimits(4, 6)
TEXT_LIMITS = TextLimits(2000, 1000, 6)
FRAME = PageFrame(600, 800, 0)
BOX = NormalizedBox(0.1, 0.2, 0.9, 0.3)


def text_page(number=1, start=0, end=3):
    return PageObservation(
        number, "text", "extracted", True, 0, (PageBlock(0, Span(start, end), BOX),), FRAME
    )


def assess(pages, expected=None, limits=LIMITS):
    return assess_pdf_pages(len(pages) if expected is None else expected, pages, limits=limits)


def bind(document, assessment):
    return bind_pdf_text(document, assessment, limits=LIMITS, text_limits=TEXT_LIMITS)


def test_exact_native_page_inventory_includes_explicit_blank_and_repeated_text():
    document = decode_text(b"Hi\nHi\n")
    pages = (
        text_page(),
        PageObservation(2, "blank", "not_attempted", True, 0),
        text_page(3, 3, 6),
    )
    observation = assess(pages)
    assert observation.route == "text_covered"
    assert observation.expected_pages == 3
    mapping = bind(document, observation)
    sources = mapping.locate(document, Span(0, 6))
    assert [(s.page_number, s.block_ordinal, s.span) for s in sources] == [
        (1, 0, Span(0, 3)),
        (3, 0, Span(3, 6)),
    ]
    assert [s.text_sha256 for s in sources] == [
        "c01a4cfa25cb895cdd0bb25181ba9c1622e93895a6de6f533a7299f70d6b0cfb"
    ] * 2
    assert all(s.box == BOX and s.frame == FRAME for s in sources)
    assert document.text == "Hi\nHi\n"  # Repeated headers/content are never deduplicated.


@pytest.mark.parametrize(
    "numbers,expected,missing",
    [
        ((), 1, (1,)),
        ((1,), 3, (2, 3)),
        ((2,), 3, (1, 3)),
        ((1, 3), 4, (2, 4)),
        ((1, 2, 3), 4, (4,)),
    ],
)
def test_missing_page_is_incomplete_even_when_remaining_text_extracted(numbers, expected, missing):
    observation = assess(tuple(text_page(n) for n in numbers), expected)
    assert observation.missing_pages == missing
    assert observation.route == "incomplete"
    with pytest.raises(PdfCoverageError, match="pdf_pages_incomplete"):
        bind(decode_text(b"abc"), observation)


@pytest.mark.parametrize("numbers", [(0,), (-1,), (5,), (1, 1), (2, 1), (1, 3, 2)])
def test_duplicate_out_of_order_out_of_range_pages_are_rejected(numbers):
    with pytest.raises(PdfCoverageError, match="pdf_page_order"):
        assess(tuple(text_page(n) for n in numbers), 4)


@pytest.mark.parametrize("kind", ["scan", "mixed"])
def test_ocr_dependency_cannot_bind_partial_text(kind):
    page = PageObservation(2, kind, "not_attempted", True, 1)
    observation = assess((text_page(), page))
    assert observation.route == "needs_ocr"
    assert observation.ocr_pages == (2,)
    assert observation.missing_pages == ()
    with pytest.raises(PdfCoverageError, match="pdf_pages_incomplete"):
        bind(decode_text(b"abc"), observation)


@pytest.mark.parametrize(
    "page",
    [
        replace(text_page(), extraction="failed"),
        replace(text_page(), extraction="not_attempted"),
        replace(text_page(), inspected=False),
        replace(text_page(), missing_units=1),
        replace(text_page(), blocks=()),
        PageObservation(1, "blank", "extracted", False, 0),
        PageObservation(1, "blank", "failed", True, 0),
        PageObservation(1, "blank", "extracted", True, 1),
        PageObservation(1, "unknown", "extracted", True, 0),
        PageObservation(1, "unsupported", "extracted", True, 0),
    ],
)
def test_empty_uninspected_failed_unknown_or_missing_units_never_imply_blank(page):
    observation = assess((page,))
    assert observation.route == "incomplete"
    assert observation.failed_pages or observation.unresolved_pages or observation.unsupported_pages
    with pytest.raises(PdfCoverageError, match="pdf_pages_incomplete"):
        bind(decode_text(b"abc"), observation)


def test_missing_page_takes_priority_without_hiding_ocr_dependency():
    observation = assess((PageObservation(1, "scan", "not_attempted", True, 1),), 2)
    assert observation.route == "incomplete"
    assert observation.missing_pages == (2,)
    assert observation.ocr_pages == (1,)


@pytest.mark.parametrize("kind", ["blank", "scan"])
def test_blank_or_scan_classification_cannot_contain_text_blocks(kind):
    with pytest.raises(PdfCoverageError, match="pdf_page_kind_conflict"):
        assess((replace(text_page(), kind=kind),))


@pytest.mark.parametrize(
    "page",
    [
        replace(text_page(), kind="CANARY"),
        replace(text_page(), extraction="CANARY"),
        replace(text_page(), missing_units=-1),
        replace(text_page(), blocks=(PageBlock(1, Span(0, 3)),)),
        replace(text_page(), frame=None),
    ],
)
def test_invalid_metadata_is_safe_error_without_document_canary(page):
    with pytest.raises(PdfCoverageError) as caught:
        assess((page,))
    assert "CANARY" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("expected", [-1, 0, 5])
def test_page_limit_is_checked_before_inventory_work(expected):
    with pytest.raises(PdfCoverageError, match="pdf_page_limit_or_count"):
        assess((), expected)


@pytest.mark.parametrize("count", [3, 4])
def test_page_limit_minus_one_and_exact_pass(count):
    observation = assess(tuple(text_page(n) for n in range(1, count + 1)), count)
    assert observation.route == "text_covered"


@pytest.mark.parametrize("max_pages,max_blocks", [(0, 1), (-1, 1), (1, 0), (1, -1)])
def test_limits_require_positive_bounds(max_pages, max_blocks):
    with pytest.raises(PdfCoverageError, match="pdf_limits_invalid"):
        PdfCoverageLimits(max_pages, max_blocks)


@pytest.mark.parametrize("count", [5, 6, 7])
def test_block_limit_minus_one_exact_and_plus_one(count):
    page = replace(text_page(), blocks=tuple(PageBlock(n, Span(n, n + 1)) for n in range(count)))
    if count > LIMITS.max_blocks:
        with pytest.raises(PdfCoverageError, match="pdf_block_limit"):
            assess((page,))
    else:
        assert assess((page,)).route == "text_covered"


@pytest.mark.parametrize(
    "x0,y0,x1,y1",
    [
        (-0.01, 0, 1, 1),
        (0, -0.01, 1, 1),
        (0, 0, 1.01, 1),
        (0, 0, 1, 1.01),
        (0.5, 0, 0.5, 1),
        (0, 1, 1, 0),
        (float("nan"), 0, 1, 1),
        (0, float("inf"), 1, 1),
        (0, 0, float("-inf"), 1),
        (0, 0, 1, float("nan")),
    ],
)
def test_bbox_must_be_finite_ordered_and_normalized(x0, y0, x1, y1):
    with pytest.raises(PdfCoverageError, match="pdf_box_invalid"):
        NormalizedBox(x0, y0, x1, y1)


@pytest.mark.parametrize(
    "width,height,rotation",
    [
        (0, 100, 0),
        (100, -1, 0),
        (float("nan"), 100, 0),
        (100, float("inf"), 0),
        (100, 100, 45),
        (100, 100, -90),
        (100, 100, 360),
    ],
)
def test_frame_rejects_invalid_dimensions_or_unmapped_rotation(width, height, rotation):
    with pytest.raises(PdfCoverageError, match="pdf_frame_invalid"):
        PageFrame(width, height, rotation)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_verified_frame_is_preserved_without_guessing_coordinate_transform(rotation):
    document = decode_text(b"abc")
    frame = PageFrame(400, 600, rotation)
    mapping = bind(document, assess((replace(text_page(), frame=frame),)))
    assert mapping.locate(document, Span(0, 3))[0].frame == frame
    assert mapping.locate(document, Span(0, 3))[0].box == BOX


def test_partial_block_has_no_fabricated_character_bbox_and_exact_source_hash():
    document = decode_text(b"abc")
    mapping = bind(document, assess((text_page(),)))
    (source,) = mapping.locate(document, Span(1, 3))
    assert source.span == Span(1, 3)
    assert source.box is None
    assert source.text_sha256 == hashlib.sha256(b"bc").hexdigest()


def test_absent_geometry_remains_absent():
    document = decode_text(b"abc")
    page = replace(text_page(), blocks=(PageBlock(0, Span(0, 3)),), frame=None)
    (source,) = bind(document, assess((page,))).locate(document, Span(0, 3))
    assert source.box is None and source.frame is None


@pytest.mark.parametrize(
    "spans",
    [
        ((0, 2), (3, 6)),
        ((0, 4), (3, 6)),
        ((3, 6), (0, 3)),
        ((0, 3), (3, 5)),
        ((0, 3), (3, 7)),
        ((0, 3),),
    ],
)
def test_gaps_overlap_reorder_truncation_or_wrong_block_binding_fail(spans):
    document = decode_text(b"Hi\nHi\n")
    pages = tuple(text_page(n + 1, a, b) for n, (a, b) in enumerate(spans))
    with pytest.raises(PdfCoverageError, match="pdf_source_coverage"):
        bind(document, assess(pages))


def test_whitespace_block_cannot_be_passed_off_as_meaningful_extraction():
    document = decode_text(b"\nabc")
    assert document.blocks[0].span == Span(0, 1)
    with pytest.raises(PdfCoverageError, match="pdf_source_coverage"):
        bind(document, assess((text_page(1, 0, 1), text_page(2, 1, 4))))


def test_caller_cannot_clear_missing_pages_from_an_assessment_to_bind():
    document = decode_text(b"abc")
    incomplete = assess((text_page(),), 2)
    tampered = replace(incomplete, missing_pages=())
    with pytest.raises(PdfCoverageError, match="pdf_pages_incomplete"):
        bind(document, tampered)


def test_text_mutation_and_out_of_range_query_cannot_reuse_map():
    document = decode_text(b"abc")
    mapping = bind(document, assess((text_page(),)))
    with pytest.raises(PdfCoverageError, match="pdf_text_binding_mismatch"):
        mapping.locate(replace(document, text="abd"), Span(0, 3))
    with pytest.raises(PdfCoverageError, match="pdf_span_out_of_range"):
        mapping.locate(document, Span(0, 4))


def test_provenance_uses_normalized_codepoints_instead_of_original_bytes_or_utf16():
    original = "e\u0301 👩‍💻\r\nZ".encode()
    document = decode_text(original)
    assert document.text == "é 👩‍💻\nZ"
    pages = (text_page(1, 0, 6), text_page(2, 6, 7))
    sources = bind(document, assess(pages)).locate(document, Span(0, 7))
    assert [s.span for s in sources] == [Span(0, 6), Span(6, 7)]
    assert "".join(document.text[s.span.start : s.span.end] for s in sources) == "é 👩‍💻\nZ"
    assert sources[1].text_sha256 == hashlib.sha256(b"Z").hexdigest()
    assert len(original) != len(document.text)


def test_binding_enforces_both_observation_and_normalized_text_limits():
    document = decode_text(b"abc")
    with pytest.raises(ValueError, match="text_document_limit"):
        bind_pdf_text(
            document, assess((text_page(),)), limits=LIMITS, text_limits=TextLimits(2, 2, 1)
        )


@pytest.mark.parametrize("stage", ["assess", "bind", "locate"])
def test_cooperative_cancellation_propagates_during_work(stage):
    calls = 0

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise PreparationCancelled("cancelled")

    document = decode_text(b"abc")
    pages = (text_page(),)
    with pytest.raises(PreparationCancelled, match="cancelled"):
        if stage == "assess":
            assess_pdf_pages(1, pages, limits=LIMITS, checkpoint=checkpoint)
        elif stage == "bind":
            bind_pdf_text(
                document,
                assess(pages),
                limits=LIMITS,
                text_limits=TEXT_LIMITS,
                checkpoint=checkpoint,
            )
        else:
            bind(document, assess(pages)).locate(document, Span(0, 3), checkpoint=checkpoint)
    assert calls == 3
