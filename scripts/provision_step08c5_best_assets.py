"""Explicit approved rev1.2 build-time provisioning, never called from jobs."""

import argparse
import hashlib
import json
import urllib.request
from pathlib import Path

from jobs_worker.knowledge.ocr_best_assets import TESSDATA_BEST_PINS, TESSDATA_BEST_REVISION

_LICENSE_SHA256 = "a6cba85bc92e0cff7a450b1d873c0eaa2e9fc96bf472df0247a26bec77bf3ff9"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", required=True)
    parser.parse_args()
    root = (
        Path(__file__).resolve().parents[1]
        / "artifacts/step08c5-best-assets"
        / TESSDATA_BEST_REVISION
    )
    root.mkdir(parents=True, exist_ok=True)
    assets: list[tuple[str, int, str]] = [
        (pin.name, pin.size_bytes, pin.sha256) for pin in TESSDATA_BEST_PINS
    ]
    assets.append(("LICENSE", 10173, _LICENSE_SHA256))
    records = []
    for name, size, digest in assets:
        path = root / name
        url = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/{TESSDATA_BEST_REVISION}/{name}"
        if path.exists():
            with path.open("rb") as source:
                content = source.read(size + 1)
        else:
            with urllib.request.urlopen(url, timeout=60) as response:
                content = response.read(size + 1)
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise SystemExit("ocr_provisioned_asset_mismatch")
        if not path.exists():
            with path.open("xb") as target:
                target.write(content)
        records.append({"name": name, "size_bytes": size, "sha256": digest, "source": url})
    print(
        json.dumps(
            {"revision": TESSDATA_BEST_REVISION, "qualified": False, "assets": records}, indent=2
        )
    )


if __name__ == "__main__":
    main()
