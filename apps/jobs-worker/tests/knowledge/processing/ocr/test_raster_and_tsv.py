"""Synthetic TSV/asset bytes and measured raster observations; no OCR execution."""

import hashlib
from dataclasses import replace
from decimal import Decimal

import pytest
from jobs_worker.knowledge.ocr_assets import (
    OcrDependencyError,
    TraineddataPin,
    verify_traineddata,
)
from jobs_worker.knowledge.ocr_raster import (
    OcrRasterError,
    RasterBudget,
    RasterLimits,
    RasterPage,
    RasterRegion,
)
from jobs_worker.knowledge.ocr_tsv import (
    TSV_HEADER,
    OcrTsvError,
    TsvLimits,
    assess_ocr_regions,
    decode_tesseract_tsv,
)
from jobs_worker.knowledge.pdf_coverage import NormalizedBox
from jobs_worker.knowledge.text_core import PreparationCancelled

PAGE = RasterPage(7, 1000, 2000)
REGION = RasterRegion(PAGE, 0, 100, 400, 200, 100)
LIMITS = TsvLimits(4096, 20, 4, 100)
RASTER_LIMITS = RasterLimits(2, 2000, 2_000_000, 4_000_000, 4)


def tsv(word="Tiếng", confidence="96.125000"):
    # Authored independently from decoder; one crop of original native page 7.
    return (
        TSV_HEADER
        + "\n1\t1\t0\t0\t0\t0\t0\t0\t200\t100\t-1\t\n"
        + "2\t1\t1\t0\t0\t0\t0\t0\t200\t100\t-1\t\n"
        + "3\t1\t1\t1\t0\t0\t0\t0\t200\t100\t-1\t\n"
        + "4\t1\t1\t1\t1\t0\t0\t0\t200\t100\t-1\t\n"
        + f"5\t1\t1\t1\t1\t1\t10\t20\t40\t30\t{confidence}\t{word}\n"
    ).encode()


def cancelled():
    raise PreparationCancelled("test_cancelled")


def test_tsv_native_page_is_request_page_not_crop_page_and_exact_box():
    source = tsv("Tiếng 👩‍💻", "96.125000")
    output = decode_tesseract_tsv(source, REGION, limits=LIMITS)
    assert output.region.page.number == 7
    assert output.tsv_sha256 == hashlib.sha256(source).hexdigest()
    assert output.tsv_size_bytes == len(source)
    (word,) = output.words
    assert word.text == "Tiếng 👩‍💻"  # Raw OCR kept; no silent normalization.
    assert (word.block, word.paragraph, word.line, word.word) == (1, 1, 1, 1)
    assert word.box == NormalizedBox(0.11, 0.21, 0.15, 0.225)
    assert word.raw_confidence == Decimal("96.125000")


@pytest.mark.parametrize("confidence", ["-1", "0", "100.000000"])
def test_actual_confidence_or_explicit_unavailable_not_calibrated(confidence):
    output = decode_tesseract_tsv(tsv(confidence=confidence), REGION, limits=LIMITS)
    expected = None if confidence == "-1" else Decimal(confidence)
    assert output.words[0].raw_confidence == expected


@pytest.mark.parametrize("confidence", ["NaN", "Infinity", "1e999", "-2", "100.000001", "101", ""])
def test_confidence_invalid_rejected_without_document_in_error(confidence):
    with pytest.raises(OcrTsvError, match="^ocr_tsv_confidence_invalid$"):
        decode_tesseract_tsv(tsv("PRIVATE_CANARY", confidence), REGION, limits=LIMITS)


def test_markup_and_urls_remain_inert_text():
    canary = '<script>fetch("https://canary.invalid")</script>'
    output = decode_tesseract_tsv(tsv(canary), REGION, limits=LIMITS)
    assert output.words[0].text == canary
    assert output.words[0].box == NormalizedBox(0.11, 0.21, 0.15, 0.225)
    # This verifies parsing only, not network isolation of a real engine.


