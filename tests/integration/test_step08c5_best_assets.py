"""Real provisioned best bytes, separate from preserved fast profile identity."""

from pathlib import Path

from jobs_worker.knowledge.ocr_assets import verify_traineddata
from jobs_worker.knowledge.ocr_best_assets import TESSDATA_BEST_PINS, TESSDATA_BEST_REVISION


def test_approved_best_eng_vie_bytes_match_fixed_independent_profile_pins():
    root = (
        Path(__file__).resolve().parents[2]
        / "artifacts/step08c5-best-assets"
        / TESSDATA_BEST_REVISION
    )
    snapshots = verify_traineddata(root, TESSDATA_BEST_PINS, max_total_bytes=27_836_151)
    assert tuple(asset.pin for asset in snapshots) == TESSDATA_BEST_PINS
    assert tuple(len(asset.content) for asset in snapshots) == (15_400_601, 12_435_550)
