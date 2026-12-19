"""Explicit local traineddata verification; no download, execution or qualification.

Expected pins must come from a reviewed server profile. Verified byte snapshots
must be copied into the immutable sandbox asset mount, never reopened by path.
This helper does not establish the engine/image identity or mount isolation.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .text_core import Checkpoint, no_checkpoint


class OcrDependencyError(ValueError):
    """Safe codes only, without asset paths or raw IO exception chains."""


@dataclass(frozen=True, slots=True)
class TraineddataPin:
    name: Literal["eng.traineddata", "vie.traineddata"]
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        if (
            self.name not in ("eng.traineddata", "vie.traineddata")
            or type(self.size_bytes) is not int
            or self.size_bytes <= 0
            or re.fullmatch(r"[0-9a-f]{64}", self.sha256) is None
        ):
            raise OcrDependencyError("ocr_asset_pin_invalid")


@dataclass(frozen=True, slots=True)
class VerifiedTraineddata:
    pin: TraineddataPin
    content: bytes


# Explicit build-time provisioning from the official immutable revision. These
# identities are candidates, not evidence of image/quality qualification.
TESSDATA_FAST_REVISION = "87416418657359cb625c412a48b6e1d6d41c29bd"
TESSDATA_FAST_PINS = (
    TraineddataPin(
        "eng.traineddata",
        4_113_088,
        "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    ),
    TraineddataPin(
        "vie.traineddata",
        531_275,
        "79df64caf7bcfb2a27df5042ecb6121e196eada34da774956995747636d5bfa1",
    ),
)


def verify_traineddata(
    directory: Path,
    pins: tuple[TraineddataPin, ...],
    *,
    max_total_bytes: int,
    checkpoint: Checkpoint = no_checkpoint,
) -> tuple[VerifiedTraineddata, ...]:
    """Read exact eng+vie snapshots with bounded reads; never resolve a fallback.

    Readonly server-owned mount isolation is still required against path races.
    Returned data is integrity checked, not evidence of approved OCR quality.
    """
    checkpoint()
    if (
        type(max_total_bytes) is not int
        or max_total_bytes <= 0
        or len(pins) != 2
        or {pin.name for pin in pins} != {"eng.traineddata", "vie.traineddata"}
        or sum(pin.size_bytes for pin in pins) > max_total_bytes
    ):
        raise OcrDependencyError("ocr_asset_inventory_or_limit")
    result: list[VerifiedTraineddata] = []
    for pin in pins:
        checkpoint()
        path = directory / pin.name
        try:
            if path.is_symlink() or not path.is_file():
                raise OcrDependencyError("ocr_dependency_unavailable")
            with path.open("rb") as stream:
                data = stream.read(pin.size_bytes + 1)
        except OSError:
            raise OcrDependencyError("ocr_dependency_unavailable") from None
        checkpoint()
        if len(data) != pin.size_bytes or hashlib.sha256(data).hexdigest() != pin.sha256:
            raise OcrDependencyError("ocr_asset_mismatch")
        result.append(VerifiedTraineddata(pin, data))
    return tuple(result)