@pytest.mark.parametrize(
    "source,code",
    [
        (b"", "ocr_tsv_bytes_limit_or_empty"),
        (b"\xff", "ocr_tsv_invalid_utf8"),
        (b"bad\n", "ocr_tsv_header_or_page_missing"),
        (TSV_HEADER.encode(), "ocr_tsv_header_or_page_missing"),
        (tsv().replace(b"Ti", b"\x00Ti"), "ocr_tsv_control_character"),
        (tsv().replace(b"5\t1\t1", b"5\t2\t1"), "ocr_tsv_page_or_level_invalid"),
        (tsv().replace(b"5\t1\t1", b"6\t1\t1"), "ocr_tsv_page_or_level_invalid"),
        (tsv().replace(b"5\t1\t1", b"5\t1\t2"), "ocr_tsv_hierarchy_or_order"),
        (tsv().replace(b"200\t100\t-1\t\n", b"201\t100\t-1\t\n", 1), "ocr_tsv_page_mismatch"),
        (tsv().replace(b"\t10\t20\t40", b"\t-1\t20\t40"), "ocr_tsv_integer_invalid"),
        (tsv().replace(b"\t10\t20\t40", b"\t1e9\t20\t40"), "ocr_tsv_integer_invalid"),
        (tsv().replace(b"\t10\t20\t40", b"\t999999999999\t20\t40"), "ocr_tsv_integer_invalid"),
        (tsv(""), "ocr_tsv_word_empty_or_limit"),
        (tsv("  "), "ocr_tsv_word_empty_or_limit"),
        (tsv("x\textra"), "ocr_tsv_columns_invalid"),
        (tsv() + b"\n", "ocr_tsv_columns_invalid"),
        (tsv().replace(b"-1\t\n2", b"-1\tignored\n2", 1), "ocr_tsv_page_mismatch"),
        (tsv().replace(b"2\t1\t1\t0\t0\t0", b"2\t1\t1\t0\t0\t1"), "ocr_tsv_hierarchy_or_order"),
    ],
)
def test_malformed_tsv_fails_closed(source, code):
    with pytest.raises(OcrTsvError, match=f"^{code}$"):
        decode_tesseract_tsv(source, REGION, limits=LIMITS)


def test_tsv_duplicate_word_and_missing_parent_are_not_silently_deduplicated():
    source = tsv()
    with pytest.raises(OcrTsvError, match="ocr_tsv_hierarchy_or_order"):
        decode_tesseract_tsv(source + source.splitlines(keepends=True)[-1], REGION, limits=LIMITS)
    missing_line = b"\n".join(row for row in source.split(b"\n") if not row.startswith(b"4\t"))
    with pytest.raises(OcrTsvError, match="ocr_tsv_hierarchy_or_order"):
        decode_tesseract_tsv(missing_line, REGION, limits=LIMITS)


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_tsv_byte_row_and_word_length_limits_exact(delta):
    source = tsv("ABC")
    for limits in (
        replace(LIMITS, max_bytes=len(source) + delta),
        replace(LIMITS, max_rows=6 + delta),
        replace(LIMITS, max_word_codepoints=3 + delta),
    ):
        if delta < 0:
            with pytest.raises(OcrTsvError, match="limit"):
                decode_tesseract_tsv(source, REGION, limits=limits)
        else:
            assert len(decode_tesseract_tsv(source, REGION, limits=limits).words) == 1


def test_word_limit_and_new_line_preserve_reported_hierarchy():
    source = tsv() + b"5\t1\t1\t1\t1\t2\t60\t20\t40\t30\t80\tViet\n"
    assert [w.word for w in decode_tesseract_tsv(source, REGION, limits=LIMITS).words] == [1, 2]
    with pytest.raises(OcrTsvError, match="ocr_tsv_word_limit"):
        decode_tesseract_tsv(source, REGION, limits=replace(LIMITS, max_words=1))


def test_line_endings_accept_crlf_and_final_line_without_lf():
    for source in (tsv().replace(b"\n", b"\r\n"), tsv().removesuffix(b"\n")):
        assert decode_tesseract_tsv(source, REGION, limits=LIMITS).words[0].text == "Tiếng"


