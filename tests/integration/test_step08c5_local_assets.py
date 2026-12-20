"""Real explicitly provisioned byte pins; not OCR/image/quality qualification."""

from pathlib import Path

from jobs_worker.knowledge.ocr_assets import (
    TESSDATA_FAST_PINS,
    TESSDATA_FAST_REVISION,
    verify_traineddata,
)


def test_official_pinned_eng_vie_assets_are_available_without_network():
    directory = (
        Path(__file__).resolve().parents[2] / "artifacts/step08c5-assets" / TESSDATA_FAST_REVISION
    )
    result = verify_traineddata(directory, TESSDATA_FAST_PINS, max_total_bytes=4_644_363)
    assert tuple(asset.pin for asset in result) == TESSDATA_FAST_PINS
    assert tuple(len(asset.content) for asset in result) == (4_113_088, 531_275)
