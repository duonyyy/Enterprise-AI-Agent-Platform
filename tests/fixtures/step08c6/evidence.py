"""Read qualified C6 inputs separately from each execution's generated evidence."""

import os
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
QUALIFIED = ROOT / "artifacts/evidence/step08c6"
GOLD = Path(os.environ.get("C6_GOLD_DIR", str(QUALIFIED / "gold")))


def evidence_directory() -> Path:
    configured = os.environ.get("C6_EVIDENCE_DIR")
    directory = (
        Path(configured) if configured else ROOT / "artifacts/evidence/step08c6-runs" / uuid4().hex
    ).resolve()
    if directory.is_relative_to(QUALIFIED.resolve()):
        raise ValueError("c6_evidence_would_overwrite_qualified_inputs")
    (directory / "gold").mkdir(parents=True, exist_ok=True)
    return directory


EVIDENCE = evidence_directory()
