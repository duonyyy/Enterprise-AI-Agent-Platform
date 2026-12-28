"""Pure adversarial bindings and exact native spans, no OCR quality claim."""

import hashlib
from dataclasses import replace
from decimal import Decimal

import pytest
from jobs_worker.knowledge.bilingual_ocr import RoutedOcrResult
from jobs_worker.knowledge.ocr_raster import RasterPage, RasterRegion
from jobs_worker.knowledge.ocr_tsv import OcrObservation, OcrWord
from jobs_worker.knowledge.pdf_coverage import (
    NormalizedBox,
    PageAssessment,
    PageBlock,
    PageFrame,
    PageObservation,
)
from jobs_worker.knowledge.pdf_native import NativePdf, RenderedPdfRegion
from jobs_worker.knowledge.pdf_ocr import PdfOcrError, ocr_artifact, prepare_pdf_ocr
from jobs_worker.knowledge.text_core import Span, decode_text

FRAME = PageFrame(240.0, 480.0, 0)
REGION = RasterRegion(RasterPage(1, 1000, 2000), 0, 100, 400, 500, 500)


def fixture():
    text = decode_text(b"Native")
    page = PageObservation(
        1,
        "mixed",
        "extracted",
        True,
        1,
        (PageBlock(0, Span(0, 6), NormalizedBox(0.1, 0.05, 0.6, 0.1)),),
        FRAME,
    )
    assessment = PageAssessment(1, (page,), (), (), (), (1,), ())
    pdf = NativePdf(
        "a" * 64, assessment, text, None, (RenderedPdfRegion(REGION, "b" * 64, b"png"),), ()
    )
    raw = b"synthetic-tsv"
    observation = OcrObservation(
        REGION,
        hashlib.sha256(raw).hexdigest(),
        (
            OcrWord(
                1,
                1,
                1,
                1,
                "Tie\u0302\u0301ng",
                NormalizedBox(0.11, 0.21, 0.2, 0.23),
                Decimal("96.5"),
            ),
            OcrWord(1, 1, 1, 2, "👩‍💻", NormalizedBox(0.21, 0.21, 0.25, 0.23), None),
        ),
        len(raw),
        raw,
    )
    trace = RoutedOcrResult(
        observation, "vie+eng", observation.tsv_sha256, "sha256:" + "d" * 64, probe_tsv=raw
    )
    return pdf, trace


def test_native_mixed_text_exact_unicode_separators_and_partial_word_no_geometry():
    pdf, trace = fixture()
    result = prepare_pdf_ocr(pdf, (trace,))
    assert result.document.text == "Native\nTiếng 👩‍💻"
    assert [p.span for p in result.pieces] == [
        Span(0, 6),
        Span(6, 7),
        Span(7, 12),
        Span(12, 13),
        Span(13, 16),
    ]
    locators = result.locators(Span(0, 16))
    assert [v["kind"] for v in locators] == ["pdf_page_span", "pdf_ocr_span", "pdf_ocr_span"]
    assert locators[1]["start"] == 7 and locators[1]["end"] == 12
    assert "box" not in result.locators(Span(8, 11))[0]
    assert result.locators(Span(6, 7)) == []
    assert trace.observation.words[0].text == "Tie\u0302\u0301ng"


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "empty",
        "wrong_region",
        "duplicate",
        "wrong_page",
        "unsupported",
        "column_gap",
        "line_overlap",
        "backwards",
    ],
)
def test_required_native_inventory_and_unsupported_layout_fail_closed(mode):
    pdf, trace = fixture()
    traces = (trace,)
    if mode == "missing":
        traces = ()
    elif mode == "empty":
        traces = (replace(trace, observation=replace(trace.observation, words=())),)
    elif mode in ("wrong_region", "wrong_page"):
        region = (
            replace(REGION, ordinal=1)
            if mode == "wrong_region"
            else replace(REGION, page=RasterPage(2, 1000, 2000))
        )
        traces = (replace(trace, observation=replace(trace.observation, region=region)),)
    elif mode == "duplicate":
        traces = (trace, trace)
    elif mode == "unsupported":
        pdf = replace(pdf, assessment=replace(pdf.assessment, unsupported_pages=(1,)))
    else:
        words = trace.observation.words
        word = (
            replace(words[1], box=NormalizedBox(0.8, 0.21, 0.9, 0.23))
            if mode == "column_gap"
            else replace(words[1], line=2)
            if mode == "line_overlap"
            else replace(words[1], box=NormalizedBox(0.1, 0.21, 0.15, 0.23))
        )
        traces = (replace(trace, observation=replace(trace.observation, words=(words[0], word))),)
    with pytest.raises(ValueError):
        prepare_pdf_ocr(pdf, traces)


def test_raw_tsv_hash_tampering_cannot_be_serialized_as_native_evidence():
    pdf, trace = fixture()
    result = prepare_pdf_ocr(pdf, (replace(trace, probe_tsv=b"tampered"),))
    scope = {
        k: "00000000-0000-4000-8000-000000000001"
        for k in ("tenant_id", "workspace_id", "base_id", "document_id", "document_version_id")
    }
    with pytest.raises(PdfOcrError, match="ocr_raw_binding_mismatch"):
        ocr_artifact(scope, "c" * 64, result)
