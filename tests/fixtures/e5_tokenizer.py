"""Read-only pinned tokenizer shared by host tokenizer qualification tests.

Cold-load, missing-asset and tamper tests still construct their own adapters.
This fixture never loads model weights or downloads assets.
"""

import os
from pathlib import Path

import pytest
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer
from platform_common.e5_identity import EMBEDDING_REVISION


@pytest.fixture(scope="session")
def tokenizer_assets() -> Path:
    return Path(
        os.environ.get(
            "C2_E5_TOKENIZER_DIR",
            str(Path(__file__).resolve().parents[2] / "artifacts/step08c2-assets" / EMBEDDING_REVISION),
        )
    )


@pytest.fixture(scope="session")
def counter(tokenizer_assets: Path) -> LocalE5Tokenizer:
    return LocalE5Tokenizer(tokenizer_assets)