def test_crop_local_box_outside_region_is_not_clipped_or_assigned_page_one():
    source = tsv().replace(b"\t10\t20\t40", b"\t190\t20\t40")
    with pytest.raises(OcrRasterError, match="ocr_word_box_out_of_region"):
        decode_tesseract_tsv(source, REGION, limits=LIMITS)


def test_required_region_inventory_detects_missing_failed_and_empty_output():
    second = RasterRegion(PAGE, 1, 500, 400, 200, 100)
    other = RasterRegion(RasterPage(9, 1000, 2000), 0, 100, 400, 200, 100)
    good = decode_tesseract_tsv(tsv(), REGION, limits=LIMITS)
    required = (REGION, second, other)
    result = assess_ocr_regions(required, (good,), ((7, 1),), max_regions=3)
    assert (result.expected, result.observed) == (3, 1)
    assert result.failed == ((7, 1),) and result.missing == ((9, 0),) and not result.empty
    empty = decode_tesseract_tsv(
        (TSV_HEADER + "\n1\t1\t0\t0\t0\t0\t0\t0\t200\t100\t-1\t\n").encode(),
        REGION,
        limits=LIMITS,
    )
    result = assess_ocr_regions((REGION,), (empty,), (), max_regions=1)
    assert result.empty == ((7, 0),) and result.expected == 1


@pytest.mark.parametrize(
    "mode", ["unknown", "duplicate", "geometry", "failed_and_good", "no_required"]
)
def test_region_coverage_rejects_output_outside_independent_inventory(mode):
    good = decode_tesseract_tsv(tsv(), REGION, limits=LIMITS)
    required, observations, failed = (REGION,), (good,), ()
    if mode == "unknown":
        observations = (replace(good, region=replace(REGION, ordinal=1)),)
    elif mode == "duplicate":
        observations = (good, good)
    elif mode == "geometry":
        observations = (replace(good, region=replace(REGION, left=101)),)
    elif mode == "failed_and_good":
        failed = ((7, 0),)
    else:
        required = ()
    with pytest.raises(OcrTsvError):
        assess_ocr_regions(required, observations, failed, max_regions=4)


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_raster_pixel_and_dimension_limits_exact(delta):
    page = RasterPage(7, 100, 200)
    for limits in (
        replace(RASTER_LIMITS, max_page_pixels=20_000 + delta),
        replace(RASTER_LIMITS, max_file_pixels=20_000 + delta),
        replace(RASTER_LIMITS, max_dimension=200 + delta),
    ):
        budget = RasterBudget(limits)
        if delta < 0:
            with pytest.raises(OcrRasterError, match="ocr_raster_limit"):
                budget.observe_page(page)
            assert budget.total_pixels == 0
        else:
            budget.observe_page(page)
            assert budget.total_pixels == 20_000


def test_file_budget_counts_whole_page_once_not_per_crop_and_requires_inventory():
    budget = RasterBudget(RASTER_LIMITS)
    budget.observe_page(PAGE)
    budget.observe_region(REGION)
    budget.observe_region(RasterRegion(PAGE, 1, 500, 400, 200, 100))
    assert budget.total_pixels == 2_000_000
    with pytest.raises(OcrRasterError, match="ocr_render_inventory_incomplete"):
        budget.finish((7, 9))
    budget.observe_page(RasterPage(9, 1000, 2000))
    budget.finish((7, 9))
    assert budget.total_pixels == 4_000_000
    with pytest.raises(OcrRasterError, match="ocr_raster_limit"):
        budget.observe_page(RasterPage(10, 1, 1))


def test_region_overlap_rejected_instead_of_duplicate_text_evidence():
    budget = RasterBudget(RASTER_LIMITS)
    budget.observe_page(PAGE)
    budget.observe_region(REGION)
    with pytest.raises(OcrRasterError, match="ocr_region_overlap"):
        budget.observe_region(replace(REGION, ordinal=1, left=110))
    # Adjacent edges do not overlap.
    budget.observe_region(replace(REGION, ordinal=1, left=300))
    with pytest.raises(OcrRasterError, match="ocr_region_order"):
        budget.observe_region(replace(REGION, ordinal=3, left=600))


