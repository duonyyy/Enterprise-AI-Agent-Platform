"""Explicit build-time provisioning; never import/call from document jobs.

Usage: .venv/Scripts/python.exe scripts/provision_step08c5_ocr_assets.py --download
Build with only the returned assets + infra/knowledge-ocr/Dockerfile in a private
build context. No customer documents, repository root or secrets belong there.
"""

import argparse
import hashlib
import json
import urllib.request
from pathlib import Path

from jobs_worker.knowledge.ocr_assets import TESSDATA_FAST_PINS, TESSDATA_FAST_REVISION

_LICENSE_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", required=True)
    parser.parse_args()
    root = (
        Path(__file__).resolve().parents[1] / "artifacts/step08c5-assets" / TESSDATA_FAST_REVISION
    )
    root.mkdir(parents=True, exist_ok=True)
    assets: list[tuple[str, int, str]] = [
        (pin.name, pin.size_bytes, pin.sha256) for pin in TESSDATA_FAST_PINS
    ]
    assets.append(("LICENSE", 11358, _LICENSE_SHA256))
    records = []
    for name, size, digest in assets:
        path = root / name
        url = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/{TESSDATA_FAST_REVISION}/{name}"
        if path.exists():
            with path.open("rb") as source:
                content = source.read(size + 1)
        else:
            with urllib.request.urlopen(url, timeout=45) as response:
                content = response.read(size + 1)
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise SystemExit("ocr_provisioned_asset_mismatch")
        if not path.exists():
            # Exclusive creation: do not replace unknown existing local data.
            with path.open("xb") as target:
                target.write(content)
        records.append({"name": name, "size_bytes": size, "sha256": digest, "source": url})
    print(
        json.dumps(
            {"revision": TESSDATA_FAST_REVISION, "qualified": False, "assets": records}, indent=2
        )
    )


if __name__ == "__main__":
    main()
