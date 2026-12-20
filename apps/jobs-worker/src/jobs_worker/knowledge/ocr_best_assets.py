"""Explicit rev1.2 best-weights candidate; never an automatic fast fallback."""

from .ocr_assets import TraineddataPin

TESSDATA_BEST_REVISION = "e12c65a915945e4c28e237a9b52bc4a8f39a0cec"
TESSDATA_BEST_PINS = (
    TraineddataPin(
        "eng.traineddata",
        15_400_601,
        "8280aed0782fe27257a68ea10fe7ef324ca0f8d85bd2fd145d1c2b560bcb66ba",
    ),
    TraineddataPin(
        "vie.traineddata",
        12_435_550,
        "b6b49293d95d0b6dbd8780174627e82c75be957b6f4ed9862155540d6b00bb45",
    ),
)