@pytest.mark.parametrize("dimension", [0, -1, True, 1.5, 10**100])
def test_invalid_or_huge_raster_dimensions_do_not_allocate(dimension):
    with pytest.raises(OcrRasterError):
        RasterBudget(RASTER_LIMITS).observe_page(RasterPage(1, dimension, 10))


@pytest.mark.parametrize("changes", [{"left": -1}, {"width": 0}, {"top": 1999}, {"ordinal": True}])
def test_invalid_region_bounds(changes):
    with pytest.raises(OcrRasterError, match="ocr_raster_region_invalid"):
        replace(REGION, **changes)


def pins_for(directory):
    contents = (b"synthetic-eng", b"synthetic-vie")  # Not actual traineddata.
    pins = []
    for name, data in zip(("eng.traineddata", "vie.traineddata"), contents, strict=True):
        (directory / name).write_bytes(data)
        pins.append(TraineddataPin(name, len(data), hashlib.sha256(data).hexdigest()))
    return tuple(pins)


def test_asset_snapshots_are_verified_and_not_reopened_after_mutation(tmp_path):
    pins = pins_for(tmp_path)
    snapshots = verify_traineddata(tmp_path, pins, max_total_bytes=100)
    (tmp_path / "vie.traineddata").write_bytes(b"changed")
    assert snapshots[1].content == b"synthetic-vie"
    assert snapshots[1].pin == pins[1]
    with pytest.raises(OcrDependencyError, match="ocr_asset_mismatch"):
        verify_traineddata(tmp_path, pins, max_total_bytes=100)


@pytest.mark.parametrize("mode", ["missing", "hash", "larger", "smaller", "directory"])
def test_wrong_assets_fail_without_download_or_path_disclosure(tmp_path, mode):
    pins = pins_for(tmp_path)
    path = tmp_path / "eng.traineddata"
    if mode in ("missing", "directory"):
        path.unlink()
        if mode == "directory":
            path.mkdir()
    else:
        data = {"hash": b"x" * pins[0].size_bytes, "larger": b"x" * 100, "smaller": b"x"}[mode]
        path.write_bytes(data)
    with pytest.raises(OcrDependencyError) as error:
        verify_traineddata(tmp_path, pins, max_total_bytes=100)
    assert str(error.value) in ("ocr_dependency_unavailable", "ocr_asset_mismatch")
    assert error.value.__cause__ is None


def test_assets_require_exact_two_languages_and_total_budget(tmp_path):
    pins = pins_for(tmp_path)
    for inventory, limit in ((pins[:1], 100), ((pins[0], pins[0]), 100), (pins, 25)):
        with pytest.raises(OcrDependencyError, match="ocr_asset_inventory_or_limit"):
            verify_traineddata(tmp_path, inventory, max_total_bytes=limit)
    assert len(verify_traineddata(tmp_path, pins, max_total_bytes=26)) == 2


@pytest.mark.parametrize("name", ["../eng.traineddata", "/vie.traineddata", "osd.traineddata"])
def test_asset_names_cannot_escape_selected_inventory(name):
    with pytest.raises(OcrDependencyError, match="ocr_asset_pin_invalid"):
        TraineddataPin(name, 1, "a" * 64)


def test_cancellation_propagates_from_every_pure_boundary(tmp_path):
    pins = pins_for(tmp_path)
    operations = (
        lambda: verify_traineddata(tmp_path, pins, max_total_bytes=100, checkpoint=cancelled),
        lambda: decode_tesseract_tsv(tsv(), REGION, limits=LIMITS, checkpoint=cancelled),
        lambda: RasterBudget(RASTER_LIMITS).observe_page(PAGE, checkpoint=cancelled),
        lambda: assess_ocr_regions((REGION,), (), (), max_regions=1, checkpoint=cancelled),
    )
    for operation in operations:
        with pytest.raises(PreparationCancelled, match="test_cancelled"):
            operation()


def test_cancellation_inside_tsv_iteration_not_only_before_parse():
    calls = 0

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls == 5:
            cancelled()

    with pytest.raises(PreparationCancelled):
        decode_tesseract_tsv(tsv(), REGION, limits=LIMITS, checkpoint=checkpoint)
    assert calls == 5
